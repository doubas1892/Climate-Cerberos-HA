"""Number entities for live editing of core comfort temperatures."""
from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTemperature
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
    """Set up editable comfort base temperature entities."""
    coordinator: SmartCoordinator = entry.runtime_data
    async_add_entities(
        [
            BaseComfortTemperatureNumber(
                coordinator,
                key=K.base_key(K.SEASON_HEAT, "comfort"),
                translation_key="base_heat_comfort",
                icon="mdi:fire",
            ),
            BaseComfortTemperatureNumber(
                coordinator,
                key=K.base_key(K.SEASON_COOL, "comfort"),
                translation_key="base_cool_comfort",
                icon="mdi:snowflake",
            ),
        ]
    )


class BaseComfortTemperatureNumber(CoordinatorEntity[SmartCoordinator], NumberEntity):
    """Editable number entity for a global comfort base temperature."""

    _attr_has_entity_name = True
    _attr_native_min_value = 10.0
    _attr_native_max_value = 35.0
    _attr_native_step = 0.5
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_mode = NumberMode.BOX
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: SmartCoordinator,
        *,
        key: str,
        translation_key: str,
        icon: str,
    ) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_translation_key = translation_key
        self._attr_icon = icon
        eid = coordinator.entry.entry_id
        self._attr_unique_id = f"{eid}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(K.DOMAIN, eid)},
            name="Climate Cerberos",
            manufacturer="Climate Cerberos",
        )

    @property
    def native_value(self) -> float:
        val = self.coordinator.cfg.get(self._key, K.DEFAULTS.get(self._key, 22.0))
        return float(val)

    async def async_set_native_value(self, value: float) -> None:
        """Update runtime cfg, persist in options, and refresh."""
        snapped = round(float(value) * 2.0) / 2.0
        await self.coordinator.async_set_base_comfort(self._key, snapped)
