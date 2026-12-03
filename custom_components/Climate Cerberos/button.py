"""Button entities for Climate Cerberos."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import const as K
from .coordinator import SmartCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up room reset manual offset buttons."""
    coordinator: SmartCoordinator = entry.runtime_data
    async_add_entities(
        ResetManualOffsetButton(coordinator, rid) for rid in coordinator.rooms
    )


class ResetManualOffsetButton(CoordinatorEntity[SmartCoordinator], ButtonEntity):
    """Button to reset a room's manual temperature shift back to 0.0."""

    _attr_has_entity_name = True
    _attr_translation_key = "reset_manual_shift"
    _attr_icon = "mdi:restore"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: SmartCoordinator, rid: str) -> None:
        super().__init__(coordinator)
        self._room = coordinator.rooms[rid]
        eid = coordinator.entry.entry_id
        self._attr_unique_id = f"{eid}_{rid}_reset_manual_shift"
        self._attr_device_info = DeviceInfo(
            identifiers={(K.DOMAIN, f"{eid}_{rid}")},
            name=f"Smart {self._room.name}",
            manufacturer="Climate Cerberos",
        )

    async def async_press(self) -> None:
        """Reset manual shift, persist state, and trigger recalculation."""
        await self.coordinator.async_reset_manual_shift(self._room.id)
