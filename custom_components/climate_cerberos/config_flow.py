"""Config flow + options flow (menu: core, temperatures, adjustments, season, boiler, budget, behaviour, rooms)."""
from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector as sel
from homeassistant.util import slugify

from . import const as K


# -- selector helpers -------------------------------------------------------------
def _num(lo: float, hi: float, step: float = 0.5, unit: str | None = None) -> sel.NumberSelector:
    cfg: dict[str, Any] = {"min": lo, "max": hi, "step": step, "mode": sel.NumberSelectorMode.BOX}
    if unit:  # None is rejected by the selector schema
        cfg["unit_of_measurement"] = unit
    return sel.NumberSelector(sel.NumberSelectorConfig(**cfg))


def _ent(domain: str | list[str], multiple: bool = False) -> sel.EntitySelector:
    return sel.EntitySelector(sel.EntitySelectorConfig(domain=domain, multiple=multiple))


def _choice(options: list[str], multiple: bool = False, key: str | None = None) -> sel.SelectSelector:
    cfg: dict[str, Any] = {"options": options, "multiple": multiple, "mode": sel.SelectSelectorMode.DROPDOWN}
    if key:  # None is rejected by the selector schema
        cfg["translation_key"] = key
    return sel.SelectSelector(sel.SelectSelectorConfig(**cfg))


_C = "°C"
_NIGHT_SRC = ["schedule", "binary_sensor", "input_boolean"]
_MONTHS = [
    {"value": str(i), "label": n}
    for i, n in enumerate(
        [
            "January",
            "February",
            "March",
            "April",
            "May",
            "June",
            "July",
            "August",
            "September",
            "October",
            "November",
            "December",
        ],
        1,
    )
]


def _o(key, selector, required=False):
    return (vol.Required if required else vol.Optional)(key), selector


def _schema(*fields) -> vol.Schema:
    return vol.Schema({k: v for k, v in fields})


