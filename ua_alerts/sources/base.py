"""Common model for alert providers."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

LEVEL_RANK = {"yellow": 1, "red": 2}


@dataclass
class RegionAlert:
    slug: str
    type: str                 # 'state' | 'district'
    name_uk: str
    name_en: str | None
    oblast_slug: str | None   # parent oblast for districts
    level: str | None         # 'red' | 'yellow' | None (provider has no level → derived later)
    started_at: datetime
    ext_id: str | None = None


def merge(alerts: list[RegionAlert]) -> dict[str, RegionAlert]:
    """Collapse several alerts of one region (e.g. several hromadas of one raion) into one:
    earliest start, highest level."""
    out: dict[str, RegionAlert] = {}
    for a in alerts:
        cur = out.get(a.slug)
        if cur is None:
            out[a.slug] = a
            continue
        cur.started_at = min(cur.started_at, a.started_at)
        if LEVEL_RANK.get(a.level or "", 0) > LEVEL_RANK.get(cur.level or "", 0):
            cur.level = a.level
    return out


class AlertProvider(Protocol):
    name: str

    async def fetch(self) -> list[RegionAlert] | None:
        """Return the full list of currently active air-raid alerts, or None if the fetch failed
        (None must NOT close open alerts)."""
        ...

    async def aclose(self) -> None: ...
