"""Daikin Autopilot - budget-aware smart wrapper around Daikin climate entities."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import SmartCoordinator, build_cfg

PLATFORMS = [
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.NUMBER,
]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = SmartCoordinator(hass, entry)
    await coordinator.async_setup()
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_reload))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        await entry.runtime_data.async_shutdown()
    return ok


async def _reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    # Live changes (e.g. the base comfort number entities) already updated coordinator.cfg
    # before persisting the options. Reloading would throw away the runtime state (latches,
    # expected values, pump-guard fallback...) and cause spurious writes -> skip it.
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is not None and build_cfg(entry) == coordinator.cfg:
        return
    await hass.config_entries.async_reload(entry.entry_id)