SECTIONS: dict[str, vol.Schema] = {
    "core": _schema(
        _o(K.CONF_GATEWAY_ENTITY, _ent("sensor"), True),
        _o(K.CONF_WEATHER_ENTITY, _ent("weather")),
        _o(K.CONF_OUTDOOR_TEMP_ENTITY, _ent("sensor")),
        _o(K.CONF_CLOUDINESS_ENTITY, _ent("sensor")),
        _o(K.CONF_PRESENCE_ENTITY, _ent(["binary_sensor", "person", "group", "input_boolean", "device_tracker"])),
        _o(K.CONF_TARIFF_ENTITY, _ent(["schedule", "binary_sensor", "input_boolean", "switch"])),
        _o(K.CONF_TARIFF_INVERT, sel.BooleanSelector()),
    ),
    "temperatures": _schema(
        *[_o(K.base_key(m, p), _num(10, 35, 0.5, _C)) for m in ("cool", "heat") for p in K.PROFILES]
    ),
    "adjustments": _schema(
        _o(K.CONF_TARIFF_CHEAP_SHIFT, _num(0, 5, 0.5, _C)),
        _o(K.CONF_TARIFF_EXP_SHIFT, _num(0, 5, 0.5, _C)),
        _o(K.CONF_FORECAST_HOT_ABOVE, _num(20, 45, 0.5, _C)),
        _o(K.CONF_PRECOOL_SHIFT, _num(0, 5, 0.5, _C)),
        _o(K.CONF_RELAX_ABOVE, _num(0, 35, 0.5, _C)),
        _o(K.CONF_RELAX_SHIFT, _num(0, 5, 0.5, _C)),
        _o(K.CONF_CLOUDINESS_THRESHOLD, _num(0, 100, 5, "%")),
        _o(K.CONF_SOLAR_SHIFT, _num(0, 5, 0.5, _C)),
        _o(K.CONF_SUN_MIN_ELEVATION, _num(0, 60, 1, "°")),
        _o(K.CONF_ABSENT_SHIFT, _num(0, 6, 0.5, _C)),
    ),
    "season": _schema(
        _o(K.CONF_SEASON_MODE, _choice([K.SEASON_AUTO, K.SEASON_CALENDAR, K.SEASON_COOL, K.SEASON_HEAT, K.SEASON_OFF], key="season_mode"), True),
        _o(K.CONF_COOL_MONTHS, sel.SelectSelector(sel.SelectSelectorConfig(options=_MONTHS, multiple=True))),
        _o(K.CONF_HEAT_MONTHS, sel.SelectSelector(sel.SelectSelectorConfig(options=_MONTHS, multiple=True))),
        _o(K.CONF_AUTO_HEAT_BELOW, _num(-10, 25, 0.5, _C)),
        _o(K.CONF_AUTO_COOL_ABOVE, _num(10, 35, 0.5, _C)),
        _o(K.CONF_AUTO_COOL_MAX, _num(15, 45, 0.5, _C)),
        _o(K.CONF_AUTO_MARGIN, _num(0, 5, 0.5, _C)),
        _o(K.CONF_AUTO_INDOOR_HEAT_BELOW, _num(10, 25, 0.5, _C)),
        _o(K.CONF_AUTO_INDOOR_COOL_ABOVE, _num(20, 35, 0.5, _C)),
        _o(K.CONF_MODE_DWELL_H, _num(0, 72, 1, "h")),
    ),
    "night": _schema(
        _o(K.CONF_NIGHT_ENABLED, sel.BooleanSelector()),
        _o(K.CONF_NIGHT_SCHEDULE, _ent(_NIGHT_SRC)),
        _o(K.CONF_NIGHT_START, sel.TimeSelector()),
        _o(K.CONF_NIGHT_END, sel.TimeSelector()),
        _o(K.CONF_NIGHT_OFFSET_HEAT, _num(0, 6, 0.5, _C)),
        _o(K.CONF_NIGHT_OFFSET_COOL, _num(0, 6, 0.5, _C)),
        _o(K.CONF_NIGHT_IGNORE_TARIFF, sel.BooleanSelector()),
        _o(K.CONF_NIGHT_OFF_ENABLED, sel.BooleanSelector()),
        _o(K.CONF_NIGHT_FALLBACK_HEAT, _num(10, 25, 0.5, _C)),
        _o(K.CONF_NIGHT_FALLBACK_COOL, _num(20, 35, 0.5, _C)),
        _o(K.CONF_NIGHT_OFF_MARGIN, _num(0, 5, 0.5, _C)),
    ),
    "boiler": _schema(
        _o(K.CONF_BOILER_ENABLED, sel.BooleanSelector()),
        _o(K.CONF_BOILER_START, sel.TimeSelector()),
        _o(K.CONF_BOILER_END, sel.TimeSelector()),
        _o(K.CONF_BOILER_TRIGGER, _ent(["binary_sensor", "switch", "input_boolean"])),
        _o(K.CONF_BOILER_ACTION, _choice(["off", "fan_only"], key="unit_action")),
    ),
    "budget": _schema(
        _o(K.CONF_DAILY_LIMIT, _num(50, 2000, 10), True),
        _o(K.CONF_RESERVE_PCT, _num(0, 50, 1, "%")),
        _o(K.CONF_WRITE_COST, _num(1, 5, 0.5)),
        _o(K.CONF_ECO_BELOW, _num(0.5, 20, 0.5, "/h")),
        _o(K.CONF_MINIMAL_BELOW, _num(0.1, 10, 0.1, "/h")),
        _o(K.CONF_MIN_INTERVAL, _num(1, 120, 1, "min")),
        _o(K.CONF_WRITE_GAP, _num(1, 30, 1, "s")),
    ),
    "behavior": _schema(
        _o(K.CONF_WINDOW_OPEN_DELAY, _num(0, 60, 1, "min")),
        _o(K.CONF_WINDOW_CLOSE_DELAY, _num(0, 60, 1, "min")),
        _o(K.CONF_WINDOW_ACTION, _choice(["off", "fan_only"], key="unit_action")),
        _o(K.CONF_WRITE_HYST, _num(0, 3, 0.5, _C)),
        _o(K.CONF_HOLD_MIN, _num(0, 720, 5, "min")),
        _o(K.CONF_SETTLE_MIN, _num(1, 60, 1, "min")),
        _o(K.CONF_MIN_PUMP_ON_MINUTES, _num(0, 240, 5, "min")),
        _o(K.CONF_PUMP_IDLE_BEFORE_RUN_MINUTES, _num(0, 240, 5, "min")),
        _o(K.CONF_MIN_PUMP_OFF_MINUTES, _num(0, 240, 5, "min")),
        _o(K.CONF_PUMP_SAFE_OFF_BAND_C, _num(0, 3, 0.1, _C)),
        _o(K.CONF_PUMP_FALLBACK_STEP_C, _num(0, 5, 0.5, _C)),
    ),
}

