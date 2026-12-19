"""Decision logic: season, target temperature, cut-offs, boiler (pure python)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from . import const as K
from .weather import Outlook


@dataclass
class Decision:
    hvac_mode: str                       # off | cool | heat | fan_only | hold
    unit_setpoint: float | None = None   # what we send to the Daikin (target + bias)
    effective_target: float | None = None  # what the user sees (external sensor scale)
    core_unit_setpoint: float | None = None
    priority: int = K.Priority.COMFORT
    reasons: list[str] = field(default_factory=list)


@dataclass
class TargetResult:
    setpoint: float
    core: float
    reasons: list[str]


# -- season ------------------------------------------------------------------
def resolve_season(cfg: dict, outlook: Outlook, now: datetime, current: str,
                   since: datetime | None, indoor_min: float | None = None,
                   indoor_max: float | None = None) -> str:
    """Return cool | heat | off. One mode for the whole system (units can't mix)."""
    mode = cfg[K.CONF_SEASON_MODE]
    if mode in (K.SEASON_COOL, K.SEASON_HEAT, K.SEASON_OFF):
        return mode
    if mode == K.SEASON_CALENDAR:
        m = str(now.month)
        if m in cfg[K.CONF_COOL_MONTHS]:
            return K.SEASON_COOL
        if m in cfg[K.CONF_HEAT_MONTHS]:
            return K.SEASON_HEAT
        return K.SEASON_OFF
    if not outlook.valid:
        return current

    margin = cfg[K.CONF_AUTO_MARGIN]
    heat_below = cfg[K.CONF_AUTO_HEAT_BELOW] + (margin if current == K.SEASON_HEAT else 0)
    stay_cool = margin if current == K.SEASON_COOL else 0
    cool_above = cfg[K.CONF_AUTO_COOL_ABOVE] - stay_cool
    cool_max = cfg[K.CONF_AUTO_COOL_MAX] - stay_cool

    if outlook.avg_24h <= heat_below:
        want = K.SEASON_HEAT
    elif outlook.avg_12h >= cool_above or outlook.max_12h >= cool_max:
        want = K.SEASON_COOL
    else:
        want = K.SEASON_OFF
        # transitional period: let the indoor temperature decide.
        # Hysteresis: the running season releases only when the room is clearly past the threshold,
        # otherwise heating itself warms the room above it and the season flaps heat <-> off.
        ind_margin = min(float(margin), 1.0)
        ind_heat = cfg[K.CONF_AUTO_INDOOR_HEAT_BELOW] + (ind_margin if current == K.SEASON_HEAT else 0)
        ind_cool = cfg[K.CONF_AUTO_INDOOR_COOL_ABOVE] - (ind_margin if current == K.SEASON_COOL else 0)
        if indoor_min is not None and indoor_min <= ind_heat and outlook.avg_12h < cool_above:
            want = K.SEASON_HEAT
        elif indoor_max is not None and indoor_max >= ind_cool:
            want = K.SEASON_COOL

    if want != current and since is not None \
            and now - since < timedelta(hours=cfg[K.CONF_MODE_DWELL_H]):
        return current
    return want


# -- target ---------------------------------------------------------------------
def is_solar_gain_active(cfg: dict, cloudiness: float | None, sun_elevation: float | None) -> bool:
    """True when cloudiness (0-100%) is at or below threshold AND sun elevation is above minimum (default 10°)."""
    if cloudiness is None or sun_elevation is None:
        return False
    min_elev = float(cfg.get(K.CONF_SUN_MIN_ELEVATION, 10.0))
    if sun_elevation <= min_elev:
        return False
    max_clouds = float(cfg.get(K.CONF_CLOUDINESS_THRESHOLD, 40.0))
    return cloudiness <= max_clouds


def compute_target(cfg: dict, room: dict, mode: str, profile: str, *, outlook: Outlook,
                   cheap: bool | None, cloudiness: float | None = None,
                   sun_elevation: float | None = None, present: bool | None = None,
                   modifier_on: bool = False, manual_shift: float = 0.0, night: bool = False,
                   night_cfg: dict | None = None) -> TargetResult:
    """base(profile) + room offset + modifiers (+ soft shifts: tariff/forecast/solar/presence)."""
    cool = mode == K.SEASON_COOL
    sign = -1.0 if cool else 1.0          # "more comfort/energy" direction
    base = cfg[K.base_key(mode, profile)]
    reasons = [f"base {profile} {base:g}"]

    core = base + K.rget(room, K.CONF_OFFSET_COOL if cool else K.CONF_OFFSET_HEAT)
    if core != base:
        reasons.append(f"room offset {core - base:+g}")
    if manual_shift:
        core += manual_shift
        reasons.append(f"manual {manual_shift:+g}")
    if modifier_on:
        mod = K.rget(room, K.CONF_MODIFIER_COOL if cool else K.CONF_MODIFIER_HEAT)
        core += mod
        reasons.append(f"modifier {mod:+g}")

    if night:
        nc = night_cfg or cfg                 # room-specific night settings, else the global ones
        off = nc[K.CONF_NIGHT_OFFSET_COOL] if cool else -nc[K.CONF_NIGHT_OFFSET_HEAT]
        if off:
            core += off
            reasons.append(f"night offset {off:+g}")
        if nc[K.CONF_NIGHT_IGNORE_TARIFF] and cheap is not None:
            cheap = None
            reasons.append("night: tariff ignored")

    soft = 0.0
    if cheap is True and cfg[K.CONF_TARIFF_CHEAP_SHIFT]:
        soft += sign * cfg[K.CONF_TARIFF_CHEAP_SHIFT]
        reasons.append("cheap tariff")
    elif cheap is False and cfg[K.CONF_TARIFF_EXP_SHIFT]:
        soft -= sign * cfg[K.CONF_TARIFF_EXP_SHIFT]
        reasons.append("expensive tariff")
    if outlook.valid:
        if cool and outlook.max_12h >= cfg[K.CONF_FORECAST_HOT_ABOVE]:
            soft += sign * cfg[K.CONF_PRECOOL_SHIFT]
            reasons.append("heat expected (pre-cool)")
        if not cool and outlook.max_12h >= cfg[K.CONF_RELAX_ABOVE]:
            soft -= cfg[K.CONF_RELAX_SHIFT]
            reasons.append("warm spell expected")
    if not cool and is_solar_gain_active(cfg, cloudiness, sun_elevation):
        soft -= cfg[K.CONF_SOLAR_SHIFT]
        reasons.append(f"sunny (clouds {cloudiness:.0f}%, elev {sun_elevation:.0f}°)")
    if present is False:
        soft -= sign * cfg[K.CONF_ABSENT_SHIFT]
        reasons.append("nobody home")

    lo, hi = K.rget(room, K.CONF_MIN_TEMP), K.rget(room, K.CONF_MAX_TEMP)
    clamp = lambda x: max(lo, min(hi, x))  # noqa: E731
    return TargetResult(clamp(core + soft), clamp(core), reasons)


def compute_throttle_adjustment(mode: str, temp: float | None, room: dict) -> float:
    """Gradually shift target temperature before reaching hard cut-off to prevent compressor cycling."""
    if temp is None:
        return 0.0
    if mode == K.SEASON_HEAT:
        lim = room.get(K.CONF_TOO_HOT_OFF)
        if lim is not None:
            diff = lim - temp
            if 0 < diff < 1.0:
                return -round((1.0 - diff) * 1.0 * 2) / 2
            if diff <= 0:
                return -1.5
    elif mode == K.SEASON_COOL:
        lim = room.get(K.CONF_TOO_COLD_OFF)
        if lim is not None:
            diff = temp - lim
            if 0 < diff < 1.0:
                return round((1.0 - diff) * 1.0 * 2) / 2
            if diff <= 0:
                return 1.5
    return 0.0


def cutoff_active(mode: str, temp: float | None, room: dict, prev: bool, hyst: float = 0.5) -> bool:
    """Too cold to cool / too hot to heat (with hysteresis)."""
    if temp is None:
        return False
    if mode == K.SEASON_COOL:
        lim = room.get(K.CONF_TOO_COLD_OFF)
        return lim is not None and temp < lim + (hyst if prev else 0)
    if mode == K.SEASON_HEAT:
        lim = room.get(K.CONF_TOO_HOT_OFF)
        return lim is not None and temp > lim - (hyst if prev else 0)
    return False


def time_in_window(start: str, end: str, t: time) -> bool:
    """start <= t < end, the window may span midnight (e.g. 22:00 -> 06:00)."""
    a, b = time.fromisoformat(start), time.fromisoformat(end)
    if a == b:
        return False
    if a < b:
        return a <= t < b
    return t >= a or t < b


def night_settings(cfg: dict, room: dict) -> dict | None:
    """Effective night settings of one room, or None when it takes no part in night mode.

    global -> the global settings (only while the global switch is on)
    custom -> the room's own settings (missing values fall back to the global ones,
              but never the global schedule entity: a custom room has its own time source)
    none   -> never
    """
    mode = K.rget(room, K.CONF_NIGHT_MODE)
    mode = K.NIGHT_GLOBAL if mode is True else K.NIGHT_NONE if mode is False else mode
    if mode == K.NIGHT_NONE:
        return None
    eff = {k: cfg.get(k) for k in K.NIGHT_KEYS}
    if mode == K.NIGHT_CUSTOM:
        eff[K.CONF_NIGHT_SCHEDULE] = None
        eff.update({k: room[k] for k in K.NIGHT_KEYS if room.get(k) is not None})
        return eff
    return eff if cfg[K.CONF_NIGHT_ENABLED] else None


def night_active(night: dict, local_time: time, schedule_state: str | None = None) -> bool:
    """Night right now. A configured schedule entity wins over the time window (on = night)."""
    if night.get(K.CONF_NIGHT_SCHEDULE):
        return schedule_state == "on"
    return time_in_window(night[K.CONF_NIGHT_START], night[K.CONF_NIGHT_END], local_time)


def night_off_active(mode: str, temp: float | None, cfg: dict, prev: bool) -> bool:
    """Unit stays OFF at night while the room holds its temperature on its own.

    heat: off once temp >= fallback + margin, back on when temp <= fallback
    cool: off once temp <= fallback - margin, back on when temp >= fallback
    The gap between the two thresholds is the hysteresis (no flapping, few API writes).
    """
    if temp is None or not cfg[K.CONF_NIGHT_OFF_ENABLED]:
        return False
    margin = cfg[K.CONF_NIGHT_OFF_MARGIN]
    if mode == K.SEASON_HEAT:
        fb = cfg[K.CONF_NIGHT_FALLBACK_HEAT]
        return temp > fb if prev else temp >= fb + margin
    if mode == K.SEASON_COOL:
        fb = cfg[K.CONF_NIGHT_FALLBACK_COOL]
        return temp < fb if prev else temp <= fb - margin
    return False


def boiler_blocks(cfg: dict, room: dict, local_time: time, trigger_on: bool) -> bool:
    """Cooling must yield to the boiler when it shares the heat pump."""
    if not cfg[K.CONF_BOILER_ENABLED] or not K.rget(room, K.CONF_BOILER_SHARED):
        return False
    if trigger_on:
        return True
    return time_in_window(cfg[K.CONF_BOILER_START], cfg[K.CONF_BOILER_END], local_time)
