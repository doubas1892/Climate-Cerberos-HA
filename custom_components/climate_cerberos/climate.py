"""Wrapper climate entity per room: climate.smart_<room>."""
from __future__ import annotations

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.components.climate.const import PRESET_BOOST, PRESET_COMFORT, PRESET_ECO
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import const as K
from .coordinator import SmartCoordinator

_ACTION = {
    "cool": HVACAction.COOLING,
    "heat": HVACAction.HEATING,
    "fan_only": HVACAction.FAN,
    "off": HVACAction.OFF,
}


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    c: SmartCoordinator = entry.runtime_data
    async_add_entities(SmartRoomClimate(c, rid) for rid in c.rooms)


class SmartRoomClimate(CoordinatorEntity[SmartCoordinator], ClimateEntity):
    _attr_has_entity_name = True
    _attr_name = None
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.AUTO]
    _attr_preset_modes = [PRESET_COMFORT, PRESET_ECO, PRESET_BOOST]
    _attr_target_temperature_step = 0.5
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.PRESET_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    def __init__(self, coordinator: SmartCoordinator, rid: str) -> None:
        super().__init__(coordinator)
        self._room = coordinator.rooms[rid]
        eid = coordinator.entry.entry_id
        self._attr_unique_id = f"{eid}_{rid}"
        self._attr_min_temp = self._room.g(K.CONF_MIN_TEMP)
        self._attr_max_temp = self._room.g(K.CONF_MAX_TEMP)
        self._attr_device_info = DeviceInfo(
            identifiers={(K.DOMAIN, f"{eid}_{rid}")},
            name=f"Smart {self._room.name}",
            manufacturer="Climate Cerberos",
        )

    @property
    def hvac_mode(self) -> HVACMode:
        return HVACMode.AUTO if self._room.enabled else HVACMode.OFF

    @property
    def preset_mode(self) -> str:
        return self._room.profile

    @property
    def native_current_temperature(self) -> float | None:
        return self._room.room_temp(self.hass)

    @property
    def native_target_temperature(self) -> float | None:
        return self._room.decision.effective_target

    @property
    def hvac_action(self) -> HVACAction | None:
        """Estimated (setpoint vs. room, room temperature trend, unit sensor lift): the Daikin reports no hvac_action."""
        st = self.hass.states.get(self._room.g(K.CONF_CLIMATE_ENTITY))
        if st is None:
            return None
        if st.state == "heat":
            return HVACAction.HEATING if self._room.demand else HVACAction.IDLE
        if st.state == "cool":
            return HVACAction.COOLING if self._room.demand else HVACAction.IDLE
        return _ACTION.get(st.state, HVACAction.IDLE)

    @property
    def extra_state_attributes(self) -> dict:
        r, b, d = self._room, self.coordinator.budget, self._room.decision
        return {
            "dry_run": self.coordinator.dry_run,
            "would_do": r.would_do,
            "decision": d.hvac_mode,
            "reasons": d.reasons,
            "bias_trim": round(r.trim, 2),
            "bias_trim_cool": round(r.trim_cool, 2),
            "unit_setpoint": d.unit_setpoint,
            "season": self.coordinator.season,
            "budget_mode": str(b.mode),
            "bias": round(r.bias(self.hass, self.coordinator, d.effective_target if d.effective_target is not None else 22.0), 2),
            "manual_shift": r.manual_shift,
            "night": r.night,
            "night_off": r.night_off,
            "extra_mode": r.extra_on,
            "window_blocked": r.window_blocked,
            "in_fallback": r.in_fallback,
            "hold_until": dt_util.as_local(r.hold_until).isoformat() if r.hold_until else None,
            "compressor_estimated": r.demand,
            "compressor_since": dt_util.as_local(r.demand_since).isoformat() if r.demand_since else None,
            "compressor_starts_24h": r.starts_24h(dt_util.utcnow()),
            "compressor_hold": r.comp_hold,
            "compressor_evidence": r.demand_evidence,
            "room_trend_c_per_h": round(r.trend, 2) if r.trend is not None else None,
            "room_direction": {1: "rising", -1: "falling"}.get(r.trend_dir, "flat"),
            "room_direction_since": dt_util.as_local(r.trend_dir_since).isoformat() if r.trend_dir_since else None,
            "room_trend_vs_drift": round(r.trend_excess, 2) if r.trend_excess is not None else None,
            "unit_sensor_lift": round(r.unit_lift, 1) if r.unit_lift is not None else None,
            "verifying_external_change": r._suspect is not None,  # noqa: SLF001
            "writes": r.writes,
            "skipped_by_budget": r.skipped,
            "last_error": r.last_error,
            "learning_mae_1h": r.learner.state.rolling_mae_1h,
            "learning_last_abs_error": r.last_abs_error,
            "learning_pred_1h": r.last_prediction_1h,
            "learning_beta_heat": round(r.learner.state.modes["heat"].beta, 3),
            "learning_beta_std_heat": round(r.learner.state.modes["heat"].beta_std, 3),
            "learning_gain_heat": round(r.learner.state.modes["heat"].gain_g, 3),
            "learning_bandwidth_heat": round(r.learner.state.modes["heat"].bandwidth_w, 2),
            "learning_beta_cool": round(r.learner.state.modes["cool"].beta, 3),
            "learning_cooling_k": round(r.learner.state.physics.cooling_k, 4),
            "learning_solar_s": round(r.learner.state.physics.solar_s, 5),
            "learning_confidence_heat": r.learner.confidence_weight("heat"),
            "learning_ready": r.learner.is_ready_for_control(self.coordinator.season),
        }

    async def _changed(self) -> None:
        await self.coordinator._store.async_save(self.coordinator._dump())  # noqa: SLF001
        await self.coordinator.async_request_refresh()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        self._room.enabled = hvac_mode != HVACMode.OFF
        self._room.hold_until = None
        await self._changed()

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        self._room.profile, self._room.manual_shift = preset_mode, 0.0
        await self._changed()

    async def async_set_temperature(self, **kwargs) -> None:
        if (t := kwargs.get(ATTR_TEMPERATURE)) is not None and self._room.decision.effective_target is not None:
            shift = self._room.manual_shift + (t - self._room.decision.effective_target)
            self._room.manual_shift = max(-4.0, min(4.0, round(shift * 2) / 2))
        await self._changed()
