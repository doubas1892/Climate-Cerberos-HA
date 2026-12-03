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
        st = self.hass.states.get(self._room.g(K.CONF_CLIMATE_ENTITY))
        return _ACTION.get(st.state, HVACAction.IDLE) if st else None

    @property
    def extra_state_attributes(self) -> dict:
        r, b, d = self._room, self.coordinator.budget, self._room.decision
        return {
            "dry_run": self.coordinator.dry_run,
            "would_do": r.would_do,
            "decision": d.hvac_mode,
            "reasons": d.reasons,
            "unit_setpoint": d.unit_setpoint,
            "season": self.coordinator.season,
            "budget_mode": str(b.mode),
            "bias": round(r.bias(self.hass, self.coordinator, d.effective_target or 22.0), 2),
            "manual_shift": r.manual_shift,
            "night": r.night,
            "night_off": r.night_off,
            "extra_mode": r.extra_on,
            "window_blocked": r.window_blocked,
            "in_fallback": r.in_fallback,
            "hold_until": r.hold_until.isoformat() if r.hold_until else None,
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
        if (t := kwargs.get(ATTR_TEMPERATURE)) is not None and self._room.decision.effective_target:
            shift = self._room.manual_shift + (t - self._room.decision.effective_target)
            self._room.manual_shift = max(-4.0, min(4.0, round(shift * 2) / 2))
        await self._changed()
