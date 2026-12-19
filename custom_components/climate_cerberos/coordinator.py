"""Central coordinator: no API polling, only reacts to states + 60 s evaluation tick."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import const as K
from .budget import BudgetManager, BudgetMode
from .policy import Decision, resolve_season
from .pump_guard import PumpGuard, PumpGuardConfig
from .room import RoomController
from .weather import Outlook, build_outlook

_LOGGER = logging.getLogger(__name__)
_BAD = (STATE_UNAVAILABLE, STATE_UNKNOWN, None)


def build_cfg(entry: ConfigEntry) -> dict:
    return {**K.DEFAULTS, **entry.data, **entry.options}


class SmartCoordinator(DataUpdateCoordinator[None]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, _LOGGER, name=K.DOMAIN, config_entry=entry, update_interval=timedelta(seconds=60)
        )
        self.entry = entry
        self.cfg = build_cfg(entry)
        self.budget = BudgetManager(self.cfg, dt_util.DEFAULT_TIME_ZONE)
        self.rooms = {rid: RoomController(rid, conf) for rid, conf in self.cfg.get(K.CONF_ROOMS, {}).items()}
        self.pump_guard = PumpGuard(PumpGuardConfig.from_cfg(self.cfg))  # shared outdoor unit: anti short-cycling
        self.outlook = Outlook()
        self.dry_run: bool = bool(self.cfg[K.CONF_DRY_RUN])  # runtime switch "observe only"
        self.season, self.season_since = K.SEASON_OFF, None
        self.cheap: bool | None = None
        self.present: bool | None = None
        self.cloudiness: float | None = None
        self.sun_elevation: float | None = None
        self.boiler_trigger_on = False
        self._write_lock = asyncio.Lock()
        self._last_write_mono = 0.0
        self._next_forecast: datetime | None = None
        self._store = Store(hass, 1, f"{K.DOMAIN}_{entry.entry_id}")
        self._unsub: list = []
        self._last_save = dt_util.utcnow()

    # -- lifecycle ------------------------------------------------------------
    async def async_setup(self) -> None:
        if (data := await self._store.async_load()):
            self.dry_run = bool(data.get("dry_run", self.dry_run))
            self.budget.load(data.get("budget", {}))
            self.budget.update_config(self.cfg)
            self.pump_guard.load(data.get("pump_guard"))
            for rid, rd in data.get("rooms", {}).items():
                if rid in self.rooms:
                    self.rooms[rid].load(rd)
        await self._learn_budget_history()
        ents = self._tracked_entities()
        if ents:
            self._unsub.append(async_track_state_change_event(self.hass, ents, self._state_changed))

    async def async_shutdown(self) -> None:
        """Idempotent: recent HA also calls this itself when the config entry unloads."""
        unsubs, self._unsub = self._unsub, []
        for unsub in unsubs:
            unsub()
        await self._store.async_save(self._dump())
        await super().async_shutdown()

    def _dump(self) -> dict:
        return {
            "dry_run": self.dry_run,
            "budget": self.budget.dump(),
            "pump_guard": self.pump_guard.dump(),
            "rooms": {r: c.dump() for r, c in self.rooms.items()},
        }

    async def async_set_base_comfort(self, key: str, value: float) -> None:
        """Update a base comfort temperature live and persist it in config entry options."""
        if key not in (K.base_key(K.SEASON_HEAT, "comfort"), K.base_key(K.SEASON_COOL, "comfort")):
            return
        self.cfg[key] = value
        new_opts = dict(self.entry.options)
        new_opts[key] = value
        self.hass.config_entries.async_update_entry(self.entry, options=new_opts)
        self.async_update_listeners()
        await self.async_request_refresh()

    async def async_reset_manual_shift(self, room_id: str) -> None:
        """Reset manual temperature offset for a room, save state, and recalculate."""
        room = self.rooms.get(room_id)
        if room is None:
            return
        room.manual_shift = 0.0
        room.hold_until = None
        room.expected = None
        room.clear_suspect()
        _LOGGER.info("%s: manual shift and hold reset by user", room.name)
        await self._store.async_save(self._dump())
        self.async_update_listeners()
        await self.async_request_refresh()

    async def async_set_dry_run(self, value: bool) -> None:
        """Toggle observe-only mode at runtime (no config-entry reload)."""
        if value == self.dry_run:
            return
        self.dry_run = value
        _LOGGER.info(
            "Observe-only (dry run) %s",
            "ON - nothing is sent to the units" if value else "OFF - writing to the units",
        )
        for r in self.rooms.values():
            r.would_do = None
            r.expected = None  # re-learn what the unit is set to, no false "external change"
        await self._store.async_save(self._dump())
        self.async_update_listeners()  # switch + climate attributes update immediately
        await self.async_request_refresh()

    def _tracked_entities(self) -> list[str]:
        c = self.cfg
        ents = [
            c.get(k)
            for k in (
                K.CONF_GATEWAY_ENTITY,
                K.CONF_WEATHER_ENTITY,
                K.CONF_TARIFF_ENTITY,
                K.CONF_PRESENCE_ENTITY,
                K.CONF_CLOUDINESS_ENTITY,
                K.CONF_BOILER_TRIGGER,
            )
        ] + ["sun.sun"]
        for r in self.rooms.values():
            ents += [
                r.g(K.CONF_CLIMATE_ENTITY),
                r.g(K.CONF_TEMP_ENTITY),
                *r.g(K.CONF_ROOM_PRESENCE),
                *r.g(K.CONF_MODIFIER_ENTITY),
                *r.g(K.CONF_WINDOW_ENTITIES),
                r.conf.get(K.CONF_NIGHT_SCHEDULE),
            ]
        ents.append(c.get(K.CONF_NIGHT_SCHEDULE))
        return sorted({e for e in ents if e})

    async def _learn_budget_history(self) -> None:
        """Seed budget from recorder history: last reset time + polling rate."""
        gw = self.cfg.get(K.CONF_GATEWAY_ENTITY)
        if not gw:
            return
        try:
            from homeassistant.components.recorder import get_instance, history

            start = dt_util.utcnow() - timedelta(days=3)
            res = await get_instance(self.hass).async_add_executor_job(
                partial(
                    history.state_changes_during_period,
                    self.hass,
                    start,
                    entity_id=gw,
                    no_attributes=True,
                )
            )
        except Exception as err:  # noqa: BLE001 - recorder optional
            _LOGGER.debug("No recorder history for budget: %s", err)
            return
        samples = []
        for s in res.get(gw, []):
            try:
                samples.append((dt_util.as_utc(s.last_changed), float(s.state)))
            except ValueError:
                continue
        self.budget.learn_from_states(samples)

    # -- events -----------------------------------------------------------------
    @callback
    def _state_changed(self, event) -> None:
        eid = event.data["entity_id"]
        old = event.data.get("old_state")
        new = event.data["new_state"]
        ctx_id = event.context.id if event.context else None
        now = dt_util.utcnow()
        if eid == self.cfg.get(K.CONF_GATEWAY_ENTITY) and new and new.state not in _BAD:
            try:
                self.budget.on_remaining(float(new.state), now)
            except ValueError:
                pass

        urgent_entities = {
            e
            for e in (
                self.cfg.get(K.CONF_GATEWAY_ENTITY),
                self.cfg.get(K.CONF_TARIFF_ENTITY),
                self.cfg.get(K.CONF_PRESENCE_ENTITY),
                self.cfg.get(K.CONF_BOILER_TRIGGER),
                self.cfg.get(K.CONF_NIGHT_SCHEDULE),
            )
            if e
        }
        triggered_urgent = eid in urgent_entities

        for room in self.rooms.values():
            if new and eid == room.g(K.CONF_CLIMATE_ENTITY):
                if not self.dry_run:
                    room.check_external(new, now, self.cfg, old_state=old, context_id=ctx_id)
                triggered_urgent = True
            elif eid in (
                *room.g(K.CONF_WINDOW_ENTITIES),
                *room.g(K.CONF_ROOM_PRESENCE),
                *room.g(K.CONF_MODIFIER_ENTITY),
                room.conf.get(K.CONF_NIGHT_SCHEDULE),
            ):
                triggered_urgent = True

        if triggered_urgent:
            self.hass.async_create_task(self.async_request_refresh())

    # -- main tick (no network I/O except forecast + budgeted writes) ---------------
    async def _async_update_data(self) -> None:
        started = time.monotonic()
        now = dt_util.utcnow()
        await self._refresh_forecast(now)
        self._read_inputs()
        self.budget.compute(now)
        self._update_season(now)
        await self._handle_fallback()
        self._observe_pump(now)
        for room in self.rooms.values():
            room.update_demand(self.hass, now, self)  # estimated compressor state (request + trend + unit lift)
            room.confirm_external(self.hass, now, self.cfg)  # debounce of suspected manual changes
            room.learn_bias(self.hass, now)
            room.record_telemetry(self.hass, self, now)
            room.decision = room.evaluate(self, now)
        self._arbitrate_pump(now)  # group level: needs every room's decision first
        for room in self.rooms.values():
            await room.async_apply(self, room.decision, now)
        if now - self._last_save > timedelta(minutes=10):
            self._last_save = now
            await self._store.async_save(self._dump())
        elapsed = time.monotonic() - started
        if elapsed > 10.0:
            _LOGGER.warning(
                "Slow coordinator update tick: %.3fs (season=%s, rooms=%d)",
                elapsed,
                self.season,
                len(self.rooms),
            )

    # -- pump guard (anti short-cycling of the shared outdoor unit) -------------------
    def _observe_pump(self, now: datetime) -> None:
        """Feed the real state of the units (not our decisions) into the guard."""
        states = [r.is_active(self.hass) for r in self.rooms.values()]
        if not states:
            return
        if any(s is True for s in states):
            active = True
        elif all(s is False for s in states):
            active = False
        else:
            return  # a unit is unavailable and none is seen running: unknown, do not guess
        event = self.pump_guard.observe(now, active)
        g = self.pump_guard
        if event == "started":
            _LOGGER.info(
                "Pump started%s",
                f", minimum run until {dt_util.as_local(g.state.run_lock_until):%H:%M}" if g.run_locked(now) else "",
            )
        elif event == "stopped":
            _LOGGER.info(
                "Pump stopped%s",
                f", restart blocked until {dt_util.as_local(g.state.off_cooldown_until):%H:%M}"
                if g.start_blocked(now)
                else "",
            )

    def _arbitrate_pump(self, now: datetime) -> None:
        """Rewrite decisions that would short-cycle the pump (never touches window/boiler/user decisions)."""
        rooms = list(self.rooms.values())
        kept: set[str] = set()
        if self.pump_guard.cfg.enabled and rooms:
            self._guard_restart(now, rooms)
            kept = self._guard_stop(now, rooms)
        for r in rooms:
            if r.id not in kept:
                r.pump_fb_sp = None  # fallback over: the normal setpoint takes over again

    def _guard_restart(self, now: datetime, rooms: list[RoomController]) -> None:
        """Restart lock: nothing runs and the last unit went off recently -> do not start yet."""
        g = self.pump_guard
        if not g.start_blocked(now) or any(r.is_active(self.hass) is True for r in rooms):
            return
        left = g.cooldown_left(now)
        for r in rooms:
            d = r.decision
            if r.in_fallback or d.hvac_mode not in (K.SEASON_HEAT, K.SEASON_COOL):
                continue
            if r.pump_start_critical(self.hass, d.hvac_mode):
                d.reasons.append("pump guard: restart lock overridden (room beyond its limit)")
                continue
            r.decision = Decision(
                "hold",
                effective_target=d.effective_target,
                reasons=[f"pump guard: restart blocked for {left:.0f} min", *d.reasons],
            )

    def _guard_stop(self, now: datetime, rooms: list[RoomController]) -> set[str]:
        """Minimum run + safe switch-off: keep the pump running instead of stopping it. Returns kept rooms."""
        g, hass = self.pump_guard, self.hass
        active = [r for r in rooms if r.is_active(hass) is True]
        if not active:
            return set()
        # any unit that goes on running (or is handled by the Daikin's own schedule) keeps the pump going
        if any(r.in_fallback or r.decision.hvac_mode not in ("off", "fan_only") for r in active):
            return set()
        stoppers = [r for r in active if r.stop_kind and r.decision.hvac_mode in ("off", "fan_only")]
        if not stoppers:
            return set()

        def mode_of(r: RoomController) -> str:
            return self.season if self.season in (K.SEASON_HEAT, K.SEASON_COOL) else (r.unit_mode(hass) or "")

        keep: list[tuple[RoomController, str]] = []
        if g.run_locked(now):  # one unit must keep running: the room with most headroom
            # sticky: a room that is already being kept running stays the one (no flip-flopping between rooms)
            sticky = [r for r in stoppers if r.pump_fb_sp is not None]
            best = sticky[0] if sticky else max(stoppers, key=lambda r: r.pump_headroom(hass, mode_of(r)))
            keep.append((best, f"minimum run, {g.minutes_left(now):.0f} min left"))
        else:
            labels = {
                "repeat_cycle": "room still close to the restart threshold, repeating the cycle",
                "defer_unsafe_off": "room would fall back to the restart threshold too soon",
            }
            for r in stoppers:
                mode = mode_of(r)
                ok, why = g.evaluate_stop(
                    now, mode, r.room_temp(hass), r.pump_restart_threshold(mode), r.passive_drift_per_hour(hass, self)
                )
                if not ok:
                    keep.append((r, labels.get(why, why)))

        if len(keep) > 1:
            # evaluate_stop() re-arms the lock as a side effect, so every room after the first "repeat"
            # would otherwise report "minimum run" and be kept too. One running unit is enough.
            pool = [k for k in keep if k[0].pump_fb_sp is not None] or keep
            keep = [max(pool, key=lambda k: k[0].pump_headroom(hass, mode_of(k[0])))]

        kept: set[str] = set()
        for r, why in keep:
            if (d := r.pump_keep_running(self, why)) is not None:
                r.decision = d  # goes through the normal write gating (hysteresis, interval, API budget)
                kept.add(r.id)
        return kept

    def _read_inputs(self) -> None:
        h, c = self.hass, self.cfg
        if (e := c.get(K.CONF_TARIFF_ENTITY)) and (s := h.states.get(e)) and s.state not in _BAD:
            self.cheap = (s.state == STATE_ON) != c[K.CONF_TARIFF_INVERT]
        else:
            self.cheap = None

        if (e := c.get(K.CONF_PRESENCE_ENTITY)) and (s := h.states.get(e)) and s.state not in _BAD:
            self.present = s.state in (STATE_ON, "home")
        else:
            self.present = None

        if (e := c.get(K.CONF_CLOUDINESS_ENTITY)) and (s := h.states.get(e)) and s.state not in _BAD:
            try:
                v = max(0.0, min(100.0, float(s.state)))
                self.cloudiness = v if self.cloudiness is None else self.cloudiness + 0.2 * (v - self.cloudiness)
            except ValueError:
                pass
        # When _BAD, retain previous self.cloudiness rather than wiping smoothed state

        if (sun_st := h.states.get("sun.sun")) and sun_st.state not in _BAD:
            try:
                self.sun_elevation = float(sun_st.attributes.get("elevation"))
            except (TypeError, ValueError):
                self.sun_elevation = None
        else:
            self.sun_elevation = None

        self.boiler_trigger_on = bool(
            (e := c.get(K.CONF_BOILER_TRIGGER)) and h.states.is_state(e, STATE_ON)
        )

    def _update_season(self, now: datetime) -> None:
        temps = [t for r in self.rooms.values() if (t := r.room_temp(self.hass)) is not None]
        new = resolve_season(
            self.cfg,
            self.outlook,
            dt_util.as_local(now),
            self.season,
            self.season_since,
            min(temps, default=None),
            max(temps, default=None),
        )
        if new != self.season:
            _LOGGER.info("Season: %s -> %s", self.season, new)
            self.season, self.season_since = new, now

    async def _refresh_forecast(self, now: datetime) -> None:
        ent = self.cfg.get(K.CONF_WEATHER_ENTITY)
        if not ent or (self._next_forecast and now < self._next_forecast):
            return
        self._next_forecast = now + timedelta(minutes=30)
        now_temp = None
        if (o := self.cfg.get(K.CONF_OUTDOOR_TEMP_ENTITY)) and (s := self.hass.states.get(o)):
            try:
                now_temp = float(s.state)
            except ValueError:
                pass
        try:
            resp = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": ent, "type": "hourly"},
                blocking=True,
                return_response=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Hourly forecast from %s unavailable: %s", ent, err)
            return
        self.outlook = build_outlook(resp.get(ent, {}).get("forecast", []), now, now_temp)

    async def _handle_fallback(self) -> None:
        """Out of budget -> one write per unit: hand control to the Daikin's own schedule."""
        if self.dry_run:
            return
        fb = self.budget.mode == BudgetMode.FALLBACK
        for r in self.rooms.values():
            sel = r.g(K.CONF_SCHEDULE_ENTITY)
            if not sel:
                continue
            opt = r.fallback_option(self.season)  # own plan for heating and for cooling
            if fb and opt and (not r.in_fallback or r.fallback_applied != opt):
                await self._select(sel, opt)
                r.in_fallback, r.fallback_applied, r.expected = True, opt, None
            elif not fb and r.in_fallback and self.budget.mode in (BudgetMode.NORMAL, BudgetMode.ECO):
                await self._select(sel, r.g(K.CONF_NORMAL_SCHEDULE))
                r.in_fallback, r.fallback_applied = False, None

    async def _select(self, entity: str, option: str) -> None:
        try:
            await self.async_write("select", "select_option", {"entity_id": entity, "option": option})
        except HomeAssistantError as err:
            _LOGGER.warning("Schedule change failed (%s): %s", entity, err)

    async def async_write(
        self,
        domain: str,
        service: str,
        data: dict,
        cost: float = 1.0,
        before: Callable[[str], None] | None = None,
    ) -> str:
        """The single shared write queue: serialised, spaced, counted. Returns Context.id.

        `before(context_id)` runs right before the service call, so the caller can arm its
        "expected state / own context" bookkeeping BEFORE the entity reports the new state.
        (The state-changed event fires while the call is still awaited.)
        """
        async with self._write_lock:
            wait = self.cfg[K.CONF_WRITE_GAP] - (time.monotonic() - self._last_write_mono)
            if wait > 0:
                await asyncio.sleep(wait)
            ctx = Context()
            if before is not None:
                before(ctx.id)
            await self.hass.services.async_call(domain, service, data, blocking=True, context=ctx)
            self._last_write_mono = time.monotonic()
            self.budget.note_write(cost, dt_util.utcnow())
            return ctx.id
