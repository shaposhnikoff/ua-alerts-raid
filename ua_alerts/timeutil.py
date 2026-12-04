"""UTC time helpers. All timestamps are stored as ISO-8601 'YYYY-MM-DDTHH:MM:SSZ' (lexically sortable)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

PERIODS = {"24h": timedelta(hours=24), "7d": timedelta(days=7), "30d": timedelta(days=30)}


def utcnow() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def minutes(a: datetime, b: datetime) -> int:
    return max(0, int((b - a).total_seconds() // 60))
