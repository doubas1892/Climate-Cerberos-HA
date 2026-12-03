"""Hourly forecast -> outlook values (pure python)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

SUNNY_CONDITIONS = {"sunny", "partlycloudy"}


@dataclass
class Outlook:
    valid: bool = False
    now_temp: float | None = None
    avg_4h: float | None = None
    avg_12h: float | None = None
    avg_24h: float | None = None
    max_12h: float | None = None
    min_12h: float | None = None
    sunny_hours_4h: int = 0


def _parse(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def build_outlook(items: list[dict], now: datetime, now_temp: float | None) -> Outlook:
    """Aggregate the forecast list returned by weather.get_forecasts (hourly)."""
    pts = []
    for it in items:
        dt, temp = _parse(it.get("datetime")), it.get("temperature")
        if dt is None or temp is None or dt < now - timedelta(hours=1):
            continue
        pts.append((dt, float(temp), it.get("condition")))
    pts.sort(key=lambda p: p[0])

    def within(h: int) -> list[float]:
        return [t for d, t, _ in pts if d <= now + timedelta(hours=h)]

    w4, w12, w24 = within(4), within(12), within(24)
    if len(w12) < 3:
        return Outlook(valid=False, now_temp=now_temp)
    avg = lambda xs: round(sum(xs) / len(xs), 1)  # noqa: E731
    sunny = sum(1 for d, _, c in pts if d <= now + timedelta(hours=4) and c in SUNNY_CONDITIONS)
    return Outlook(
        valid=True, now_temp=now_temp,
        avg_4h=avg(w4 or w12), avg_12h=avg(w12), avg_24h=avg(w24 or w12),
        max_12h=max(w12), min_12h=min(w12), sunny_hours_4h=sunny,
    )
