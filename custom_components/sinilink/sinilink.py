"""Sinilink amplifier communication module."""
import asyncio
import logging
import random

from bleak import BleakClient
from bleak_retry_connector import establish_connection
from bleak.exc import BleakError

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

WRITE_UUID = "0000ae10-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID = "0000ae04-0000-1000-8000-00805f9b34fb"
MIN_PACKET_LEN = 5
MAX_PACKET_LEN = 32
MAX_BUFFER_LEN = 256
_LOGGER = logging.getLogger(__name__)

class SinilinkInstance:
    """Instance of a Sinilink amplifier."""

    def __init__(self, mac, hass: HomeAssistant) -> None:
        """Initialize the Sinilink instance."""
        self._mac = mac
        self.hass = hass
        self._device: BleakClient | None = None
        self._is_on = False
        self.last_seen = None
        self._volume = 0
        self._source = "AUX"
        self._is_playing = False
        self._saved_volume = 7
        self._prompt_tone = True
        self._eq_mode = "Normal"
        self.volume_step = 2
        self._update_callbacks = []
        self._connect_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._buffer = bytearray()
        self._closing = False
        self._settings_task: asyncio.Task | None = None

    def register_callback(self, callback):
        """Register a callback to be called on state updates."""
        if callback not in self._update_callbacks:
            self._update_callbacks.append(callback)

    def unregister_callback(self, callback):
        """Unregister a state update callback."""
        if callback in self._update_callbacks:
            self._update_callbacks.remove(callback)

    def _notify_callbacks(self):
        """Notify all registered callbacks safely."""
        for callback in list(self._update_callbacks):
            try:
                callback()
            except Exception as e:
                _LOGGER.debug("Error in callback for %s: %s", self._mac, e)

    def _cancel_settings_task(self):
        """Cancel any pending background system settings task."""
        if self._settings_task and not self._settings_task.done():
            self._settings_task.cancel()
        self._settings_task = None

    async def _force_disconnect_client(self, client: BleakClient | None = None):
        """Disconnect a BleakClient and clear self._device if it matches."""
        target = client or self._device
        if target is self._device:
            self._device = None
        if target is None:
            return
        try:
            if target.is_connected:
                await target.disconnect()
        except BleakError as e:
            _LOGGER.debug("BleakError during disconnect from %s: %s", self._mac, e)
        except Exception as e:
            _LOGGER.debug("Unexpected error during disconnect from %s: %s", self._mac, e)

    async def _send_raw(self, payload: bytearray):
        """Send raw data to the amplifier without calculating checksum."""
        if self._closing:
            return

        _LOGGER.debug("Preparing to send raw data to %s", self._mac)

        if not self._device or not self._device.is_connected:
            _LOGGER.debug("Device %s not connected, attempting to connect", self._mac)
            if not await self.connect():
                _LOGGER.error("Failed to connect to %s before sending data. Aborting send", self._mac)
                return

        async with self._write_lock:
            if self._closing or not self._device:
                return
            _LOGGER.debug("Final payload to send to %s: %s", self._mac, payload.hex())
            try:
                await self._device.write_gatt_char(WRITE_UUID, payload)
                await asyncio.sleep(0.1)
            except BleakError as e:
                _LOGGER.warning("BleakError during write to %s: %s. Attempting to reconnect and retry", self._mac, e)
                await self._force_disconnect_client()
                if not self._closing and await self.connect() and self._device:
                    _LOGGER.debug("Reconnected to %s successfully. Retrying write", self._mac)
                    try:
                        await self._device.write_gatt_char(WRITE_UUID, payload)
                        await asyncio.sleep(0.1)
                    except BleakError as e_retry:
                        _LOGGER.error("BleakError on retry write to %s after reconnect: %s", self._mac, e_retry)
                    except Exception as e_retry_other:
                        _LOGGER.error("Unexpected error on retry write to %s after reconnect: %s", self._mac, e_retry_other)
                else:
                    _LOGGER.error("Failed to reconnect to %s after write error", self._mac)
            except Exception as e:
                _LOGGER.error("Unexpected error during write to %s: %s", self._mac, e)

    async def _send(self, data: bytearray):
        """Send data to the amplifier (calculates and appends checksum)."""
        checksum = sum(data) & 0xFF
        payload = bytearray(data)
        payload.append(checksum)

        await self._send_raw(payload)

    async def _notification_handler(self, sender: int, data: bytearray):
        """Handle incoming notifications with robust buffering."""
        if self._closing:
            return

        self.last_seen = dt_util.utcnow()
        hex_string = ''.join(format(x, ' 03x') for x in data)
        _LOGGER.debug("RAW Notification from %s: %s", self._mac, hex_string)

        self._buffer.extend(data)
        if len(self._buffer) > MAX_BUFFER_LEN:
            _LOGGER.debug("Notification buffer overflow for %s, resetting", self._mac)
            self._buffer = self._buffer[-MAX_PACKET_LEN:]

        while len(self._buffer) >= MIN_PACKET_LEN:
            if self._buffer[0] != 0x7e:
                idx = self._buffer.find(0x7e)
                if idx == -1:
                    _LOGGER.debug("Dropping junk data: %s", self._buffer.hex())
                    self._buffer.clear()
                    break
                _LOGGER.debug("Dropping %d bytes of junk data before next packet", idx)
                self._buffer = self._buffer[idx:]
                if len(self._buffer) < MIN_PACKET_LEN:
                    break

            packet_len = self._buffer[1]
            if packet_len < MIN_PACKET_LEN or packet_len > MAX_PACKET_LEN:
                _LOGGER.debug("Invalid packet length %d from %s, resyncing", packet_len, self._mac)
                self._buffer = self._buffer[1:]
                continue

            if len(self._buffer) < packet_len:
                _LOGGER.debug("Incomplete packet, buffering... (have %d, need %d)", len(self._buffer), packet_len)
                break

            packet = self._buffer[:packet_len]
            self._buffer = self._buffer[packet_len:]

            _LOGGER.debug("Parsed complete packet: %s", packet.hex())
            self._process_packet(packet)

    def _process_packet(self, data: bytearray):
        """Process a complete unfragmented packet."""
        if len(data) < MIN_PACKET_LEN:
            return

        packet_type = data[1]

        if packet_type == 0x10:
            if len(data) >= 6 and data[2] == 0x1f:
                tone = data[3]
                self._prompt_tone = (tone == 0x01)
                _LOGGER.debug("Prompt tone update from %s: %s (Raw byte: %02x)", self._mac, self._prompt_tone, tone)
                
                volume = data[5]
                if volume > 0:
                    self._saved_volume = volume
                self._volume = volume
                self._is_on = (volume > 0)
                _LOGGER.debug("Volume update from %s: %d", self._mac, volume)
        elif packet_type == 0x0f and len(data) >= 7:
            source_byte = data[4]
            if source_byte == 0x14:
                self._source = "Bluetooth"
                _LOGGER.debug("Source update from %s: Bluetooth", self._mac)
            elif source_byte == 0x16:
                self._source = "AUX"
                _LOGGER.debug("Source update from %s: AUX", self._mac)
            elif source_byte == 0x04:
                self._source = "USB"
                _LOGGER.debug("Source update from %s: USB", self._mac)
            elif source_byte == 0x03:
                self._source = "TF Card"
                _LOGGER.debug("Source update from %s: TF Card", self._mac)
            elif source_byte == 0x15:
                self._source = "PC Audio"
                _LOGGER.debug("Source update from %s: PC Audio", self._mac)

            status_byte = data[5]
            if status_byte == 0x01:
                if self._is_playing:
                    self._is_playing = False
                    _LOGGER.debug("Playback status update from %s: Paused", self._mac)
            elif status_byte == 0x02:
                if not self._is_playing:
                    self._is_playing = True
                    _LOGGER.debug("Playback status update from %s: Playing", self._mac)

            volume = data[6]
            if volume > 0:
                self._saved_volume = volume
            self._volume = volume
            _LOGGER.debug("Volume update from %s: %d", self._mac, volume)

            if len(data) > 8:
                eq_byte = data[8]
                eq_map = {0x09: "Normal", 0x0a: "Rock", 0x0b: "Pop", 0x0c: "Classic", 0x0d: "Jazz", 0x0e: "Country"}
                if eq_byte in eq_map:
                    self._eq_mode = eq_map[eq_byte]
                    _LOGGER.debug("EQ mode update from %s: %s", self._mac, self._eq_mode)

        self._notify_callbacks()

    def _on_disconnected(self, client: BleakClient) -> None:
        """Callback called on disconnection."""
        if self._device is not None and self._device is not client:
            _LOGGER.debug("%s: Ignoring disconnect callback from stale client", self._mac)
            return

        _LOGGER.debug("%s: Disconnected", self._mac)
        self._cancel_settings_task()
        self._device = None
        self._is_on = False
        self._buffer.clear()
        self._notify_callbacks()

    @property
    def mac(self):
        """Return the MAC address."""
        return self._mac

    @property
    def source(self):
        """Return the current source."""
        return self._source

    @property
    def is_on(self):
        """Return if the amplifier is on."""
        return self._is_on

    @property
    def volume(self):
        """Return the current volume."""
        return self._volume

    @property
    def prompt_tone(self):
        """Return the prompt tone state."""
        return self._prompt_tone

    @property
    def eq_mode(self):
        """Return the current EQ mode."""
        return self._eq_mode

    def set_cached_state(self, is_on: bool | None = None, volume: int | None = None, eq_mode: str | None = None) -> None:
        """Cache state without performing BLE I/O (used on HA startup)."""
        if is_on is not None:
            self._is_on = bool(is_on)
        if volume is not None:
            try:
                self._volume = int(volume)
            except (TypeError, ValueError):
                pass
        if eq_mode is not None:
            self._eq_mode = str(eq_mode)

    async def set_volume(self, intensity: int):
        """Set the volume of the amplifier."""
        volume = int(intensity)

        header = bytes.fromhex("7e0f1d")
        command = (volume).to_bytes(1, 'big')
        params = bytes.fromhex("00000000000000000000")

        await self._send(header + command + params)
        self._volume = intensity

    async def turn_on(self):
        """Turn on the amplifier."""
        self._is_on = True

        if self._saved_volume <= 0:
            self._saved_volume = 7

        volume = int(self._saved_volume)

        header = bytes.fromhex("7e0f1d")
        command = (volume).to_bytes(1, 'big')
        params = bytes.fromhex("00000000000000000000")

        await self._send(header + command + params)
        self._volume = volume

    async def turn_off(self):
        """Turn off the amplifier."""
        self._is_on = False

        header = bytes.fromhex("7e0f1d")
        command = bytes.fromhex("00")
        params = bytes.fromhex("00000000000000000000")

        await self._send(header + command + params)

    async def bluetooth(self):
        """Switch to Bluetooth source."""
        command = bytes.fromhex("7e051400")
        await self._send(command)

    async def aux(self):
        """Switch to AUX source."""
        command = bytes.fromhex("7e051600")
        await self._send(command)

    async def usb(self):
        """Switch to USB source."""
        command = bytes.fromhex("7e050400")
        await self._send(command)

    async def tf_card(self):
        """Switch to TF Card source."""
        command = bytes.fromhex("7e050300")
        await self._send(command)

    async def pc_audio(self):
        """Switch to PC Audio source."""
        command = bytes.fromhex("7e051500")
        await self._send(command)

    async def set_eq_mode(self, mode: str):
        """Set EQ mode."""
        eq_map = {"Normal": 0x09, "Rock": 0x0a, "Pop": 0x0b, "Classic": 0x0c, "Jazz": 0x0d, "Country": 0x0e}
        if mode in eq_map:
            command = bytearray([0x7e, 0x05, eq_map[mode], 0x00])
            await self._send(command)

    async def play_pause(self):
        """Toggle Play/Pause command."""
        command = bytes.fromhex("7e050100")
        await self._send(command)

    async def play(self):
        """Send Play command."""
        if not self._is_playing:
            await self.play_pause()

    async def pause(self):
        """Send Pause command."""
        if self._is_playing:
            await self.play_pause()

    async def next_track(self):
        """Send Next Track command."""
        command = bytes.fromhex("7e050800")
        await self._send(command)

    async def previous_track(self):
        """Send Previous Track command."""
        command = bytes.fromhex("7e050700")
        await self._send(command)

    async def request_system_settings(self):
        """Request system settings like prompt tone and password."""
        try:
            if self._closing or not self._device or not self._device.is_connected:
                return

            token1 = 0x03
            token2 = random.randint(1, 255)
            data = bytearray([0x7e, 0x07, 0xaa, token1, token2])
            total = sum(data)
            data.append((total >> 8) & 0xFF)
            data.append(total & 0xFF)
            await self._send_raw(data)

            await asyncio.sleep(0.6)
            if self._closing or not self._device or not self._device.is_connected:
                return

            try:
                val = await self._device.read_gatt_char(WRITE_UUID)
                _LOGGER.debug("Read after AA: %s", val.hex() if val else "None")
            except Exception as e:
                _LOGGER.debug("Read after AA failed: %s", e)

            for cmd_hex, delay in (("7e051e00", 0.6), ("7e051f00", 1.2), ("7e052000", 1.2)):
                await asyncio.sleep(delay)
                if self._closing or not self._device or not self._device.is_connected:
                    return
                await self._send(bytes.fromhex(cmd_hex))
        except asyncio.CancelledError:
            _LOGGER.debug("System settings request cancelled for %s", self._mac)
            raise

    async def toggle_prompt_tone(self):
        """Toggle the prompt tone."""
        command = bytes.fromhex("7e051800")
        await self._send(command)

    async def connect(self) -> bool:
        """Connect to the amplifier."""
        if self._closing:
            return False

        async with self._connect_lock:
            if self._closing:
                return False

            _LOGGER.debug("Attempting to connect to %s", self._mac)
            if self._device and self._device.is_connected:
                _LOGGER.debug("Already connected to %s", self._mac)
                return True

            ble_device = bluetooth.async_ble_device_from_address(self.hass, self._mac, connectable=True)
            if not ble_device:
                _LOGGER.debug("Device with MAC %s not found by Home Assistant Bluetooth", self._mac)
                return False

            try:
                client = await establish_connection(
                    BleakClient,
                    ble_device,
                    self._mac,
                    disconnected_callback=self._on_disconnected,
                    max_attempts=5,
                    ble_device_callback=lambda: bluetooth.async_ble_device_from_address(
                        self.hass, self._mac, connectable=True
                    ),
                )
            except (BleakError, TimeoutError) as e:
                _LOGGER.warning("Failed to connect to %s: %s", self._mac, e)
                return False
            except Exception as e:
                _LOGGER.error("Unexpected error connecting to %s: %s", self._mac, e)
                return False

            if self._closing:
                await self._force_disconnect_client(client)
                return False

            if not client or not client.is_connected:
                return False

            self._device = client
            self._buffer.clear()
            _LOGGER.info("Successfully connected to %s", self._mac)

            try:
                await self._device.start_notify(NOTIFY_UUID, self._notification_handler)
                # The amplifier BLE stack needs time to process the CCCD write
                # before it can start accepting data packets. Give it 2.0s.
                await asyncio.sleep(2.0)
            except (BleakError, TimeoutError) as e:
                _LOGGER.warning("BleakError during start_notify for %s: %s", self._mac, e)
                await self._force_disconnect_client(client)
                return False
            except Exception as e:
                _LOGGER.warning("Unexpected error during start_notify for %s: %s", self._mac, e)
                await self._force_disconnect_client(client)
                return False

            if self._closing or not self._device or not self._device.is_connected:
                await self._force_disconnect_client(client)
                return False

            self._cancel_settings_task()
            self._settings_task = self.hass.async_create_task(self.request_system_settings())
            self._notify_callbacks()
            return True

    async def disconnect(self):
        """Disconnect from the amplifier."""
        _LOGGER.debug("Disconnecting from %s", self._mac)
        self._closing = True
        settings_task = self._settings_task
        self._cancel_settings_task()
        if settings_task and not settings_task.done():
            try:
                await settings_task
            except asyncio.CancelledError:
                pass

        async with self._connect_lock:
            await self._force_disconnect_client()
            self._buffer.clear()
            self._update_callbacks.clear()
            _LOGGER.debug("Client instance for %s cleared", self._mac)
