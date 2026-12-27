"""Binary sensor platform for Sinilink."""
from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorDeviceClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.const import CONF_MAC
from homeassistant.helpers.entity import DeviceInfo

from .const import DOMAIN
from .sinilink import SinilinkInstance

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities):
    """Set up binary sensors from a config entry."""
    mac = entry.data.get(CONF_MAC)
    instance = hass.data[DOMAIN][mac]

    async_add_entities([SinilinkConnectionSensor(instance, mac, entry.title)])

class SinilinkConnectionSensor(BinarySensorEntity):
    """Representation of a Sinilink connection sensor."""

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_registry_enabled_default = False
    _attr_should_poll = False

    def __init__(self, instance: SinilinkInstance, mac: str, name: str):
        """Initialize the sensor."""
        self._instance = instance
        self._mac = mac
        self._attr_unique_id = f"{mac}_connection"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, mac)},
            name=name,
            manufacturer="Sinilink",
            model="Bluetooth Amplifier",
        )

    async def async_added_to_hass(self) -> None:
        """Register state update callback."""
        await super().async_added_to_hass()
        self._instance.register_callback(self.async_schedule_update_ha_state)

    async def async_will_remove_from_hass(self) -> None:
        """Unregister state update callback."""
        self._instance.unregister_callback(self.async_schedule_update_ha_state)
        await super().async_will_remove_from_hass()

    @property
    def is_on(self) -> bool:
        """Return true if the device is connected."""
        return self._instance._device is not None and self._instance._device.is_connected