ROOM_NIGHT_SCHEMA = vol.Schema(
    {
        k: v
        for k, v in (
            _o(K.CONF_NIGHT_SCHEDULE, _ent(_NIGHT_SRC)),
            _o(K.CONF_NIGHT_START, sel.TimeSelector()),
            _o(K.CONF_NIGHT_END, sel.TimeSelector()),
            _o(K.CONF_NIGHT_OFFSET_HEAT, _num(0, 6, 0.5, _C)),
            _o(K.CONF_NIGHT_OFFSET_COOL, _num(0, 6, 0.5, _C)),
            _o(K.CONF_NIGHT_IGNORE_TARIFF, sel.BooleanSelector()),
            _o(K.CONF_NIGHT_OFF_ENABLED, sel.BooleanSelector()),
            _o(K.CONF_NIGHT_FALLBACK_HEAT, _num(10, 25, 0.5, _C)),
            _o(K.CONF_NIGHT_FALLBACK_COOL, _num(20, 35, 0.5, _C)),
            _o(K.CONF_NIGHT_OFF_MARGIN, _num(0, 5, 0.5, _C)),
        )
    }
)


def _room_schema(new: bool) -> vol.Schema:
    f = []
    if new:
        f.append(_o(K.CONF_NAME, sel.TextSelector(), True))
    f += [
        _o(K.CONF_CLIMATE_ENTITY, _ent("climate"), True),
        _o(K.CONF_TEMP_ENTITY, _ent("sensor"), True),
        _o(K.CONF_SCHEDULE_ENTITY, _ent("select")),
        _o(K.CONF_WINDOW_ENTITIES, _ent("binary_sensor", multiple=True)),
        _o(K.CONF_ROOM_PRESENCE, _ent(["binary_sensor", "input_boolean"], multiple=True)),
        _o(K.CONF_OFFSET_COOL, _num(-5, 5, 0.5, _C)),
        _o(K.CONF_OFFSET_HEAT, _num(-5, 5, 0.5, _C)),
        _o(K.CONF_DEFAULT_BIAS, _num(-2, 4, 0.5, _C)),
        _o(K.CONF_MIN_TEMP, _num(10, 25, 0.5, _C)),
        _o(K.CONF_MAX_TEMP, _num(20, 35, 0.5, _C)),
        _o(K.CONF_TOO_COLD_OFF, _num(10, 30, 0.5, _C)),
        _o(K.CONF_TOO_HOT_OFF, _num(15, 35, 0.5, _C)),
        _o(K.CONF_MODIFIER_ENTITY, _ent(["binary_sensor", "input_boolean", "switch"], multiple=True)),
        _o(K.CONF_MODIFIER_ACTION, _choice([K.MOD_OFFSET, K.MOD_OFF], key="modifier_action")),
        _o(K.CONF_MODIFIER_COOL, _num(-5, 5, 0.5, _C)),
        _o(K.CONF_MODIFIER_HEAT, _num(-5, 5, 0.5, _C)),
        _o(K.CONF_BOILER_SHARED, sel.BooleanSelector()),
        _o(K.CONF_MODE_PRIORITY, _choice(list(K.MODE_PRIOS), key="mode_priority")),
        _o(K.CONF_NIGHT_MODE, _choice([K.NIGHT_GLOBAL, K.NIGHT_CUSTOM, K.NIGHT_NONE], key="night_mode")),
        _o(K.CONF_NORMAL_SCHEDULE, sel.TextSelector()),
        _o(K.CONF_FALLBACK_HEAT, sel.TextSelector()),
        _o(K.CONF_FALLBACK_COOL, sel.TextSelector()),
    ]
    return _schema(*f)


