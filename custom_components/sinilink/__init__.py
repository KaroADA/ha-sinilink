"""The Sinilink Amplifier Integration."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_MAC, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant

from .const import DOMAIN
from .sinilink import SinilinkInstance

PLATFORMS = ["media_player", "switch", "number", "sensor", "binary_sensor"]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the integration from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    mac = entry.data.get(CONF_MAC)
    instance = SinilinkInstance(mac, hass)
    hass.data[DOMAIN][mac] = instance

    async def _async_stop(event: Event) -> None:
        await instance.disconnect()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop)
    )
    entry.async_on_unload(entry.add_update_listener(update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_create_background_task(
        hass, instance.connect(), f"sinilink_connect_{mac}"
    )
    return True


async def update_listener(hass: HomeAssistant, entry: ConfigEntry):
    """Reload on configuration update."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the integration."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    mac = entry.data.get(CONF_MAC)
    if unload_ok and mac in hass.data.get(DOMAIN, {}):
        instance = hass.data[DOMAIN].pop(mac)
        await instance.disconnect()
    return unload_ok