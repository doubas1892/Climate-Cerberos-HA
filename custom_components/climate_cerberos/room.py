"""One controller per Daikin unit: evaluates policy, writes only when needed."""
from __future__ import annotations

import logging
import math
from collections import deque
from datetime import datetime, timedelta, timezone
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
# -- anti-churn tuning (the unit follows every setpoint step with a compressor start/stop) ------------
_ABSENT_AFTER_MIN = 15    # presence must be "off" this long before the room counts as empty
_PRESENT_AFTER_S = 60     # ... and "on" this long before it counts as occupied again
_SOFT_RAMP_C_PER_H = 1.5  # max speed at which tariff / presence / solar / forecast shifts move the target
_TRIM_KI = 0.6            # integral gain of the heating bias trim, degC of bias per hour per degC of room error
_TRIM_MIN, _TRIM_MAX = -1.0, 1.5              # heating trim range
_TRIM_COOL_MIN, _TRIM_COOL_MAX = -1.5, 1.0    # cooling trim range (mirror image)
_TRIM_DEADBAND = 0.1      # room error below this is ignored
_TRIM_MAX_ERR = 1.0       # larger errors are a transient (cold start, target jump): the proportional part handles it
_TRIM_SOLAR_FREEZE_MIN = 30  # ... and while the sun heats the room (the solar offset is on/off, the real gain is not) + this long after
_TRIM_FREEZE_MIN = 20     # no integration while the target is moving (ramps) and for this long after
_DYN_TAU_MIN = 20.0       # time constant of the low-pass on the room-error part of the heating bias
_MIN_WRITE_DELTA = 0.5    # never rewrite the unit setpoint for less than this (except safety writes)
_MIN_SETPOINT_INTERVAL_MIN = 15  # setpoint-only rewrites are spaced at least this far apart
# Estimated compressor demand (no power sensor, no hvac_action): heat = setpoint above the unit's own sensor
_DEMAND_ON_GAP = 0.5      # demand starts when (setpoint - ROOM temperature) >= this ...
_COMP_MIN_ON_MIN = 20     # ... once started we do not take it away for this long (unless the room overshoots)
_COMP_MIN_OFF_MIN = 15    # ... and once stopped we do not start it again for this long (unless the room is cold)
_TREND_WINDOW_MIN = 20    # room-temperature trend (least squares) is fitted over this window ...
_TREND_MIN_SPAN_MIN = 12  # ... and needs at least this much history
_TREND_MIN_SAMPLES = 6
_TURN_STEP = 0.1          # turning point: the (de-spiked) room temperature reverses by this much = new direction
_DIR_STALE_MIN = 15       # a direction that has not moved any further for this long counts as "flat"
_BAND_HYST = 0.5          # hysteresis band around the room target: heating below target-band .. until target+band
_HIST_KEEP_MIN = 30       # persisted temperature history is reused after a restart if younger than this
_TREND_SAMPLE_S = 30      # min spacing of trend samples (the tick is also fired by state events)
_TREND_ON = 0.3           # degC/h beyond the passive drift = the room is really being heated / cooled
_LIFT_ON = 1.0            # unit sensor this far above its idle offset to the room sensor = compressor blowing
_LIFT_DEFAULT = {"heat": 1.5, "cool": 0.0}  # idle offset (unit sensor - room sensor) until learned
_STALE_GRACE_MIN = 45     # Onecta refreshes ~every 30 min: older values may re-appear this long after a write
_CONFIRM_S = 45  # a suspected external change must persist this long before a manual hold starts
_CUT_HYST = 0.5  # same hysteresis as policy.cutoff_active(): the cut-off releases this far inside the limit


def _float(state: State | None) -> float | None:
    if state is None or state.state in _BAD:
        return None
    try:
        return float(state.state)
    except ValueError:
        return None


