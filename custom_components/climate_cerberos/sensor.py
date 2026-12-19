"""Diagnostic sensors: budget, season, derived outlook."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfTemperature, UnitOfTime
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import const as K
from .budget import BudgetMode
from .coordinator import SmartCoordinator


@dataclass(frozen=True, kw_only=True)
class Desc(SensorEntityDescription):
    value: Callable[[SmartCoordinator], Any]


def _t(key: str, attr: str) -> Desc:
    return Desc(
        key=key,
        translation_key=key,
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda c, a=attr: getattr(c.outlook, a) if c.outlook.valid else None,
    )


SENSORS: tuple[Desc, ...] = (
    Desc(
        key="budget_mode",
        translation_key="budget_mode",
        device_class=SensorDeviceClass.ENUM,
        options=[m.value for m in BudgetMode],
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda c: str(c.budget.mode),
    ),
    Desc(
        key="budget_remaining",
        translation_key="budget_remaining",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda c: c.budget.remaining,
    ),
    Desc(
        key="budget_spendable",
        translation_key="budget_spendable",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda c: round(c.budget.spendable, 1),
    ),
    Desc(
        key="polling_per_hour",
        translation_key="polling_per_hour",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda c: round(c.budget.polling_per_hour(dt_util.utcnow()), 2),
    ),
    Desc(
        key="hours_to_reset",
        translation_key="hours_to_reset",
        native_unit_of_measurement=UnitOfTime.HOURS,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda c: round(c.budget.hours_to_reset(dt_util.utcnow()), 1),
    ),
    Desc(
        key="season",
        translation_key="season",
        device_class=SensorDeviceClass.ENUM,
        options=[K.SEASON_COOL, K.SEASON_HEAT, K.SEASON_OFF],
        value=lambda c: c.season,
    ),
    Desc(
        key="compressor_starts_24h",
        name="Compressor starts (24 h, estimated)",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda c: sum(r.starts_24h(dt_util.utcnow()) for r in c.rooms.values()),
    ),
    _t("outlook_avg_4h", "avg_4h"),
    _t("outlook_avg_12h", "avg_12h"),
    _t("outlook_avg_24h", "avg_24h"),
    _t("outlook_max_12h", "max_12h"),
    _t("outlook_min_12h", "min_12h"),
    Desc(
        key="sunny_hours_4h",
        translation_key="sunny_hours_4h",
        value=lambda c: c.outlook.sunny_hours_4h,
    ),
)


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    c: SmartCoordinator = entry.runtime_data
    async_add_entities(
        [*(SmartSensor(c, d) for d in SENSORS), *(SmartRoomLearningSensor(c, rid) for rid in c.rooms)]
    )


class SmartSensor(CoordinatorEntity[SmartCoordinator], SensorEntity):
    _attr_has_entity_name = True
    entity_description: Desc

    def __init__(self, coordinator: SmartCoordinator, desc: Desc) -> None:
        super().__init__(coordinator)
        self.entity_description = desc
        eid = coordinator.entry.entry_id
        self._attr_unique_id = f"{eid}_{desc.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(K.DOMAIN, eid)},
            name="Daikin Autopilot",
            manufacturer="Daikin Autopilot",
        )

    @property
    def native_value(self):
        return self.entity_description.value(self.coordinator)


class SmartRoomLearningSensor(CoordinatorEntity[SmartCoordinator], SensorEntity):
    """Per-room diagnostic sensor for learned model parameters and prediction error."""

    _attr_has_entity_name = True
    _attr_translation_key = "learning_diagnostics"
    _attr_icon = "mdi:chart-line"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    def __init__(self, coordinator: SmartCoordinator, rid: str) -> None:
        super().__init__(coordinator)
        self._room = coordinator.rooms[rid]
        eid = coordinator.entry.entry_id
        self._attr_unique_id = f"{eid}_{rid}_learning_diagnostics"
        self._attr_device_info = DeviceInfo(
            identifiers={(K.DOMAIN, f"{eid}_{rid}")},
            name=f"Smart {self._room.name}",
            manufacturer="Daikin Autopilot",
        )

    @property
    def native_value(self):
        mae = self._room.learner.state.rolling_mae_1h
        return round(mae, 3) if mae is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        st = self._room.learner.state
        heat = st.modes.get("heat")
        cool = st.modes.get("cool")
        phys = st.physics
        ext_temp = self._room.room_temp(self.hass)
        deviation = (
            round(ext_temp - self._room.decision.effective_target, 2)
            if ext_temp is not None and self._room.decision.effective_target is not None
            else None
        )
        return {
            "room_temp_deviation": deviation,
            "last_prediction_1h": self._room.last_prediction_1h,
            "last_abs_error": self._room.last_abs_error,
            "ready_for_control": self._room.learner.is_ready_for_control(self.coordinator.season),
            "confidence_heat": self._room.learner.confidence_weight("heat"),
            "confidence_cool": self._room.learner.confidence_weight("cool"),
            "beta_heat": round(heat.beta, 3) if heat else None,
            "beta_std_heat": round(heat.beta_std, 3) if heat else None,
            "gain_heat": round(heat.gain_g, 3) if heat else None,
            "bandwidth_heat": round(heat.bandwidth_w, 2) if heat else None,
            "samples_heat": heat.samples_count if heat else 0,
            "beta_cool": round(cool.beta, 3) if cool else None,
            "gain_cool": round(cool.gain_g, 3) if cool else None,
            "cooling_k": round(phys.cooling_k, 4),
            "solar_s": round(phys.solar_s, 5),
            "physics_samples": phys.samples_count,
            "last_updated": st.last_updated,
        }
