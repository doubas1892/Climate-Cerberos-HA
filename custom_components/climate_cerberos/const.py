"""Constants for Climate Cerberos."""
from __future__ import annotations

from enum import IntEnum

DOMAIN = "climate_cerberos"

# --- core ---------------------------------------------------------------
CONF_GATEWAY_ENTITY = "gateway_entity"          # sensor.*_gateway_ratelimit_remaining_day
CONF_WEATHER_ENTITY = "weather_entity"          # must support hourly forecasts
CONF_OUTDOOR_TEMP_ENTITY = "outdoor_temp_entity"
CONF_CLOUDINESS_ENTITY = "cloudiness_entity"    # sensor 0-100% cloud cover
CONF_PRESENCE_ENTITY = "presence_entity"        # on = someone home
CONF_TARIFF_ENTITY = "tariff_entity"            # on = cheap tariff
CONF_TARIFF_INVERT = "tariff_invert"
CONF_ROOMS = "rooms"

# --- profiles / base temperatures ---------------------------------------
PROFILES = ("comfort", "eco", "boost")


def base_key(mode: str, profile: str) -> str:
    """Option key of the base temperature, e.g. base_cool_comfort."""
    return f"base_{mode}_{profile}"


# --- season ---------------------------------------------------------------
SEASON_AUTO, SEASON_CALENDAR = "auto", "calendar"
SEASON_COOL, SEASON_HEAT, SEASON_OFF = "cool", "heat", "off"
CONF_SEASON_MODE = "season_mode"
CONF_COOL_MONTHS = "cool_months"
CONF_HEAT_MONTHS = "heat_months"
CONF_AUTO_HEAT_BELOW = "auto_heat_below_avg24"
CONF_AUTO_COOL_ABOVE = "auto_cool_above_avg12"
CONF_AUTO_COOL_MAX = "auto_cool_above_max12"
CONF_AUTO_MARGIN = "auto_margin"
CONF_AUTO_INDOOR_HEAT_BELOW = "auto_indoor_heat_below"
CONF_AUTO_INDOOR_COOL_ABOVE = "auto_indoor_cool_above"
CONF_MODE_DWELL_H = "mode_dwell_hours"

# --- adjustments (all in °C, always positive numbers; sign is by mode) ---
CONF_TARIFF_CHEAP_SHIFT = "tariff_cheap_shift"
CONF_TARIFF_EXP_SHIFT = "tariff_expensive_shift"
CONF_FORECAST_HOT_ABOVE = "forecast_hot_above"
CONF_PRECOOL_SHIFT = "forecast_precool_shift"
CONF_RELAX_ABOVE = "forecast_relax_above"
CONF_RELAX_SHIFT = "forecast_relax_shift"
CONF_CLOUDINESS_THRESHOLD = "cloudiness_threshold"
CONF_SOLAR_SHIFT = "solar_heat_shift"
CONF_SUN_MIN_ELEVATION = "sun_min_elevation"
CONF_ABSENT_SHIFT = "absent_shift"

# --- boiler on the same heat pump ----------------------------------------
CONF_BOILER_ENABLED = "boiler_enabled"
CONF_BOILER_START = "boiler_start"
CONF_BOILER_END = "boiler_end"
CONF_BOILER_TRIGGER = "boiler_trigger_entity"   # on = boiler needs the heat pump now
CONF_BOILER_ACTION = "boiler_action"            # off | fan_only

# --- night mode ------------------------------------------------------------
CONF_NIGHT_ENABLED = "night_enabled"
CONF_NIGHT_SCHEDULE = "night_schedule_entity"      # schedule helper / binary_sensor: on = night (replaces the window)
CONF_NIGHT_START = "night_start"
CONF_NIGHT_END = "night_end"
CONF_NIGHT_OFFSET_HEAT = "night_offset_heat"          # heating: target lowered by this at night
CONF_NIGHT_OFFSET_COOL = "night_offset_cool"          # cooling: target raised by this at night
CONF_NIGHT_IGNORE_TARIFF = "night_ignore_tariff"
CONF_NIGHT_OFF_ENABLED = "night_off_enabled"          # switch the unit off instead of just lowering the target
CONF_NIGHT_FALLBACK_HEAT = "night_fallback_heat"      # heating: unit comes back on when room falls to this
CONF_NIGHT_FALLBACK_COOL = "night_fallback_cool"      # cooling: unit comes back on when room rises to this
CONF_NIGHT_OFF_MARGIN = "night_off_margin"            # off when this far on the comfortable side of the fallback

# every night setting that a room can override in "custom" night mode
NIGHT_KEYS = (CONF_NIGHT_SCHEDULE, CONF_NIGHT_START, CONF_NIGHT_END, CONF_NIGHT_OFFSET_HEAT,
              CONF_NIGHT_OFFSET_COOL, CONF_NIGHT_IGNORE_TARIFF, CONF_NIGHT_OFF_ENABLED,
              CONF_NIGHT_FALLBACK_HEAT, CONF_NIGHT_FALLBACK_COOL, CONF_NIGHT_OFF_MARGIN)
