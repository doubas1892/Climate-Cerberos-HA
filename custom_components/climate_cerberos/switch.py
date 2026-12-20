"""Switch "Observe only" (dry run): decisions are computed and shown, nothing is sent to the units."""
from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import const as K
from .coordinator import SmartCoordinator


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    async_add_entities([ObserveOnlySwitch(entry.runtime_data)])


class ObserveOnlySwitch(CoordinatorEntity[SmartCoordinator], SwitchEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "dry_run"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:eye-outline"

    def __init__(self, coordinator: SmartCoordinator) -> None:
        super().__init__(coordinator)
        eid = coordinator.entry.entry_id
        self._attr_unique_id = f"{eid}_dry_run"
        self._attr_device_info = DeviceInfo(identifiers={(K.DOMAIN, eid)}, name="Climate Cerberos",
                                            manufacturer="Climate Cerberos")

    @property
    def is_on(self) -> bool:
        return self.coordinator.dry_run

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_set_dry_run(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_set_dry_run(False)
