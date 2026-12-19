"""API request budget for the (global) Daikin Onecta rate limit.

Pure python on purpose. The gateway sensor reports the remaining daily requests.
Everything that lowers it and is not one of our own writes is "polling / external".
We never poll ourselves; we only budget *writes* (PATCHes).
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone, tzinfo
from enum import StrEnum

from . import const as K


class BudgetMode(StrEnum):
    NORMAL = "normal"
    ECO = "eco"
    MINIMAL = "minimal"
    FALLBACK = "fallback"


class BudgetManager:
    HARD_FLOOR = 3          # never write below this, not even P0
    MAX_PER_MINUTE = 15     # Onecta also has a per-minute limit (20)

    def __init__(self, cfg: dict, tz: tzinfo | None = None) -> None:
        self.tz = tz
        self.limit: float = float(cfg[K.CONF_DAILY_LIMIT])
        self.remaining: float | None = None
        self.last_reset: datetime | None = None
        self.prev_day_rate = 5.0            # polling req/h guess until learned
        self.mode = BudgetMode.NORMAL
        self.spendable = 0.0
        self.writes_per_hour = 0.0
        self._prev: float | None = None
        self._anchor: datetime | None = None
        self._external_used = 0.0
        self._pending: list[list] = []      # [ts, remaining cost]
        self._write_times: deque[datetime] = deque(maxlen=60)
        self.update_config(cfg)

    def update_config(self, cfg: dict) -> None:
        self.reserve_pct = float(cfg[K.CONF_RESERVE_PCT])
        self.write_cost = max(0.1, float(cfg[K.CONF_WRITE_COST]))
        self.eco_below = float(cfg[K.CONF_ECO_BELOW])
        self.minimal_below = float(cfg[K.CONF_MINIMAL_BELOW])
        new_limit = float(cfg[K.CONF_DAILY_LIMIT])
        if self.remaining is not None:
            self.limit = max(new_limit, self.remaining)
        else:
            self.limit = new_limit

    # -- observation ------------------------------------------------------
    def on_remaining(self, value: float, now: datetime) -> None:
        if self._prev is not None:
            if value > self._prev:      # remaining only ever grows on a reset
                self._on_reset(now)
            elif value < self._prev:
                drop = self._prev - value
                self._external_used += drop - self._consume_pending(now, drop)
        self.limit = max(self.limit, value)
        if self._anchor is None:
            self._anchor = now
        self._prev = self.remaining = value

    def _on_reset(self, now: datetime) -> None:
        hours = self._hours_since_anchor(now)
        if hours >= 6:
            self.prev_day_rate = self._external_used / hours
        self.last_reset, self._anchor = now, now
        self._external_used = 0.0
        self._pending.clear()

    def _consume_pending(self, now: datetime, drop: float) -> float:
        self._pending = [p for p in self._pending if now - p[0] < timedelta(seconds=180)]
        used = 0.0
        for p in self._pending:
            take = min(p[1], drop - used)
            p[1] -= take
            used += take
            if used >= drop:
                break
        self._pending = [p for p in self._pending if p[1] > 0]
        return used

    def learn_from_states(self, samples: list[tuple[datetime, float]]) -> None:
        """Rebuild state from recorder history (list of (time, remaining))."""
        for ts, val in samples:
            self.on_remaining(val, ts)

    # -- derived ----------------------------------------------------------
    def _hours_since_anchor(self, now: datetime) -> float:
        return max((now - self._anchor).total_seconds() / 3600, 0.0) if self._anchor else 0.0

    def polling_per_hour(self, now: datetime) -> float:
        hours = self._hours_since_anchor(now)
        cur = self._external_used / max(hours, 0.05)
        w = min(hours / 6, 1.0)
        return w * cur + (1 - w) * self.prev_day_rate

    def next_reset(self, now: datetime) -> datetime:
        if self.last_reset:
            t = self.last_reset + timedelta(hours=24)
            while t <= now:
                t += timedelta(hours=24)
            return t
        local = now.astimezone(self.tz) if self.tz else now
        return (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)

    def hours_to_reset(self, now: datetime) -> float:
        return max((self.next_reset(now) - now).total_seconds() / 3600, 0.25)

    def compute(self, now: datetime) -> BudgetMode:
        if self.remaining is None:
            self.mode = BudgetMode.NORMAL
            return self.mode
        hours = self.hours_to_reset(now)
        reserve = self.limit * self.reserve_pct / 100
        self.spendable = self.remaining - reserve - self.polling_per_hour(now) * hours
        self.writes_per_hour = self.spendable / hours / self.write_cost
        if self.spendable <= 0:
            self.mode = BudgetMode.FALLBACK
        elif self.writes_per_hour < self.minimal_below:
            self.mode = BudgetMode.MINIMAL
        elif self.writes_per_hour < self.eco_below:
            self.mode = BudgetMode.ECO
        else:
            self.mode = BudgetMode.NORMAL
        return self.mode

    @property
    def interval_factor(self) -> float:
        return {BudgetMode.NORMAL: 1, BudgetMode.ECO: 3,
                BudgetMode.MINIMAL: 6, BudgetMode.FALLBACK: 6}[self.mode]

    @property
    def hysteresis_factor(self) -> float:
        return {BudgetMode.NORMAL: 1, BudgetMode.ECO: 2,
                BudgetMode.MINIMAL: 3, BudgetMode.FALLBACK: 3}[self.mode]

    # -- gating -------------------------------------------------------------
    def can_write(self, priority: K.Priority, now: datetime) -> bool:
        if self.remaining is not None and self.remaining <= self.HARD_FLOOR:
            return False
        recent = sum(1 for t in self._write_times if now - t < timedelta(seconds=60))
        if recent >= self.MAX_PER_MINUTE:
            return False
        if priority == K.Priority.SAFETY:
            return True
        if priority == K.Priority.USER:
            reserve = self.limit * self.reserve_pct / 100
            return self.mode != BudgetMode.FALLBACK or (self.remaining or 0) > reserve * 0.5
        if priority == K.Priority.COMFORT:
            return self.mode in (BudgetMode.NORMAL, BudgetMode.ECO)
        return self.mode == BudgetMode.NORMAL

    def note_write(self, cost: float, now: datetime) -> None:
        self._pending.append([now, cost])
        self._write_times.append(now)

    # -- persistence ----------------------------------------------------------
    def dump(self) -> dict:
        return {
            "last_reset": self.last_reset.astimezone(timezone.utc).isoformat() if self.last_reset else None,
            "prev_day_rate": self.prev_day_rate,
            "limit": self.limit,
        }

    def load(self, data: dict) -> None:
        if data.get("last_reset"):
            dt = datetime.fromisoformat(data["last_reset"])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=self.tz or timezone.utc)
            self.last_reset = dt.astimezone(timezone.utc)
        self.prev_day_rate = float(data.get("prev_day_rate", self.prev_day_rate))
        self.limit = max(self.limit, float(data.get("limit", self.limit)))