NIGHT_GLOBAL, NIGHT_CUSTOM, NIGHT_NONE = "global", "custom", "none"

# --- API budget ------------------------------------------------------------
CONF_DAILY_LIMIT = "daily_limit"
CONF_RESERVE_PCT = "reserve_pct"
CONF_WRITE_COST = "write_cost"
CONF_ECO_BELOW = "eco_below_writes_per_hour"
CONF_MINIMAL_BELOW = "minimal_below_writes_per_hour"
CONF_MIN_INTERVAL = "min_interval_min"
CONF_WRITE_GAP = "write_gap_s"

# --- behaviour -------------------------------------------------------------
CONF_WINDOW_OPEN_DELAY = "window_open_delay_min"
CONF_WINDOW_CLOSE_DELAY = "window_close_delay_min"
CONF_WINDOW_ACTION = "window_action"            # off | fan_only
CONF_WRITE_HYST = "write_hysteresis"
CONF_HOLD_MIN = "manual_hold_min"
CONF_SETTLE_MIN = "settle_min"
CONF_DRY_RUN = "dry_run"                        # initial value only; runtime state = switch "Observe only"

# --- pump / compressor guard (anti short-cycling of the shared outdoor unit) --
CONF_MIN_PUMP_ON_MINUTES = "min_pump_on_minutes"                    # minimum run once the pump started (0 = off)
CONF_PUMP_IDLE_BEFORE_RUN_MINUTES = "pump_idle_before_run_minutes"  # idle time that arms the minimum-run lock
CONF_MIN_PUMP_OFF_MINUTES = "min_pump_off_minutes"                  # restart lock after the last unit went off (0 = off)
CONF_PUMP_SAFE_OFF_BAND_C = "pump_safe_off_band_c"                  # safety band around the restart threshold (°C)
CONF_PUMP_FALLBACK_STEP_C = "pump_fallback_step_c"                  # aggressive fallback setpoint shift (°C)

DEFAULTS: dict = {
    CONF_TARIFF_INVERT: False,
    "base_cool_comfort": 24.0, "base_cool_eco": 26.0, "base_cool_boost": 22.0,
    "base_heat_comfort": 22.0, "base_heat_eco": 19.0, "base_heat_boost": 24.0,
    CONF_SEASON_MODE: SEASON_AUTO,
    CONF_COOL_MONTHS: ["6", "7", "8"],
    CONF_HEAT_MONTHS: ["11", "12", "1", "2", "3"],
    CONF_AUTO_HEAT_BELOW: 12.0, CONF_AUTO_COOL_ABOVE: 22.0, CONF_AUTO_COOL_MAX: 27.0,
    CONF_AUTO_MARGIN: 1.0, CONF_AUTO_INDOOR_HEAT_BELOW: 19.5,
    CONF_AUTO_INDOOR_COOL_ABOVE: 25.5, CONF_MODE_DWELL_H: 6.0,
    CONF_TARIFF_CHEAP_SHIFT: 0.5, CONF_TARIFF_EXP_SHIFT: 0.5,
    CONF_FORECAST_HOT_ABOVE: 30.0, CONF_PRECOOL_SHIFT: 1.0,
    CONF_RELAX_ABOVE: 18.0, CONF_RELAX_SHIFT: 1.0,
    CONF_CLOUDINESS_THRESHOLD: 40.0, CONF_SOLAR_SHIFT: 1.0, CONF_SUN_MIN_ELEVATION: 10.0, CONF_ABSENT_SHIFT: 2.0,
    CONF_BOILER_ENABLED: False, CONF_BOILER_START: "11:00:00",
    CONF_BOILER_END: "13:00:00", CONF_BOILER_ACTION: "off",
    CONF_DAILY_LIMIT: 200, CONF_RESERVE_PCT: 15.0, CONF_WRITE_COST: 1.0,
    CONF_ECO_BELOW: 4.0, CONF_MINIMAL_BELOW: 1.5, CONF_MIN_INTERVAL: 10.0,
    CONF_WRITE_GAP: 3.0,
    CONF_WINDOW_OPEN_DELAY: 2.0, CONF_WINDOW_CLOSE_DELAY: 2.0,
    CONF_WINDOW_ACTION: "off", CONF_WRITE_HYST: 0.5, CONF_HOLD_MIN: 60.0,
    CONF_SETTLE_MIN: 10.0, CONF_DRY_RUN: True,
    CONF_MIN_PUMP_ON_MINUTES: 60.0, CONF_PUMP_IDLE_BEFORE_RUN_MINUTES: 30.0,
    CONF_MIN_PUMP_OFF_MINUTES: 60.0, CONF_PUMP_SAFE_OFF_BAND_C: 0.5, CONF_PUMP_FALLBACK_STEP_C: 1.5,
    CONF_NIGHT_ENABLED: False, CONF_NIGHT_START: "22:00:00", CONF_NIGHT_END: "06:00:00",
    CONF_NIGHT_OFFSET_HEAT: 1.0, CONF_NIGHT_OFFSET_COOL: 1.0, CONF_NIGHT_IGNORE_TARIFF: True,
    CONF_NIGHT_OFF_ENABLED: False, CONF_NIGHT_FALLBACK_HEAT: 19.0, CONF_NIGHT_FALLBACK_COOL: 26.0,
    CONF_NIGHT_OFF_MARGIN: 1.0,
}