class DaikinSmartConfigFlow(ConfigFlow, domain=K.DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        if user_input is not None:
            return self.async_create_entry(
                title="Climate Cerberos", data={}, options={**K.DEFAULTS, **user_input, K.CONF_ROOMS: {}}
            )
        return self.async_show_form(step_id="user", data_schema=SECTIONS["core"])

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return DaikinSmartOptionsFlow()


class DaikinSmartOptionsFlow(OptionsFlow):
    """Every section saves immediately (and reloads the entry)."""

    def __init__(self) -> None:
        self._rid: str | None = None
        self._pending: dict | None = None  # room being added/edited, waiting for its night step

    @property
    def _opts(self) -> dict:
        return {**K.DEFAULTS, **self.config_entry.options}

    def _save(self, keys: list[str], user_input: dict, extra: dict | None = None):
        new = dict(self.config_entry.options)
        for k in keys:  # cleared optional fields must disappear
            new.pop(k, None)
        new.update(user_input)
        new.update(extra or {})
        return self.async_create_entry(data=new)

    async def async_step_init(self, user_input=None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "core",
                "temperatures",
                "adjustments",
                "season",
                "night",
                "boiler",
                "budget",
                "behavior",
                "room_add",
                "room_edit",
                "room_remove",
            ],
        )

    async def _section(self, name: str, user_input) -> ConfigFlowResult:
        schema = SECTIONS[name]
        if user_input is not None:
            return self._save([str(k) for k in schema.schema], user_input)
        return self.async_show_form(
            step_id=name, data_schema=self.add_suggested_values_to_schema(schema, self._opts)
        )

    async def async_step_core(self, user_input=None):
        return await self._section("core", user_input)

    async def async_step_temperatures(self, user_input=None):
        return await self._section("temperatures", user_input)

    async def async_step_adjustments(self, user_input=None):
        return await self._section("adjustments", user_input)

    async def async_step_season(self, user_input=None):
        return await self._section("season", user_input)

    async def async_step_night(self, user_input=None):
        return await self._section("night", user_input)

    async def async_step_boiler(self, user_input=None):
        return await self._section("boiler", user_input)

    async def async_step_budget(self, user_input=None):
        return await self._section("budget", user_input)

    async def async_step_behavior(self, user_input=None):
        return await self._section("behavior", user_input)

    # -- rooms ----------------------------------------------------------------
    def _finish_room(self, rid: str, conf: dict) -> ConfigFlowResult:
        """Custom night mode needs one more step; everything else is saved right away."""
        if conf.get(K.CONF_NIGHT_MODE) == K.NIGHT_CUSTOM:
            self._rid, self._pending = rid, conf
            return self.async_show_form(
                step_id="room_night",
                data_schema=self._night_form(conf),
                description_placeholders={"room": conf[K.CONF_NAME]},
            )
        rooms = dict(self._opts.get(K.CONF_ROOMS, {}))
        rooms[rid] = conf
        return self._save([], {}, {K.CONF_ROOMS: rooms})

    def _night_form(self, conf: dict) -> vol.Schema:
        globals_ = {k: self._opts.get(k) for k in K.NIGHT_KEYS if k != K.CONF_NIGHT_SCHEDULE}
        return self.add_suggested_values_to_schema(
            ROOM_NIGHT_SCHEMA, {**globals_, **{k: conf[k] for k in K.NIGHT_KEYS if conf.get(k) is not None}}
        )

    async def async_step_room_night(self, user_input=None) -> ConfigFlowResult:
        if self._pending is None or self._rid is None:
            return self.async_abort(reason="no_rooms")
        if user_input is not None:
            conf = {k: v for k, v in self._pending.items() if k not in {str(x) for x in ROOM_NIGHT_SCHEMA.schema}}
            conf.update(user_input)
            rooms = dict(self._opts.get(K.CONF_ROOMS, {}))
            rooms[self._rid] = conf
            self._pending = None
            return self._save([], {}, {K.CONF_ROOMS: rooms})
        return self.async_show_form(
            step_id="room_night",
            data_schema=self._night_form(self._pending),
            description_placeholders={"room": self._pending[K.CONF_NAME]},
        )

    async def async_step_room_add(self, user_input=None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        schema = _room_schema(new=True)
        if user_input is not None:
            rid = slugify(user_input[K.CONF_NAME])
            rooms = self._opts.get(K.CONF_ROOMS, {})
            if rid in rooms:
                errors["base"] = "room_exists"
            elif self.hass.states.get(user_input[K.CONF_CLIMATE_ENTITY]) is None:
                errors[K.CONF_CLIMATE_ENTITY] = "entity_not_found"
            else:
                return self._finish_room(rid, dict(user_input))
        return self.async_show_form(
            step_id="room_add",
            errors=errors,
            data_schema=self.add_suggested_values_to_schema(schema, user_input or K.ROOM_DEFAULTS),
        )

    async def async_step_room_edit(self, user_input=None) -> ConfigFlowResult:
        rooms = self._opts.get(K.CONF_ROOMS, {})
        if not rooms:
            return self.async_abort(reason="no_rooms")
        if user_input is not None:
            self._rid = user_input["room"]
            return await self.async_step_room_form()
        options = [
            sel.SelectOptionDict(value=rid, label=conf.get(K.CONF_NAME, rid))
            for rid, conf in rooms.items()
        ]
        return self.async_show_form(
            step_id="room_edit",
            data_schema=vol.Schema(
                {
                    vol.Required("room"): sel.SelectSelector(
                        sel.SelectSelectorConfig(options=options, mode=sel.SelectSelectorMode.DROPDOWN)
                    )
                }
            ),
        )

    async def async_step_room_form(self, user_input=None) -> ConfigFlowResult:
        rooms = dict(self._opts.get(K.CONF_ROOMS, {}))
        old = K.migrate_room(rooms[self._rid])  # rooms saved by older versions open with the new fields schema
        schema = _room_schema(new=False)
        if user_input is not None:
            conf = {K.CONF_NAME: old[K.CONF_NAME], **user_input}
            for k in K.NIGHT_KEYS:  # custom night values are edited in their own step
                if k in old:
                    conf[k] = old[k]
            return self._finish_room(self._rid, conf)
        return self.async_show_form(
            step_id="room_form",
            data_schema=self.add_suggested_values_to_schema(schema, {**K.ROOM_DEFAULTS, **old}),
            description_placeholders={"room": old[K.CONF_NAME]},
        )

    async def async_step_room_remove(self, user_input=None) -> ConfigFlowResult:
        rooms = dict(self._opts.get(K.CONF_ROOMS, {}))
        if not rooms:
            return self.async_abort(reason="no_rooms")
        if user_input is not None:
            rooms.pop(user_input["room"], None)
            return self._save([], {}, {K.CONF_ROOMS: rooms})
        options = [
            sel.SelectOptionDict(value=rid, label=conf.get(K.CONF_NAME, rid))
            for rid, conf in rooms.items()
        ]
        return self.async_show_form(
            step_id="room_remove",
            data_schema=vol.Schema(
                {
                    vol.Required("room"): sel.SelectSelector(
                        sel.SelectSelectorConfig(options=options, mode=sel.SelectSelectorMode.DROPDOWN)
                    )
                }
            ),
        )