def _num(value) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class RoomController:
    def __init__(self, rid: str, conf: dict) -> None:
        self.id, self.conf, self.name = rid, K.migrate_room(conf), conf[K.CONF_NAME]
        self.profile, self.enabled, self.manual_shift = "comfort", True, 0.0
        self.bias_run = self.bias_idle = 0.0
        self.n_run = self.n_idle = 0
        self.last_write: datetime | None = None
        self.last_context_id: str | None = None
        self.expected: dict | None = None
        self.settle_until: datetime | None = None  # until then the unit's reported state is not trusted (cloud lag)
        self.prev_state: dict | None = None  # unit state right before our last write
        self._recent: list[tuple[datetime, dict]] = []  # (time, unit state before each recent write): stale cloud echoes
        self.demand: bool | None = None  # estimated compressor demand of this unit
        self.demand_since: datetime | None = None
        self.demand_events: deque[tuple[datetime, bool]] = deque(maxlen=200)
        self.comp_hold: str | None = None  # why a setpoint change was held back by the compressor guard
        self._room_hist: deque[tuple[datetime, float]] = deque(maxlen=120)  # (time, room temperature)
        self.trend: float | None = None  # room temperature slope, degC/h
        self.trend_dir: int = 0  # +1 room is moving up, -1 down, 0 flat/unknown (turning-point detector)
        self.trend_dir_since: datetime | None = None
        self._med: deque[float] = deque(maxlen=3)  # median-of-3 filter against one-sample spikes
        self._zz_dir = 0
        self._zz_ext: float | None = None
        self._zz_since: datetime | None = None
        self._zz_moved: datetime | None = None
        self._zz_from: float | None = None  # the extreme (low when it turned up) right before the last turning point
        self.trend_excess: float | None = None  # slope beyond passive drift, signed so that + = heating / cooling
        self.unit_lift: float | None = None  # unit sensor above its idle offset to the room sensor (+ = compressor blowing)
        self.demand_evidence: str | None = None
        self._lift_base: dict[str, float] = {}  # learned idle offset (unit sensor - room sensor) per mode
        self._suspect: datetime | None = None  # a suspected external change waiting for confirmation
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
        self._pres_stable: bool | None = None  # debounced presence
        self._pres_cand: bool | None = None
        self._pres_cand_since: datetime | None = None
        self._soft_applied: float | None = None  # soft (tariff/presence/solar/forecast) shift currently applied
        self._soft_ts: datetime | None = None
        self._dyn: dict[str, tuple[float, datetime]] = {}  # low-passed room-error bias, per target kind
        self.trim = 0.0  # slow integral of the room error: removes the steady-state offset of the proportional bias
        self.trim_cool = 0.0  # the same for cooling (kept separately: summer and winter need different corrections)
        self._trim_ts: datetime | None = None
        self._trim_tgt: tuple[float, datetime] | None = None  # (target, when it last moved)
        self._trim_sun: datetime | None = None  # last time solar gain was active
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
        key: str = "sp",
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
            raw_adj = min(1.0, (room_error - 0.3) * 0.6)
        else:
            raw_adj = max(-1.5, (room_error - 0.3) * 0.8)
        dynamic_adj = self._smooth_dyn(key, raw_adj)

        cold_adj = 0.0
        if outdoor_temp is not None and outdoor_temp < 10.0:
            cold_adj = min(0.5, (10.0 - outdoor_temp) / 30.0)

        solar_adj = 0.0
        if is_solar_gain_active(self.conf, cloudiness, sun_elevation):
            solar_adj = -0.5

        effective_bias = max(-3.5, min(1.5, base_offset + dynamic_adj + cold_adj + solar_adj + self.trim))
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

    def _present_debounced(self, hass: HomeAssistant, c: SmartCoordinator, now: datetime) -> bool | None:
        """Presence with hysteresis in time: leaving needs 15 min of 'off', coming back only 1 min of 'on'."""
        raw = self._present(hass, c)
        if raw is None:
            return self._pres_stable  # unusable sensors: keep the last stable value
        if self._pres_stable is None:
            self._pres_stable = self._pres_cand = raw
            self._pres_cand_since = now
            return raw
        if raw != self._pres_cand:
            self._pres_cand, self._pres_cand_since = raw, now
        if raw != self._pres_stable and self._pres_cand_since is not None:
            need = timedelta(seconds=_PRESENT_AFTER_S) if raw else timedelta(minutes=_ABSENT_AFTER_MIN)
            if now - self._pres_cand_since >= need:
                self._pres_stable = raw
        return self._pres_stable

    def update_trim(
        self, now_utc: datetime, target: float, room_temp: float | None, active: bool, solar: bool = False,
        cool: bool = False,
    ) -> None:
        """Integral part of the unit setpoint bias (heating: `trim`, cooling: `trim_cool`).

        Same formula for both: err = target - room. Heating: room too cold -> err > 0 -> setpoint goes up.
        Cooling: room too warm -> err < 0 -> setpoint goes down (more cooling). Each season keeps its own value.

        The proportional bias alone always leaves the room below the target (base offset - cold/solar parts
        are only partly compensated by the room error), e.g. 0.3-0.5 degC under comfort for hours. This slowly
        integrates the real room error so the unit setpoint settles where the room sits ON the target; the
        unit's 0.5 degC step then makes it dither around the target (about +-0.25) instead of staying below.
        """
        prev_ts, self._trim_ts = self._trim_ts, now_utc
        if solar:
            self._trim_sun = now_utc
        if self._trim_tgt is None or abs(target - self._trim_tgt[0]) >= 0.05:
            self._trim_tgt = (target, now_utc)
        if not active or room_temp is None or prev_ts is None:
            return
        dt_h = min((now_utc - prev_ts).total_seconds(), 300.0) / 3600.0
        err = target - room_temp
        if (
            now_utc - self._trim_tgt[1] < timedelta(minutes=_TRIM_FREEZE_MIN)
            or (self._trim_sun is not None and now_utc - self._trim_sun < timedelta(minutes=_TRIM_SOLAR_FREEZE_MIN))
            or abs(err) > _TRIM_MAX_ERR
            or abs(err) < _TRIM_DEADBAND
        ):
            return
        if cool:
            self.trim_cool = max(_TRIM_COOL_MIN, min(_TRIM_COOL_MAX, self.trim_cool + _TRIM_KI * err * dt_h))
        else:
            self.trim = max(_TRIM_MIN, min(_TRIM_MAX, self.trim + _TRIM_KI * err * dt_h))

    def _smooth_dyn(self, key: str, raw: float) -> float:
        """First-order low-pass of the room-error bias: room noise must not move the unit setpoint."""
        now = dt_util.utcnow()
        prev = self._dyn.get(key)
        if prev is None or now - prev[1] > timedelta(minutes=60):
            self._dyn[key] = (raw, now)
            return raw
        val, ts = prev
        dt_min = max(0.0, (now - ts).total_seconds() / 60.0)
        val += (1.0 - math.exp(-dt_min / _DYN_TAU_MIN)) * (raw - val)
        self._dyn[key] = (val, now)
        return val

    # -- estimated compressor state ----------------------------------------------------
    def _slope(self, now_utc: datetime, window_min: float, min_span_min: float, min_samples: int) -> float | None:
        """Least-squares slope of the room temperature in degC/h over the last `window_min` minutes."""
        cutoff = now_utc - timedelta(minutes=window_min)
        pts = [(t, v) for t, v in self._room_hist if t >= cutoff]
        if len(pts) < min_samples:
            return None
        t0 = pts[0][0]
        xs = [(t - t0).total_seconds() / 3600.0 for t, _ in pts]
        if xs[-1] * 60.0 < min_span_min:
            return None
        mx, my = sum(xs) / len(xs), sum(v for _, v in pts) / len(pts)
        den = sum((x - mx) ** 2 for x in xs)
        if den <= 0:
            return None
        return sum((x - mx) * (v - my) for x, (_, v) in zip(xs, pts)) / den

    def _zz_feed(self, value: float, ts: datetime) -> None:
        """Turning-point detector: median-of-3 filter, then the direction flips when the room reverses by a step."""
        self._med.append(value)
        v = sorted(self._med)[len(self._med) // 2] if len(self._med) == 3 else value
        if self._zz_ext is None:
            self._zz_ext, self._zz_moved = v, ts
            return
        d, ext = self._zz_dir, self._zz_ext
        if d >= 0 and v >= ext + _TURN_STEP - 1e-9 and (d == 0 or v > ext):
            if d == 0:
                self._zz_since, self._zz_from = ts, ext
            self._zz_dir, self._zz_ext, self._zz_moved = 1, v, ts
        elif d == 1 and v > ext:
            self._zz_ext, self._zz_moved = v, ts
        elif d == 1 and v <= ext - _TURN_STEP + 1e-9:
            self._zz_from = ext
            self._zz_dir, self._zz_ext, self._zz_since, self._zz_moved = -1, v, ts, ts
        elif d == -1 and v < ext:
            self._zz_ext, self._zz_moved = v, ts
        elif d == -1 and v >= ext + _TURN_STEP - 1e-9:
            self._zz_from = ext
            self._zz_dir, self._zz_ext, self._zz_since, self._zz_moved = 1, v, ts, ts
        elif d == 0 and v <= ext - _TURN_STEP + 1e-9:
            self._zz_from = ext
            self._zz_dir, self._zz_ext, self._zz_since, self._zz_moved = -1, v, ts, ts
        elif d == 0:
            self._zz_ext = min(ext, v) if v < ext else ext

    def _direction(self, now_utc: datetime) -> int:
        """+1 rising, -1 falling, 0 flat (the last move is older than _DIR_STALE_MIN)."""
        if self._zz_dir == 0 or self._zz_moved is None:
            return 0
        if now_utc - self._zz_moved > timedelta(minutes=_DIR_STALE_MIN):
            return 0
        return self._zz_dir

    def _sample_trend(self, hass: HomeAssistant, now_utc: datetime) -> tuple[float | None, int]:
        """Record the room temperature; returns (slope over ~20 min in degC/h, current direction)."""
        temp = self.room_temp(hass)
        if temp is not None and (
            not self._room_hist or (now_utc - self._room_hist[-1][0]).total_seconds() >= _TREND_SAMPLE_S
        ):
            self._room_hist.append((now_utc, temp))
            self._zz_feed(temp, now_utc)
        slow = self._slope(now_utc, _TREND_WINDOW_MIN, _TREND_MIN_SPAN_MIN, _TREND_MIN_SAMPLES)
        return slow, self._direction(now_utc)

    def update_demand(self, hass: HomeAssistant, now: datetime, c: SmartCoordinator | None = None) -> None:
        """Estimate whether the compressor is working (the Daikin reports no hvac_action).

        The unit's own sensor is NOT what its thermostat follows (it reads 2-5 degC above the room while
        the unit keeps heating) and its setpoint carries a bias, so the estimate follows the ROOM against
        the room target with a hysteresis band (heat; cooling is the mirror image):

        * below the lower band (target - band) and the room turns upwards   -> heating,
        * it stays heating while the room rises, until it reaches target + band or turns downwards,
        * inside the band an idle unit stays idle, above the upper band it is idle.

        "Turns upwards" is the room trend from the last minutes minus the passive drift (outdoor + sun,
        learned): the room rises although it is cold / cloudy outside = something heats it. The unit
        sensor jumping above its idle offset to the room sensor (unit lift) is a second, independent proof.
        Without a known target the unit setpoint vs. the room is used instead.
        """
        now_utc = _as_utc(now)
        slow, direction = self._sample_trend(hass, now_utc)
        st = hass.states.get(self.g(K.CONF_CLIMATE_ENTITY))
        if st is None or st.state in _BAD:
            return
        mode = st.state
        if mode not in (K.SEASON_HEAT, K.SEASON_COOL):
            self.trend, self.trend_excess, self.trend_dir = slow, None, direction
            self.trend_dir_since = self._zz_since
            self.unit_lift = None
            self.demand_evidence = f"unit mode {mode}"
            self._set_demand(False, now_utc)
            return
        s = 1.0 if mode == K.SEASON_HEAT else -1.0
        room = self.room_temp(hass)
        if room is None:
            return
        internal = _num(st.attributes.get("current_temperature"))
        sp = _num(st.attributes.get(ATTR_TEMPERATURE))
        target = self.decision.effective_target

        drift = 0.0
        if c is not None and not self.window_blocked:
            try:
                d = self.passive_drift_per_hour(hass, c)
            except Exception:  # noqa: BLE001 - learner not ready: no drift correction
                d = None
            drift = max(-1.5, min(1.5, d)) if d is not None else 0.0
        excess = s * (slow - drift) if slow is not None else None
        base = self._lift_base.get(mode, _LIFT_DEFAULT[mode])
        lift = s * ((internal - room) - base) if internal is not None else None
        sp_gap = s * (sp - room) if sp is not None else None
        deficit = s * (target - room) if target is not None else None  # > 0: room on the "needs more" side
        self.trend, self.trend_excess, self.trend_dir = slow, excess, direction
        self.trend_dir_since = self._zz_since
        self.unit_lift = lift

        on_lift = lift is not None and lift >= _LIFT_ON
        sd = s * direction  # +1: the room moves towards "more heat" (heat: up, cool: down)
        drift_explains = s * drift >= _TREND_ON  # sun / warm outdoors alone would make the room move this way
        rising = (sd > 0 and (not drift_explains or on_lift or (excess is not None and excess >= _TREND_ON))) or (
            excess is not None and excess >= _TREND_ON
        )
        falling = sd < 0 or (excess is not None and excess <= -_TREND_ON and sd == 0)
        prev = bool(self.demand)

        if rising and on_lift:
            new, why = True, "room rises despite passive drift + unit sensor lift"
        elif deficit is not None:
            if deficit >= _BAND_HYST:  # below the lower band
                if rising or on_lift:
                    new, why = True, "beyond the start band and room turns the right way" if rising else "beyond the start band, unit sensor lifted"
                elif falling:
                    new, why = False, "beyond the start band, room still moving the wrong way"
                elif sp_gap is not None and sp_gap >= _DEMAND_ON_GAP:
                    new, why = True, "beyond the start band, setpoint requests it"
                else:
                    new, why = prev, "beyond the start band, no clear trend: state kept"
            elif deficit <= -_BAND_HYST:  # above the upper band
                new, why = False, "beyond the stop band (enough)"
            elif sd > 0 and self._zz_from is not None and s * (target - self._zz_from) >= _BAND_HYST:
                new, why = True, "turned the right way beyond the start band, running until the stop band"
            elif prev:  # inside the band, was heating: until the upper band, unless the room turns down
                if falling and not on_lift:
                    new, why = False, "inside band, room turned the wrong way"
                else:
                    new, why = True, "inside band, running towards the stop band"
            else:
                new, why = False, "inside band, idle"
        elif sp_gap is None:
            new, why = prev, "no target and no setpoint known"
        elif sp_gap >= _DEMAND_ON_GAP:
            new, why = not (falling and not on_lift), "setpoint above room (no target known)"
        elif sp_gap <= 0:
            new, why = False, "setpoint reached (no target known)"
        else:
            new, why = prev, "inside hysteresis, state kept"

        def f(v, fmt="+.2f"):
            return "n/a" if v is None else format(v, fmt)

        self.demand_evidence = (
            f"{why} | deficit {f(deficit, '+.1f')} (band ±{_BAND_HYST:g}), room "
            f"{'rising' if direction > 0 else 'falling' if direction < 0 else 'flat'}, trend {f(excess)} degC/h "
            f"(net of drift), unit lift {f(lift, '+.1f')}"
        )

        # learn the idle offset of the unit sensor only while the compressor is surely idle and the room is calm
        if (
            not new
            and self.demand is False
            and self.demand_since is not None
            and (now_utc - self.demand_since) >= timedelta(minutes=10)
            and internal is not None
            and excess is not None
            and abs(excess) < 0.5
        ):
            raw = internal - room
            self._lift_base[mode] = max(-1.0, min(4.0, base + 0.05 * (raw - base)))
        self._set_demand(new, now_utc)

    def _set_demand(self, new: bool, now_utc: datetime) -> None:
        if new == self.demand:
            return
        if self.demand is not None:
            self.demand_events.append((now_utc, new))
        self.demand, self.demand_since = new, now_utc

    def starts_24h(self, now: datetime) -> int:
        cutoff = _as_utc(now) - timedelta(hours=24)
        return sum(1 for ts, started in self.demand_events if started and ts >= cutoff)

    def _compressor_guard(
        self, st: State | None, now_utc: datetime, season: str, room_temp: float, target: float,
        unit_sp: float, core_sp: float,
    ) -> tuple[float, float, str | None]:
        """Do not let a setpoint change start/stop the compressor right after it just stopped/started."""
        self.comp_hold = None
        if st is None or st.state != season or self.demand is None or self.demand_since is None:
            return unit_sp, core_sp, None
        cur_sp = _num(st.attributes.get(ATTR_TEMPERATURE))
        if cur_sp is None:
            return unit_sp, core_sp, None
        s = 1.0 if season == K.SEASON_HEAT else -1.0
        gap = s * (unit_sp - room_temp)  # same model as update_demand(): request = setpoint vs. the room
        new = True if gap >= _DEMAND_ON_GAP else False if gap <= 0 else self.demand
        if new == self.demand:
            return unit_sp, core_sp, None
        age = (now_utc - self.demand_since).total_seconds() / 60.0
        err = s * (target - room_temp)  # > 0: room is on the "needs more" side of its target
        if self.demand and age < _COMP_MIN_ON_MIN and err > -0.5:
            msg = f"compressor guard: running {age:.0f}/{_COMP_MIN_ON_MIN} min, setpoint kept at {cur_sp:g}°C"
        elif not self.demand and age < _COMP_MIN_OFF_MIN and err < 1.0:
            msg = f"compressor guard: idle {age:.0f}/{_COMP_MIN_OFF_MIN} min, setpoint kept at {cur_sp:g}°C"
        else:
            return unit_sp, core_sp, None
        self.comp_hold = msg
        return cur_sp, cur_sp, msg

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
        """Mark an "off" decision that the pump guard may postpone."""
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
        """Replace an "off" decision by an aggressive fallback: unit stays on, setpoint moved away."""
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

    def clear_suspect(self) -> None:
        self._suspect = None

    def _settle_td(self, cfg: dict) -> timedelta:
        return timedelta(minutes=float(cfg.get(K.CONF_SETTLE_MIN, 10)))

    def _mismatch(self, st: State, cfg: dict) -> bool:
        """Does the unit differ from what we last set (beyond tolerance and its own clamping)?"""
        exp = self.expected
        if not exp or st.state in _BAD:
            return False
        exp_mode, exp_t = exp.get("mode"), exp.get("temp")
        cur_t = _num(st.attributes.get(ATTR_TEMPERATURE))
        tol = max(float(cfg.get(K.CONF_WRITE_HYST, 0.5)), 0.5) + 0.01
        mode_mismatch = exp_mode is not None and st.state != exp_mode
        temp_mismatch = exp_t is not None and cur_t is not None and abs(cur_t - exp_t) > tol
        if temp_mismatch:
            # the unit clamped our setpoint to its own range (it differs per mode): not a user action
            lo, hi = _num(st.attributes.get("min_temp")), _num(st.attributes.get("max_temp"))
            if (lo is not None and exp_t < lo and cur_t <= lo + 0.01) or (
                hi is not None and exp_t > hi and cur_t >= hi - 0.01
            ):
                temp_mismatch = False
        return mode_mismatch or temp_mismatch

    def _is_stale_echo(self, st: State, now_utc: datetime, cfg: dict) -> bool:
        """The cloud reports a state from BEFORE one of our recent writes (slow Onecta refresh)."""
        grace = max(self._settle_td(cfg) * 3, timedelta(minutes=_STALE_GRACE_MIN))
        cur_t = _num(st.attributes.get(ATTR_TEMPERATURE))
        for ts, prev in self._recent:
            if now_utc - ts > grace:
                continue
            pt = prev.get("temp")
            same_temp = (pt is None and cur_t is None) or (
                pt is not None and cur_t is not None and abs(cur_t - pt) < 0.01
            )
            if st.state == prev.get("mode") and same_temp:
                return True
        return False

    def check_external(
        self,
        new: State,
        now: datetime,
        cfg: dict,
        old_state: State | None = None,
        context_id: str | None = None,
    ) -> None:
        """State differs from what we last wrote -> *suspect* an external change.

        Nothing is held yet: the suspicion is confirmed by confirm_external() on a later tick
        (the unit must still differ), which filters out transient cloud glitches.
        """
        if self.expected is None or self.last_write is None or self.in_fallback:
            return
        if new.state in _BAD:
            return

        # 1. Our own echoed service call (context is armed BEFORE the call, see async_apply)
        if context_id and self.last_context_id and context_id == self.last_context_id:
            return

        now_utc = _as_utc(now)
        settle = self._settle_td(cfg)

        # 2. Recovery from unavailable/unknown: full settle period for the cloud to sync attributes
        if old_state is not None and old_state.state in _BAD:
            base = _as_utc(self.settle_until) if self.settle_until else now_utc
            self.settle_until = max(base, now_utc + settle)
            self._suspect = None
            _LOGGER.debug("%s: recovery %s -> %s, trusting no state until %s", self.name,
                          old_state.state, new.state, dt_util.as_local(self.settle_until).isoformat())
            return

        # 3. Still inside the settle window after our write / recovery
        if self.settle_until and now_utc < _as_utc(self.settle_until):
            return

        # 4. Stale update older than our last write
        upd_utc = _as_utc(new.last_updated)
        if upd_utc is not None and upd_utc <= _as_utc(self.last_write):
            return

        if not self._mismatch(new, cfg):
            self._suspect = None  # back to what we expect
            return

        # 5. The state from before our write came back (late cloud refresh), not a user change
        if self._is_stale_echo(new, now_utc, cfg):
            _LOGGER.debug("%s: ignoring stale cloud state (equals pre-write state)", self.name)
            return

        if self._suspect is None:
            self._suspect = now_utc
            _LOGGER.debug("%s: suspected external change (mode=%s temp=%s, expected=%s), verifying",
                          self.name, new.state, new.attributes.get(ATTR_TEMPERATURE), self.expected)

    def confirm_external(self, hass: HomeAssistant, now: datetime, cfg: dict) -> None:
        """Called every tick: turn a suspicion into a manual hold only if it persists."""
        if self._suspect is None:
            return
        now_utc = _as_utc(now)
        if self.expected is None or self.in_fallback:
            self._suspect = None
            return
        age = now_utc - self._suspect
        st = hass.states.get(self.g(K.CONF_CLIMATE_ENTITY))
        if st is None or st.state in _BAD:
            if age > timedelta(minutes=5):
                self._suspect = None
            return
        if age < timedelta(seconds=_CONFIRM_S):
            return
        if self.settle_until and now_utc < _as_utc(self.settle_until):
            self._suspect = None
            return
        if self._mismatch(st, cfg):
            hold_min = float(cfg.get(K.CONF_HOLD_MIN, 60))
            self.hold_until = now_utc + timedelta(minutes=hold_min)
            _LOGGER.info(
                "%s: external change confirmed (mode %s, temp %s, expected %s), holding until %s",
                self.name, st.state, st.attributes.get(ATTR_TEMPERATURE), self.expected,
                dt_util.as_local(self.hold_until).isoformat(),
            )
            self.expected = None
        self._suspect = None

    # -- decision ---------------------------------------------------------------
    def evaluate(self, c: SmartCoordinator, now: datetime) -> Decision:
        cfg, hass = c.cfg, c.hass
        P = K.Priority
        self.stop_kind = None
        now_utc = _as_utc(now)
        local_t = dt_util.as_local(now_utc).time()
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
        if self._suspect is not None:
            return Decision("hold", reasons=["verifying a possible external change"])
        if self.hold_until and now_utc < _as_utc(self.hold_until):
            return Decision("hold", reasons=[f"manual hold until {dt_util.as_local(self.hold_until):%H:%M}"])

        self._update_windows(hass, now_utc, cfg)
        if self.window_blocked:
            return Decision(cfg[K.CONF_WINDOW_ACTION], priority=P.SAFETY, reasons=["window open"])

        season = c.season
        if season == K.SEASON_OFF:
            return self._stoppable("season", Decision("off", priority=P.COMFORT, reasons=["season: off"]))
        if season == K.SEASON_COOL and boiler_blocks(
            cfg, self.conf, local_t, c.boiler_trigger_on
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
                return self._stoppable("modifier", Decision("off", priority=P.COMFORT, reasons=["extra mode on: unit off"]))
            extra_offset = float(
                self.g(K.CONF_MODIFIER_COOL if season == K.SEASON_COOL else K.CONF_MODIFIER_HEAT) or 0.0
            )

        prio_mode = self.g(K.CONF_MODE_PRIORITY) or K.MODE_PRIO_EXTRA_NIGHT_PRESENCE
        present_val = self._present_debounced(hass, c, now_utc)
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

        # Soft shifts (tariff, presence, solar, forecast) move the target at a limited speed: a 2 degC
        # tariff step or a flapping presence sensor must not translate into compressor start/stop.
        soft = res.setpoint - res.core
        if (
            self._soft_applied is None
            or self._soft_ts is None
            or now_utc - self._soft_ts > timedelta(hours=1)
        ):
            self._soft_applied = soft
        else:
            max_step = _SOFT_RAMP_C_PER_H * (now_utc - self._soft_ts).total_seconds() / 3600.0
            self._soft_applied += max(-max_step, min(max_step, soft - self._soft_applied))
        self._soft_ts = now_utc
        if abs(self._soft_applied - soft) > 0.01:
            res.setpoint = max(
                float(self.g(K.CONF_MIN_TEMP)), min(float(self.g(K.CONF_MAX_TEMP)), res.core + self._soft_applied)
            )
            res.reasons.append(f"soft shifts ramping {self._soft_applied:+.1f} -> {soft:+.1f}")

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
            self.update_trim(
                now_utc, res.setpoint, temp, not self.window_blocked,
                is_solar_gain_active(self.conf, c.cloudiness, c.sun_elevation),
            )
            unit_sp, bias = self.compute_unit_setpoint_heat(
                res.setpoint, temp, outdoor_temp, c.cloudiness, c.sun_elevation, lo, hi, step
            )
            core_unit_sp, _ = self.compute_unit_setpoint_heat(
                res.core, temp, outdoor_temp, c.cloudiness, c.sun_elevation, lo, hi, step, "core"
            )
        else:
            self.update_trim(
                now_utc, res.setpoint, temp, not self.window_blocked,
                is_solar_gain_active(self.conf, c.cloudiness, c.sun_elevation), cool=True,
            )
            bias = max(-3.5, min(3.5, self.bias(hass, c, res.setpoint) + self.trim_cool))
            unit_sp = max(lo, min(hi, round((res.setpoint + bias) / step) * step))
            core_unit_sp = max(lo, min(hi, round((res.core + bias) / step) * step))

        trim = self.trim if season == K.SEASON_HEAT else self.trim_cool
        reasons = res.reasons + [f"bias {bias:+.1f}" + (f" (trim {trim:+.1f})" if abs(trim) >= 0.05 else "")]
        shift = self._pump_fallback_shift(c, now_utc, season, temp, res.setpoint)
        if shift:  # minimum pump run + target reached: move the unit setpoint away, keep the pump running
            unit_sp = self._clamp_sp(unit_sp + shift, lo, hi, step)
            core_unit_sp = self._clamp_sp(core_unit_sp + shift, lo, hi, step)
            reasons.append(f"pump guard: min run {c.pump_guard.minutes_left(now_utc):.0f} min left, fallback {shift:+g}°C")
        unit_sp, core_unit_sp, hold_msg = self._compressor_guard(
            st, now_utc, season, temp, res.setpoint, unit_sp, core_unit_sp
        )
        if hold_msg:
            reasons.append(hold_msg)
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
        if d.priority != P.SAFETY:
            hyst = max(hyst, _MIN_WRITE_DELTA)  # no setpoint churn: every step is a compressor start/stop
        try:
            cur_t = float(st.attributes.get(ATTR_TEMPERATURE))
        except (TypeError, ValueError):
            cur_t = None

        mode_diff = st.state != d.hvac_mode
        temp_diff = active and (cur_t is None or abs(cur_t - d.unit_setpoint) >= hyst)
        if not mode_diff and not temp_diff:
            self.would_do = None
            settling = self.settle_until is not None and _as_utc(now) < _as_utc(self.settle_until)
            if not c.dry_run and not settling:  # never adopt a possibly stale cloud value as "expected"
                self.expected = {"mode": d.hvac_mode, "temp": cur_t if active else None}
            return

        prio = P.USER if mode_diff and d.priority > P.USER else d.priority
        if not mode_diff and cur_t is not None and abs(cur_t - d.core_unit_setpoint) < hyst:
            prio = P.OPTIMIZE  # only soft shifts (tariff/forecast/lux) want the change

        min_gap = timedelta(minutes=c.cfg[K.CONF_MIN_INTERVAL]) * c.budget.interval_factor
        if not mode_diff:
            min_gap = max(min_gap, timedelta(minutes=_MIN_SETPOINT_INTERVAL_MIN))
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
        new_expected = {"mode": d.hvac_mode, "temp": d.unit_setpoint if active else None}
        prev_state = {"mode": st.state, "temp": cur_t}
        saved = (self.last_write, self.last_context_id, self.expected, self.settle_until, self.prev_state)
        saved_recent = list(self._recent)
        settle = self._settle_td(c.cfg)

        def _arm(ctx_id: str) -> None:
            # armed BEFORE the service call: the state-changed event fires while it is still awaited,
            # so own context / expected values / settle window have to be in place by then
            started = dt_util.utcnow()
            self.last_context_id = ctx_id
            self.last_write = started
            self.settle_until = started + settle
            self.prev_state = prev_state
            self._recent = [(ts, p) for ts, p in self._recent if started - ts < timedelta(hours=2)][-8:]
            self._recent.append((started, prev_state))
            self.expected = new_expected
            self._suspect = None

        try:
            if active:
                data = {ATTR_ENTITY_ID: ent, ATTR_TEMPERATURE: d.unit_setpoint}
                if mode_diff:
                    data["hvac_mode"] = d.hvac_mode
                await c.async_write("climate", "set_temperature", data, 2.0 if mode_diff else 1.0, before=_arm)
            else:
                await c.async_write(
                    "climate", "set_hvac_mode", {ATTR_ENTITY_ID: ent, "hvac_mode": d.hvac_mode}, 1.0, before=_arm
                )
        except HomeAssistantError as err:
            (self.last_write, self.last_context_id, self.expected, self.settle_until, self.prev_state) = saved
            self._recent = saved_recent
            self.last_error = str(err)
            _LOGGER.warning("%s: write failed: %s", self.name, err)
            return

        done = dt_util.utcnow()  # the call may have waited long (Onecta): settle counts from its completion
        self.last_write = _as_utc(done)
        self.settle_until = done + settle
        self.writes += 1
        self.last_error = None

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
            "hold_until": _as_utc(self.hold_until).isoformat() if self.hold_until else None,
            "last_write": _as_utc(self.last_write).isoformat() if self.last_write else None,
            "cut": self.cut,
            "night_off": self.night_off,
            "lift_base": dict(self._lift_base),
            "trim": round(self.trim, 3),
            "trim_cool": round(self.trim_cool, 3),
            "room_hist": [[_as_utc(t).isoformat(), v] for t, v in list(self._room_hist)[-60:]],
            "learner": self.learner.state.to_dict(),
        }

    def load(self, d: dict) -> None:
        self.profile = d.get("profile", self.profile)
        self.enabled = d.get("enabled", True)
        self.manual_shift = d.get("manual_shift", 0.0)
        self.bias_run, self.bias_idle = d.get("bias_run", 0.0), d.get("bias_idle", 0.0)
        self.n_run, self.n_idle = d.get("n_run", 0), d.get("n_idle", 0)
        if d.get("hold_until"):
            try:
                self.hold_until = _as_utc(datetime.fromisoformat(d["hold_until"]))
            except ValueError:
                self.hold_until = None
        self.cut = bool(d.get("cut", False))
        self.night_off = bool(d.get("night_off", False))
        if isinstance(d.get("room_hist"), list):  # a restart / reload must not blind the trend for 20 minutes
            keep_from = dt_util.utcnow() - timedelta(minutes=_HIST_KEEP_MIN)
            for item in d["room_hist"]:
                try:
                    ts, val = _as_utc(datetime.fromisoformat(item[0])), float(item[1])
                except (TypeError, ValueError, IndexError):
                    continue
                if ts >= keep_from:
                    self._room_hist.append((ts, val))
                    self._zz_feed(val, ts)
        if _num(d.get("trim")) is not None:
            self.trim = max(_TRIM_MIN, min(_TRIM_MAX, float(d["trim"])))
        if _num(d.get("trim_cool")) is not None:
            self.trim_cool = max(_TRIM_COOL_MIN, min(_TRIM_COOL_MAX, float(d["trim_cool"])))
        if isinstance(d.get("lift_base"), dict):
            self._lift_base = {k: float(v) for k, v in d["lift_base"].items() if k in _LIFT_DEFAULT and _num(v) is not None}
        if d.get("last_write"):
            try:
                self.last_write = _as_utc(datetime.fromisoformat(d["last_write"]))
            except ValueError:
                self.last_write = None
        if isinstance(d.get("learner"), dict):
            self.learner.state = LearnerState.from_dict(d["learner"])
