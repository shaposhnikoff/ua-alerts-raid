"""Place-name geocoding: Nominatim (OSM) with a SQLite cache, oblast centroid as fallback."""
from __future__ import annotations

import asyncio
import logging
import time

import aiosqlite
import httpx

from .regions import OBLAST_BY_SLUG

log = logging.getLogger(__name__)


class Geocoder:
    def __init__(self, db: aiosqlite.Connection, url: str | None, user_agent: str):
        self.db = db
        self.url = url
        self._client = httpx.AsyncClient(timeout=10, headers={"User-Agent": user_agent}) if url else None
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def locate(self, place: str | None, oblast_slug: str | None) -> tuple[float | None, float | None, bool]:
        """→ (lat, lon, vague). vague=True means only the oblast is known (draw an area/cone, not a point)."""
        oblast = OBLAST_BY_SLUG.get(oblast_slug or "")
        if place and self._client:
            pt = await self._lookup(place, oblast.name_uk if oblast else None)
            if pt:
                return pt[0], pt[1], False
        if oblast:
            return oblast.lat, oblast.lon, True
        return None, None, True

    async def _lookup(self, place: str, oblast_name: str | None) -> tuple[float, float] | None:
        q = f"{place}, {oblast_name}" if oblast_name else place
        async with self.db.execute("SELECT lat, lon FROM geocache WHERE q=?", (q,)) as cur:
            row = await cur.fetchone()
        if row is not None:
            return (row["lat"], row["lon"]) if row["lat"] is not None else None
        async with self._lock:  # Nominatim usage policy: max 1 request/second
            wait = 1.1 - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()
            try:
                r = await self._client.get(self.url, params={
                    "q": q, "format": "jsonv2", "limit": 1, "countrycodes": "ua", "accept-language": "uk"})
                r.raise_for_status()
                data = r.json()
            except (httpx.HTTPError, ValueError) as e:
                log.warning("geocode %r failed: %s", q, e)
                return None  # do not cache transient failures
        pt = (float(data[0]["lat"]), float(data[0]["lon"])) if data else None
        await self.db.execute("INSERT OR REPLACE INTO geocache(q, lat, lon) VALUES (?,?,?)",
                              (q, pt[0] if pt else None, pt[1] if pt else None))
        await self.db.commit()
        return pt

    async def aclose(self) -> None:
        if self._client:
            await self._client.aclose()
