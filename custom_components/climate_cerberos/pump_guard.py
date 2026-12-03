"""Pump / compressor anti-short-cycling guard shared by all rooms (pure python, no HA dependency).

All indoor units share one outdoor unit, so the guard watches the *group*:

* minimum run     - once the pump starts after a quiet period it must keep running for
                    ``min_pump_on_minutes``; inside that window the rooms never switch it off
                    but fall back to an aggressive setpoint shift instead.
* safe switch-off - after the minimum run the pump is only allowed to stop when the room is
                    safely away from the temperature at which it would be started again.
                    Otherwise the heating / cooling cycle is repeated.
* restart lock    - once the last unit has switched off, a new start is blocked for
                    ``min_pump_off_minutes`` (except for critical room temperatures).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from . import const as K

# Unit states in which the outdoor unit may be running (compressor demand possible).
ACTIVE_MODES = ("heat", "cool", "heat_cool", "auto", "dry")

# Results of PumpGuard.evaluate_stop()
STOP_ALLOW = "allow_off"
STOP_HOLD_MIN_RUN = "hold_min_run"
STOP_REPEAT_CYCLE = "repeat_cycle"
STOP_DEFER = "defer_unsafe_off"

# After this gap between two observations (HA was down) the stored run/idle state is not trusted.
_STALE_AFTER = timedelta(minutes=10)


def _num(value: Any, default: float, lo: float = 0.0) -> float:
    try:
        return max(lo, float(value))
    except (TypeError, ValueError):
        return default


@dataclass
class PumpGuardConfig:
    min_on_minutes: float = 60.0
    idle_before_run_minutes: float = 30.0
    min_off_minutes: float = 60.0
    safe_off_band_c: float = 0.5
    fallback_step_c: float = 1.5

    @classmethod
    def from_cfg(cls, cfg: dict) -> PumpGuardConfig:
        return cls(
            min_on_minutes=_num(cfg.get(K.CONF_MIN_PUMP_ON_MINUTES), 60.0),
            idle_before_run_minutes=_num(cfg.get(K.CONF_PUMP_IDLE_BEFORE_RUN_MINUTES), 30.0),
            min_off_minutes=_num(cfg.get(K.CONF_MIN_PUMP_OFF_MINUTES), 60.0),
            safe_off_band_c=_num(cfg.get(K.CONF_PUMP_SAFE_OFF_BAND_C), 0.5),
            fallback_step_c=_num(cfg.get(K.CONF_PUMP_FALLBACK_STEP_C), 1.5),
        )

    @property
    def enabled(self) -> bool:
        """Both times at 0 switches the whole guard off."""
        return self.min_on_minutes > 0 or self.min_off_minutes > 0


def _dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


@dataclass
class PumpGuardState:
    running: bool | None = None            # None = not observed yet
    idle_since: datetime | None = None     # None while unknown
    run_started_at: datetime | None = None
    run_lock_until: datetime | None = None
    off_cooldown_until: datetime | None = None
    last_seen: datetime | None = None
    cycle_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "idle_since": _iso(self.idle_since),
            "run_started_at": _iso(self.run_started_at),
            "run_lock_until": _iso(self.run_lock_until),
            "off_cooldown_until": _iso(self.off_cooldown_until),
            "last_seen": _iso(self.last_seen),
            "cycle_count": self.cycle_count,
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> PumpGuardState:
        if not isinstance(data, dict):
            return cls()
        running = data.get("running")
        try:
            cycles = int(data.get("cycle_count", 0))
        except (TypeError, ValueError):
            cycles = 0
        return cls(
            running=running if isinstance(running, bool) else None,
            idle_since=_dt(data.get("idle_since")),
            run_started_at=_dt(data.get("run_started_at")),
            run_lock_until=_dt(data.get("run_lock_until")),
            off_cooldown_until=_dt(data.get("off_cooldown_until")),
            last_seen=_dt(data.get("last_seen")),
            cycle_count=cycles,
        )


class PumpGuard:
    """Coordinates minimum run time, aggressive fallback, cycle repeat and restart lock."""

    def __init__(self, cfg: PumpGuardConfig, state: PumpGuardState | None = None) -> None:
        self.cfg = cfg
        self.state = state or PumpGuardState()

    # -- persistence ------------------------------------------------------------
    def dump(self) -> dict[str, Any]:
        return self.state.to_dict()

    def load(self, data: dict | None) -> None:
        self.state = PumpGuardState.from_dict(data)

    # -- observation ------------------------------------------------------------
    def observe(self, now: datetime, any_active: bool) -> str | None:
        """Feed the real state of the group. Returns "started", "stopped" or None."""
        s = self.state
        if s.last_seen is not None and now - s.last_seen > _STALE_AFTER:
            s.running = None  # HA was down: what happened in the meantime is unknown
            s.run_lock_until = None
        s.last_seen = now

        if s.running is None:  # first observation: adopt it, never guess a lock
            s.running = any_active
            if any_active:
                s.idle_since = None
            return None

        if any_active and not s.running:
            idle_min = (now - s.idle_since).total_seconds() / 60.0 if s.idle_since else math.inf
            s.running, s.run_started_at, s.cycle_count = True, now, 1
            s.off_cooldown_until = None
            if self.cfg.min_on_minutes > 0 and idle_min >= self.cfg.idle_before_run_minutes:
                s.run_lock_until = now + timedelta(minutes=self.cfg.min_on_minutes)
            else:
                s.run_lock_until = None
            return "started"

        if not any_active and s.running:
            s.running, s.idle_since, s.run_lock_until, s.cycle_count = False, now, None, 0
            if self.cfg.min_off_minutes > 0:
                s.off_cooldown_until = now + timedelta(minutes=self.cfg.min_off_minutes)
            return "stopped"
        return None

    # -- queries ------------------------------------------------------------------
    def run_locked(self, now: datetime) -> bool:
        return self.state.run_lock_until is not None and now < self.state.run_lock_until

    def start_blocked(self, now: datetime) -> bool:
        return self.state.off_cooldown_until is not None and now < self.state.off_cooldown_until

    def minutes_left(self, now: datetime) -> float:
        if not self.run_locked(now):
            return 0.0
        return (self.state.run_lock_until - now).total_seconds() / 60.0

    def cooldown_left(self, now: datetime) -> float:
        if not self.start_blocked(now):
            return 0.0
        return (self.state.off_cooldown_until - now).total_seconds() / 60.0

    def near_target(self, mode: str, room_temp: float | None, target: float | None) -> bool:
        """Room is within the safe band of its target (heat: from below, cool: from above)."""
        if room_temp is None or target is None:
            return False
        band = self.cfg.safe_off_band_c
        if mode == K.SEASON_HEAT:
            return room_temp >= target - band
        if mode == K.SEASON_COOL:
            return room_temp <= target + band
        return False

    # -- switch-off decision --------------------------------------------------------
    def evaluate_stop(
        self,
        now: datetime,
        mode: str,
        room_temp: float | None,
        restart_threshold: float | None,
        drift_per_hour: float | None = None,
    ) -> tuple[bool, str]:
        """May the running pump stop now? Returns (allowed, reason).

        hold_min_run     minimum run time not over yet
        repeat_cycle     room is (still) too close to the temperature that restarts the pump:
                         keep running and arm another minimum run
        defer_unsafe_off the room would drift back to the restart threshold within
                         min_pump_off_minutes: keep running until it is safe
        allow_off        stop, the restart lock is armed when the unit really switches off
        """
        if self.run_locked(now):
            return False, STOP_HOLD_MIN_RUN
        if room_temp is None or restart_threshold is None or mode not in (K.SEASON_HEAT, K.SEASON_COOL):
            return True, STOP_ALLOW  # nothing temperature based to protect

        band = self.cfg.safe_off_band_c
        sign = 1.0 if mode == K.SEASON_HEAT else -1.0  # heat: the safe side is above the threshold
        if sign * (room_temp - restart_threshold) <= band:
            self._rearm(now)
            return False, STOP_REPEAT_CYCLE
        if self.cfg.min_off_minutes > 0 and drift_per_hour is not None:
            projected = room_temp + drift_per_hour * self.cfg.min_off_minutes / 60.0
            if sign * (projected - restart_threshold) <= band:
                return False, STOP_DEFER
        return True, STOP_ALLOW

    def _rearm(self, now: datetime) -> None:
        if self.cfg.min_on_minutes > 0:
            self.state.run_lock_until = now + timedelta(minutes=self.cfg.min_on_minutes)
            self.state.cycle_count += 1
