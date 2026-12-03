"""One controller per Daikin unit: evaluates policy, writes only when needed."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from . import const as K
from .learning import AutopilotLearner, LearnerState, TelemetryPoint
from .policy import (
    Decision,
    boiler_blocks,
    compute_target,
    compute_throttle_adjustment,
    cutoff_active,
    is_solar_gain_active,
    night_active,
    night_off_active,
    night_settings,
)

from .pump_guard import ACTIVE_MODES

if TYPE_CHECKING:
    from .coordinator import SmartCoordinator

_LOGGER = logging.getLogger(__name__)
_BAD = (STATE_UNAVAILABLE, STATE_UNKNOWN, None)
_CUT_HYST = 0.5  # same hysteresis as policy.cutoff_active(): the cut-off releases this far inside the limit


def _float(state: State | None) -> float | None:
    if state is None or state.state in _BAD:
        return None
    try:
        return float(state.state)
    except ValueError:
        return None


class RoomController:
    def __init__(self, rid: str, conf: dict) -> None:
        self.id, self.conf, self.name = rid, K.migrate_room(conf), conf[K.CONF_NAME]
        self.profile, self.enabled, self.manual_shift = "comfort", True, 0.0
        self.bias_run = self.bias_idle = 0.0
        self.n_run = self.n_idle = 0
        self.last_write: datetime | None = None
        self.expected: dict | None = None
        self.hold_until: datetime | None = None
        self.window_blocked = False
        self.cut = False
        self.night = False  # inside the night window (and room takes part)
        self.night_off = False  # night: unit kept off, room holds its temperature
        self.night_cfg: dict | None = None  # effective night settings of this room (None = no night mode)
        self.extra_on = False  # at least one modifier ("gaming/extra") entity is on
        self.in_fallback = False
        self.fallback_applied: str | None = None  # schedule option currently selected by the fallback
        self.decision = Decision("hold")
        self.skipped = self.writes = 0
        self.last_error: str | None = None
        self.would_do: str | None = None  # dry-run: what would have been sent
        self.stop_kind: str | None = None  # why this tick's "off" decision was made, when the pump guard may postpone it
        self.pump_fb_sp: float | None = None  # setpoint of the pump-guard fallback while it keeps the unit running
        self.pump_near = False  # latched: room reached its target during the minimum run
        self.learner = AutopilotLearner()
        self._telemetry: list[TelemetryPoint] = []
        self._pending_pred: tuple[datetime, float] | None = None
        self._last_fit: datetime | None = None
        self.last_prediction_1h: float | None = None
        self.last_abs_error: float | None = None

    def g(self, key: str):
        return K.rget(self.conf, key)

    # -- inputs -------------------------------------------------------------
    def room_temp(self, hass: HomeAssistant) -> float | None:
        return _float(hass.states.get(self.g(K.CONF_TEMP_ENTITY)))

    def compute_unit_setpoint_heat(
        self,
        target_room: float,
        room_temp: float,
        outdoor_temp: float | None,
        cloudiness: float | None,
        sun_elevation: float | None,
        lo: float,
        hi: float,
        step: float,
    ) -> tuple[float, float]:
        """Compute a gentle Daikin target setpoint during heating so the room stays around target_room without overshooting and cycling the unit off."""
        raw_default = self.g(K.CONF_DEFAULT_BIAS)
        base_offset = float(raw_default) if raw_default is not None else -1.5
        if base_offset > 0:
            # Flip legacy positive default_bias so it acts as a taming offset rather than adding heat
            base_offset = -base_offset
        base_offset = max(-3.0, min(0.5, base_offset))

        room_error = target_room - room_temp
        if room_error > 0.3:
            dynamic_adj = min(1.0, (room_error - 0.3) * 0.6)
        else:
            dynamic_adj = max(-1.5, (room_error - 0.3) * 0.8)

        cold_adj = 0.0
        if outdoor_temp is not None and outdoor_temp < 10.0:
            cold_adj = min(0.5, (10.0 - outdoor_temp) / 30.0)

        solar_adj = 0.0
        if is_solar_gain_active(self.conf, cloudiness, sun_elevation):
            solar_adj = -0.5

        effective_bias = max(-3.5, min(1.5, base_offset + dynamic_adj + cold_adj + solar_adj))
        raw_unit = target_room + effective_bias
        unit_sp = max(lo, min(hi, round(raw_unit / step) * step))
        return unit_sp, effective_bias

    def bias(self, hass: HomeAssistant | None = None, c: SmartCoordinator | None = None, target_temp: float = 22.0) -> float:
        """Correction model (bias) for cooling / general setpoint adjustment."""
        default_b = float(self.g(K.CONF_DEFAULT_BIAS) or 0.5)
        if self.n_run < 10:
            weight = self.n_run / 10.0
            learned = self.bias_run if self.n_run > 0 else 0.0
            base_corr = (1.0 - weight) * default_b + weight * learned
        else:
            base_corr = self.bias_run

        if hass is None or c is None:
            return max(-2.0, min(3.5, base_corr))

        outdoor_temp = None
        if (o_ent := c.cfg.get(K.CONF_OUTDOOR_TEMP_ENTITY)) and (st := hass.states.get(o_ent)):
            try:
                outdoor_temp = float(st.state)
            except ValueError:
                pass
        if outdoor_temp is None and c.outlook.valid and c.outlook.now_temp is not None:
            outdoor_temp = c.outlook.now_temp

        weather_factor = 0.0
        if outdoor_temp is not None:
            weather_factor = max(0.0, (15.0 - outdoor_temp) / 25.0) * 0.5

        setpoint_factor = max(0.0, (target_temp - 20.0) * 0.05)

        solar_factor = 0.0
        if is_solar_gain_active(c.cfg, c.cloudiness, c.sun_elevation):
            clear_share = max(0.0, min(1.0, (100.0 - float(c.cloudiness)) / 100.0))
            solar_factor = 0.4 * clear_share

        total_bias = base_corr + weather_factor + setpoint_factor - solar_factor

        mode_key = c.season if c.season in ("heat", "cool") else "heat"
        if self.learner.is_ready_for_control(mode_key):
            w_conf = self.learner.confidence_weight(mode_key)
            learned_bias = self.learner.get_effective_bias(mode_key)
            total_bias = (1.0 - w_conf) * total_bias + w_conf * learned_bias

        return max(-2.0, min(3.5, total_bias))

    def _present(self, hass: HomeAssistant, c: SmartCoordinator) -> bool | None:
        """Room presence sensors: at least one on = present. All unusable -> global presence."""
        states = [st for e in self.g(K.CONF_ROOM_PRESENCE) if (st := hass.states.get(e)) and st.state not in _BAD]
        if states:
            return any(st.state == STATE_ON for st in states)
        return c.present

    def fallback_option(self, season: str) -> str | None:
        """Schedule option for an exhausted API budget: own one for heating and for cooling."""
        key = {K.SEASON_HEAT: K.CONF_FALLBACK_HEAT, K.SEASON_COOL: K.CONF_FALLBACK_COOL}.get(season)
        return self.g(key) if key else None

    # -- pump guard helpers ---------------------------------------------------
    def is_active(self, hass: HomeAssistant) -> bool | None:
        """Unit in a compressor mode (heat/cool/...)? None = unknown (entity unavailable)."""
        st = hass.states.get(self.g(K.CONF_CLIMATE_ENTITY))
        if st is None or st.state in _BAD:
            return None
        return st.state in ACTIVE_MODES

    def unit_mode(self, hass: HomeAssistant) -> str | None:
        st = hass.states.get(self.g(K.CONF_CLIMATE_ENTITY))
        return st.state if st is not None and st.state in (K.SEASON_HEAT, K.SEASON_COOL) else None

    def _stoppable(self, kind: str, decision: Decision) -> Decision:
        """Mark an "off" decision that the pump guard may postpone.

        Only comfort driven stops are marked (season, cut-off, night off). Window, boiler,
        extra mode and a room switched off by the user always go through immediately.
        """
        self.stop_kind = kind
        return decision

    @staticmethod
    def _clamp_sp(value: float, lo: float, hi: float, step: float) -> float:
        return max(lo, min(hi, round(value / step) * step))

    def pump_restart_threshold(self, mode: str) -> float | None:
        """Room temperature at which the decision that stopped the unit would start it again."""
        if mode not in (K.SEASON_HEAT, K.SEASON_COOL):
            return None
        heat = mode == K.SEASON_HEAT
        if self.stop_kind == "cutoff":
            lim = self.conf.get(K.CONF_TOO_HOT_OFF if heat else K.CONF_TOO_COLD_OFF)
            if lim is None:
                return None
            return float(lim) - _CUT_HYST if heat else float(lim) + _CUT_HYST
        if self.stop_kind == "night" and self.night_cfg:
            fb = self.night_cfg.get(K.CONF_NIGHT_FALLBACK_HEAT if heat else K.CONF_NIGHT_FALLBACK_COOL)
            return None if fb is None else float(fb)
        return None  # season off: restarted by an event, not by a temperature

    def passive_drift_per_hour(self, hass: HomeAssistant, c: SmartCoordinator) -> float | None:
        """Learned drift of the room temperature (°C/h) with the unit idle: outdoor + sun."""
        temp = self.room_temp(hass)
        outdoor, solar = self._outdoor_and_solar(hass, c)
        if temp is None or outdoor is None:
            return None
        phys = self.learner.state.physics
        return -phys.cooling_k * (temp - outdoor) + phys.solar_s * solar

    def pump_headroom(self, hass: HomeAssistant, mode: str) -> float:
        """Distance to the room's own limit: the room with most headroom is best to keep the pump running."""
        temp = self.room_temp(hass)
        if temp is None:
            return float("-inf")
        if mode == K.SEASON_HEAT:
            lim = self.conf.get(K.CONF_TOO_HOT_OFF)
            return (float(lim) if lim is not None else float(self.g(K.CONF_MAX_TEMP))) - temp
        lim = self.conf.get(K.CONF_TOO_COLD_OFF)
        return temp - (float(lim) if lim is not None else float(self.g(K.CONF_MIN_TEMP)))

    def pump_start_critical(self, hass: HomeAssistant, mode: str) -> bool:
        """Room beyond its own temperature limits: the restart lock must not hold it back."""
        temp = self.room_temp(hass)
        if temp is None:
            return False
        if mode == K.SEASON_HEAT:
            return temp < float(self.g(K.CONF_MIN_TEMP))
        return temp > float(self.g(K.CONF_MAX_TEMP))

    def pump_keep_running(self, c: SmartCoordinator, why: str) -> Decision | None:
        """Replace an "off" decision by an aggressive fallback: unit stays on, setpoint moved away.

        The fallback setpoint is computed once and then kept (no creeping), so it costs one
        write; the normal write gating (hysteresis, interval, API budget) still applies.
        """
        hass = c.hass
        st = hass.states.get(self.g(K.CONF_CLIMATE_ENTITY))
        mode = self.unit_mode(hass)
        if mode is None and c.season in (K.SEASON_HEAT, K.SEASON_COOL):
            mode = c.season
        if st is None or mode is None:
            return None
        fstep = c.pump_guard.cfg.fallback_step_c
        if fstep <= 0:  # fallback disabled: just do not switch off
            return Decision("hold", reasons=[f"pump guard: unit kept running ({why})"])
        if self.pump_fb_sp is None:
            attrs = st.attributes
            step = float(attrs.get("target_temp_step") or 0.5)
            lo, hi = float(attrs.get("min_temp") or 16), float(attrs.get("max_temp") or 30)
            anchors: list[float] = []
            for key in (ATTR_TEMPERATURE, "current_temperature"):
                try:
                    anchors.append(float(attrs.get(key)))
                except (TypeError, ValueError):
                    pass
            if mode == K.SEASON_HEAT:
                raw = (min(anchors) if anchors else lo + fstep) - fstep
            else:
                raw = (max(anchors) if anchors else hi - fstep) + fstep
            self.pump_fb_sp = self._clamp_sp(raw, lo, hi, step)
            _LOGGER.info("%s: pump guard keeps the unit running (%s), fallback setpoint %g°C", self.name, why, self.pump_fb_sp)
        sp = self.pump_fb_sp
        return Decision(
            mode, sp, None, sp, K.Priority.COMFORT,
            [f"pump guard: unit kept running ({why}), fallback setpoint {sp:g}°C"],
        )

    def _pump_fallback_shift(self, c: SmartCoordinator, now: datetime, season: str, temp: float, target: float) -> float:
        """Aggressive fallback while the minimum run is on and the room has reached its target."""
        g = c.pump_guard
        if not g.cfg.enabled or not g.run_locked(now) or self.is_active(c.hass) is not True:
            self.pump_near = False
            return 0.0
        if not self.pump_near:
            self.pump_near = g.near_target(season, temp, target)
        if not self.pump_near or g.cfg.fallback_step_c <= 0:
            return 0.0
        return -g.cfg.fallback_step_c if season == K.SEASON_HEAT else g.cfg.fallback_step_c

    def _update_windows(self, hass: HomeAssistant, now: datetime, cfg: dict) -> None:
        states = [s for e in self.g(K.CONF_WINDOW_ENTITIES) if (s := hass.states.get(e))]
        if not states:
            self.window_blocked = False
            return
        opened = [s for s in states if s.state == STATE_ON]
        if opened:
            delay = timedelta(minutes=cfg[K.CONF_WINDOW_OPEN_DELAY])
            if any(now - s.last_changed >= delay for s in opened):
                self.window_blocked = True
        elif self.window_blocked:
            delay = timedelta(minutes=cfg[K.CONF_WINDOW_CLOSE_DELAY])
            if now - max(s.last_changed for s in states) >= delay:
                self.window_blocked = False

    # -- learning -------------------------------------------------------------
    def learn_bias(self, hass: HomeAssistant, now: datetime) -> None:
        st = hass.states.get(self.g(K.CONF_CLIMATE_ENTITY))
        ext = self.room_temp(hass)
        if st is None or ext is None or st.state in _BAD:
            return
        if self.last_write and now - self.last_write < timedelta(minutes=10):
            return
        try:
            internal = float(st.attributes.get("current_temperature"))
        except (TypeError, ValueError):
            return
        diff = internal - ext
        if abs(diff) > 5:
            return
        a = 0.02
        if st.state in (K.SEASON_COOL, K.SEASON_HEAT):
            self.bias_run += a * (diff - self.bias_run) if self.n_run else diff - self.bias_run
            self.n_run += 1
        else:
            self.bias_idle += a * (diff - self.bias_idle) if self.n_idle else diff - self.bias_idle
            self.n_idle += 1

    def check_external(self, new: State, now: datetime, cfg: dict) -> None:
        """State differs from what we last wrote -> someone else changed it (remote/app)."""
        if self.expected is None or self.last_write is None or self.in_fallback:
            return
        if now - self.last_write < timedelta(minutes=cfg[K.CONF_SETTLE_MIN]) or new.state in _BAD:
            return
        exp_t = self.expected.get("temp")
        try:
            cur_t = float(new.attributes.get(ATTR_TEMPERATURE))
        except (TypeError, ValueError):
            cur_t = None
        tol = max(cfg[K.CONF_WRITE_HYST], 0.5) + 0.01
        if new.state != self.expected["mode"] or (
            exp_t is not None and cur_t is not None and abs(cur_t - exp_t) > tol
        ):
            self.hold_until = now + timedelta(minutes=cfg[K.CONF_HOLD_MIN])
            self.expected = None
            _LOGGER.info("%s: external change detected, holding until %s", self.name, self.hold_until)

    # -- decision ---------------------------------------------------------------
    def evaluate(self, c: SmartCoordinator, now: datetime) -> Decision:
        cfg, hass = c.cfg, c.hass
        P = K.Priority
        self.stop_kind = None
        local_t = dt_util.as_local(now).time()
        self.night_cfg = night_settings(cfg, self.conf)
        self.night = False
        if self.night_cfg:
            sched = self.night_cfg.get(K.CONF_NIGHT_SCHEDULE)
            st = hass.states.get(sched) if sched else None
            self.night = night_active(self.night_cfg, local_t, st.state if st else None)
        if not self.night:
            self.night_off = False

        if not self.enabled:
            return Decision("off", priority=P.USER, reasons=["smart control off"])
        if self.hold_until and now < self.hold_until:
            return Decision("hold", reasons=[f"manual hold until {dt_util.as_local(self.hold_until):%H:%M}"])

        self._update_windows(hass, now, cfg)
        if self.window_blocked:
            return Decision(cfg[K.CONF_WINDOW_ACTION], priority=P.SAFETY, reasons=["window open"])

        season = c.season
        if season == K.SEASON_OFF:
            return self._stoppable("season", Decision("off", priority=P.COMFORT, reasons=["season: off"]))
        if season == K.SEASON_COOL and boiler_blocks(
            cfg, self.conf, dt_util.as_local(now).time(), c.boiler_trigger_on
        ):
            return Decision(cfg[K.CONF_BOILER_ACTION], priority=P.SAFETY, reasons=["boiler has the heat pump"])

        temp = self.room_temp(hass)
        if temp is None:
            return Decision("hold", reasons=["room temperature unavailable"])

        throttle_shift = compute_throttle_adjustment(season, temp, self.conf)
        self.cut = cutoff_active(season, temp, self.conf, self.cut)
        if self.cut:
            return self._stoppable("cutoff", Decision("off", priority=P.USER, reasons=[f"room {temp:g}°C beyond cut-off"]))

        mods = self.g(K.CONF_MODIFIER_ENTITY)
        self.extra_on = any(hass.states.is_state(e, STATE_ON) for e in mods)
        extra_offset = 0.0
        if self.extra_on:
            if self.g(K.CONF_MODIFIER_ACTION) == K.MOD_OFF:
                return Decision("off", priority=P.COMFORT, reasons=["extra mode on: unit off"])
            extra_offset = float(
                self.g(K.CONF_MODIFIER_COOL if season == K.SEASON_COOL else K.CONF_MODIFIER_HEAT) or 0.0
            )

        prio_mode = self.g(K.CONF_MODE_PRIORITY) or K.MODE_PRIO_EXTRA_NIGHT_PRESENCE
        present_val = self._present(hass, c)
        eff_present = present_val
        eff_night = self.night
        eff_extra = self.extra_on
        if prio_mode == K.MODE_PRIO_PRESENCE_NIGHT_EXTRA and present_val is False:
            eff_extra = False
        elif prio_mode == K.MODE_PRIO_NIGHT_EXTRA_PRESENCE and self.night:
            eff_present = None

        if self.night:
            nc = self.night_cfg
            self.night_off = night_off_active(season, temp, nc, self.night_off)
            if self.night_off:
                fb = nc[K.CONF_NIGHT_FALLBACK_COOL if season == K.SEASON_COOL else K.CONF_NIGHT_FALLBACK_HEAT]
                m = nc[K.CONF_NIGHT_OFF_MARGIN]
                way = (
                    f"room {temp:g}°C ≤ {fb - m:g}°C, on again at ≥ {fb:g}°C"
                    if season == K.SEASON_COOL
                    else f"room {temp:g}°C ≥ {fb + m:g}°C, on again at ≤ {fb:g}°C"
                )
                return self._stoppable("night", Decision("off", priority=P.COMFORT, reasons=[f"night off: {way}"]))

        res = compute_target(
            cfg,
            self.conf,
            season,
            self.profile,
            outlook=c.outlook,
            cheap=c.cheap,
            cloudiness=c.cloudiness,
            sun_elevation=c.sun_elevation,
            present=eff_present,
            modifier_on=eff_extra,
            manual_shift=self.manual_shift + throttle_shift,
            night=eff_night,
            night_cfg=self.night_cfg,
        )

        # Safety / kill-switch check includes extra_mode offset so hard room limits always win
        effective_eval_temp = temp + (extra_offset if eff_extra else 0.0)
        if cutoff_active(season, effective_eval_temp, self.conf, self.cut):
            self.cut = True
            return self._stoppable(
                "cutoff",
                Decision("off", priority=P.USER, reasons=[f"kill switch: effective temp {effective_eval_temp:g}°C beyond limit"]),
            )

        if throttle_shift != 0:
            res.reasons.append(f"soft throttle {throttle_shift:+g}°C")

        st = hass.states.get(self.g(K.CONF_CLIMATE_ENTITY))
        attrs = st.attributes if st else {}
        step = float(attrs.get("target_temp_step") or 0.5)
        lo, hi = float(attrs.get("min_temp") or 16), float(attrs.get("max_temp") or 30)

        outdoor_temp = None
        if (o_ent := cfg.get(K.CONF_OUTDOOR_TEMP_ENTITY)) and (ost := hass.states.get(o_ent)):
            try:
                outdoor_temp = float(ost.state)
            except ValueError:
                pass
        if outdoor_temp is None and c.outlook.valid and c.outlook.now_temp is not None:
            outdoor_temp = c.outlook.now_temp

        if season == K.SEASON_HEAT:
            unit_sp, bias = self.compute_unit_setpoint_heat(
                res.setpoint, temp, outdoor_temp, c.cloudiness, c.sun_elevation, lo, hi, step
            )
            core_unit_sp, _ = self.compute_unit_setpoint_heat(
                res.core, temp, outdoor_temp, c.cloudiness, c.sun_elevation, lo, hi, step
            )
        else:
            bias = self.bias(hass, c, res.setpoint)
            unit_sp = max(lo, min(hi, round((res.setpoint + bias) / step) * step))
            core_unit_sp = max(lo, min(hi, round((res.core + bias) / step) * step))

        reasons = res.reasons + [f"bias {bias:+.1f}"]
        shift = self._pump_fallback_shift(c, now, season, temp, res.setpoint)
        if shift:  # minimum pump run + target reached: move the unit setpoint away, keep the pump running
            unit_sp = self._clamp_sp(unit_sp + shift, lo, hi, step)
            core_unit_sp = self._clamp_sp(core_unit_sp + shift, lo, hi, step)
            reasons.append(f"pump guard: min run {c.pump_guard.minutes_left(now):.0f} min left, fallback {shift:+g}°C")
        return Decision(season, unit_sp, res.setpoint, core_unit_sp, P.COMFORT, reasons)

    # -- actuation ---------------------------------------------------------------
    async def async_apply(self, c: SmartCoordinator, d: Decision, now: datetime) -> None:
        P = K.Priority
        if d.hvac_mode == "hold" or (self.in_fallback and d.priority != P.SAFETY):
            return
        ent = self.g(K.CONF_CLIMATE_ENTITY)
        st = c.hass.states.get(ent)
        if st is None or st.state in _BAD:
            return
        active = d.hvac_mode in (K.SEASON_COOL, K.SEASON_HEAT)
        hyst = c.cfg[K.CONF_WRITE_HYST] * c.budget.hysteresis_factor
        try:
            cur_t = float(st.attributes.get(ATTR_TEMPERATURE))
        except (TypeError, ValueError):
            cur_t = None

        mode_diff = st.state != d.hvac_mode
        temp_diff = active and (cur_t is None or abs(cur_t - d.unit_setpoint) >= hyst)
        if not mode_diff and not temp_diff:
            self.would_do = None
            if not c.dry_run:
                self.expected = {"mode": d.hvac_mode, "temp": cur_t if active else None}
            return

        prio = P.USER if mode_diff and d.priority > P.USER else d.priority
        if not mode_diff and cur_t is not None and abs(cur_t - d.core_unit_setpoint) < hyst:
            prio = P.OPTIMIZE  # only soft shifts (tariff/forecast/lux) want the change

        min_gap = timedelta(minutes=c.cfg[K.CONF_MIN_INTERVAL]) * c.budget.interval_factor
        if prio > P.SAFETY and self.last_write and now - self.last_write < min_gap:
            return
        if not c.budget.can_write(prio, now):
            self.skipped += 1
            return

        if c.dry_run:
            msg = d.hvac_mode + (f" @ {d.unit_setpoint:g}°C" if active else "") + f" (P{int(prio)})"
            if msg != self.would_do:
                _LOGGER.info("[dry-run] %s: would set %s | %s", self.name, msg, ", ".join(d.reasons))
            self.would_do = msg
            return

        self.would_do = None
        try:
            if active:
                data = {ATTR_ENTITY_ID: ent, ATTR_TEMPERATURE: d.unit_setpoint}
                if mode_diff:
                    data["hvac_mode"] = d.hvac_mode
                await c.async_write("climate", "set_temperature", data, 2.0 if mode_diff else 1.0)
            else:
                await c.async_write("climate", "set_hvac_mode", {ATTR_ENTITY_ID: ent, "hvac_mode": d.hvac_mode}, 1.0)
        except HomeAssistantError as err:
            self.last_error = str(err)
            _LOGGER.warning("%s: write failed: %s", self.name, err)
            return

        self.last_write, self.writes, self.last_error = now, self.writes + 1, None
        self.expected = {"mode": d.hvac_mode, "temp": d.unit_setpoint if active else None}

    # -- persistence -----------------------------------------------------------------
    def _outdoor_and_solar(self, hass: HomeAssistant, c: SmartCoordinator) -> tuple[float | None, float]:
        outdoor_temp = None
        if (o_ent := c.cfg.get(K.CONF_OUTDOOR_TEMP_ENTITY)) and (ost := hass.states.get(o_ent)):
            try:
                outdoor_temp = float(ost.state)
            except ValueError:
                pass
        if outdoor_temp is None and c.outlook.valid and c.outlook.now_temp is not None:
            outdoor_temp = c.outlook.now_temp

        solar_wm2 = 0.0
        if c.cloudiness is not None:
            clear_ratio = max(0.0, min(1.0, (100.0 - float(c.cloudiness)) / 100.0))
            elev_factor = 0.0
            if c.sun_elevation is not None and c.sun_elevation > 0:
                elev_factor = min(1.0, c.sun_elevation / 60.0)
            solar_wm2 = round(800.0 * clear_ratio * elev_factor, 1)
        return outdoor_temp, solar_wm2

    def record_telemetry(self, hass: HomeAssistant, c: SmartCoordinator, now: datetime) -> None:
        """Collect room telemetry, evaluate past 1h prediction, fit model, and forecast."""
        ext = self.room_temp(hass)
        st = hass.states.get(self.g(K.CONF_CLIMATE_ENTITY))
        unit_temp = None
        setpoint = None
        hvac_mode = "unavailable"
        is_error = False

        if st is not None and st.state not in _BAD:
            hvac_mode = st.state
            try:
                if st.attributes.get("current_temperature") is not None:
                    unit_temp = float(st.attributes.get("current_temperature"))
            except (TypeError, ValueError):
                pass
            try:
                if st.attributes.get(ATTR_TEMPERATURE) is not None:
                    setpoint = float(st.attributes.get(ATTR_TEMPERATURE))
            except (TypeError, ValueError):
                pass
        elif st is not None and st.state == "unavailable":
            is_error = True

        outdoor_temp, solar_wm2 = self._outdoor_and_solar(hass, c)
        cmd_recent = bool(self.last_write and (now - self.last_write) < timedelta(minutes=10))

        pt = TelemetryPoint(
            timestamp=now,
            ext_temp=ext,
            unit_temp=unit_temp,
            setpoint=setpoint,
            hvac_mode=hvac_mode,
            outdoor_temp=outdoor_temp,
            solar_wm2=solar_wm2,
            is_window_open=self.window_blocked,
            is_boost=(self.profile == "boost"),
            is_error=is_error,
            command_sent_recently=cmd_recent,
        )
        self._telemetry.append(pt)
        cutoff = now - timedelta(hours=48)
        self._telemetry = [p for p in self._telemetry if p.timestamp >= cutoff]

        if ext is not None and self._pending_pred is not None:
            pred_due, pred_temp = self._pending_pred
            if now >= pred_due:
                if now - pred_due <= timedelta(minutes=15):
                    self.last_abs_error = round(
                        self.learner.evaluate_past_prediction(pred_temp, ext), 3
                    )
                else:
                    self.last_abs_error = None
                self._pending_pred = None

        if self._last_fit is None or (now - self._last_fit) >= timedelta(minutes=15):
            self._last_fit = now
            self.learner.update_beta_from_points(self._telemetry, reference_now=now)
            windows = self.learner.build_30m_windows(self._telemetry)
            if windows:
                self.learner.fit_physics_and_gain(windows, reference_now=now)

        if ext is not None and self._pending_pred is None:
            pred = self.learner.predict_future_temp(self._telemetry, horizon_minutes=60, step_minutes=10)
            if pred is not None:
                self.last_prediction_1h = round(pred, 2)
                self._pending_pred = (now + timedelta(minutes=60), pred)

    def dump(self) -> dict:
        return {
            "profile": self.profile,
            "enabled": self.enabled,
            "manual_shift": self.manual_shift,
            "bias_run": self.bias_run,
            "bias_idle": self.bias_idle,
            "n_run": self.n_run,
            "n_idle": self.n_idle,
            "learner": self.learner.state.to_dict(),
        }

    def load(self, d: dict) -> None:
        self.profile = d.get("profile", self.profile)
        self.enabled = d.get("enabled", True)
        self.manual_shift = d.get("manual_shift", 0.0)
        self.bias_run, self.bias_idle = d.get("bias_run", 0.0), d.get("bias_idle", 0.0)
        self.n_run, self.n_idle = d.get("n_run", 0), d.get("n_idle", 0)
        if isinstance(d.get("learner"), dict):
            self.learner.state = LearnerState.from_dict(d["learner"])