# --- room options ----------------------------------------------------------
CONF_NAME = "name"
CONF_CLIMATE_ENTITY = "climate_entity"
CONF_SCHEDULE_ENTITY = "schedule_entity"
CONF_TEMP_ENTITY = "temp_entity"
CONF_WINDOW_ENTITIES = "window_entities"
CONF_ROOM_PRESENCE = "room_presence_entities"   # list, at least one on = present (legacy: room_presence_entity)
CONF_OFFSET_COOL = "offset_cool"
CONF_OFFSET_HEAT = "offset_heat"
CONF_MIN_TEMP = "min_temp"
CONF_MAX_TEMP = "max_temp"
CONF_TOO_COLD_OFF = "too_cold_off_below"        # cooling: switch off below this room temp
CONF_TOO_HOT_OFF = "too_hot_off_above"          # heating: switch off above this room temp
CONF_MODIFIER_ENTITY = "modifier_entities"      # list, at least one on = active (legacy: modifier_entity)
CONF_MODIFIER_ACTION = "modifier_action"        # offset | off
MOD_OFFSET, MOD_OFF = "offset", "off"
CONF_MODIFIER_COOL = "modifier_offset_cool"
CONF_MODIFIER_HEAT = "modifier_offset_heat"
CONF_BOILER_SHARED = "boiler_shared"
CONF_NORMAL_SCHEDULE = "normal_schedule"
CONF_FALLBACK_HEAT = "fallback_schedule_heat"   # schedule option when API budget is exhausted (heating season)
CONF_FALLBACK_COOL = "fallback_schedule_cool"   # ... (cooling season); legacy single key: fallback_schedule
CONF_NIGHT_MODE = "night_mode"                  # global | custom | none
CONF_DEFAULT_BIAS = "default_bias"              # default sensor bias (°C) before enough samples
# --- mode priority in room -----------------------------------------------
CONF_MODE_PRIORITY = "mode_priority"
MODE_PRIO_EXTRA_NIGHT_PRESENCE = "extra_night_presence"
MODE_PRIO_NIGHT_EXTRA_PRESENCE = "night_extra_presence"
MODE_PRIO_PRESENCE_NIGHT_EXTRA = "presence_night_extra"
MODE_PRIO_EXTRA_PRESENCE_NIGHT = "extra_presence_night"
MODE_PRIOS = (
    MODE_PRIO_EXTRA_NIGHT_PRESENCE,
    MODE_PRIO_NIGHT_EXTRA_PRESENCE,
    MODE_PRIO_PRESENCE_NIGHT_EXTRA,
    MODE_PRIO_EXTRA_PRESENCE_NIGHT,
)


ROOM_DEFAULTS: dict = {
    CONF_OFFSET_COOL: 0.0, CONF_OFFSET_HEAT: 0.0, CONF_DEFAULT_BIAS: 0.5, CONF_MIN_TEMP: 16.0,
    CONF_MAX_TEMP: 30.0, CONF_MODIFIER_COOL: 0.0, CONF_MODIFIER_HEAT: 0.0,
    CONF_BOILER_SHARED: True, CONF_NIGHT_MODE: NIGHT_GLOBAL, CONF_MODE_PRIORITY: MODE_PRIO_EXTRA_NIGHT_PRESENCE, CONF_NORMAL_SCHEDULE: "off",
    CONF_WINDOW_ENTITIES: [], CONF_ROOM_PRESENCE: [], CONF_MODIFIER_ENTITY: [], CONF_MODIFIER_ACTION: MOD_OFFSET,
}


def migrate_room(conf: dict) -> dict:
    """Bring a room stored by an older version to the current keys (never loses a value)."""
    c = dict(conf)
    for new, old in ((CONF_ROOM_PRESENCE, "room_presence_entity"), (CONF_MODIFIER_ENTITY, "modifier_entity")):
        legacy = c.pop(old, None)
        if legacy and not c.get(new):
            c[new] = [legacy] if isinstance(legacy, str) else list(legacy)
    legacy_fb = c.pop("fallback_schedule", None)
    if legacy_fb:
        c.setdefault(CONF_FALLBACK_HEAT, legacy_fb)
        c.setdefault(CONF_FALLBACK_COOL, legacy_fb)
    nm = c.get(CONF_NIGHT_MODE)
    if nm is True:
        c[CONF_NIGHT_MODE] = NIGHT_GLOBAL
    elif nm is False:
        c[CONF_NIGHT_MODE] = NIGHT_NONE
    return c


def rget(conf: dict, key: str):
    """Room option with default."""
    return conf.get(key, ROOM_DEFAULTS.get(key))


class Priority(IntEnum):
    """Lower number = more important. Gates what the budget lets through."""

    SAFETY = 0     # open window, boiler conflict
    USER = 1       # user action, HVAC mode change
    COMFORT = 2    # setpoint tracking
    OPTIMIZE = 3   # tariff / forecast / solar fine tuning
