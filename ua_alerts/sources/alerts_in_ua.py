"""alerts.in.ua provider: GET /v1/alerts/active.json (token required, 12 req/min hard limit per IP).

Docs: https://devs.alerts.in.ua/ — alert objects carry location_type (oblast|raion|city|hromada|unknown),
alert_type (air_raid|artillery_shelling|...), alert_level (red|yellow), location_oblast, location_raion.
"""
from __future__ import annotations

import logging

import httpx

from ..regions import OBLAST_BY_SLUG, district_slug, oblast_slug_by_name
from ..timeutil import parse, utcnow
from .base import RegionAlert

log = logging.getLogger(__name__)


def normalize(payload: dict) -> list[RegionAlert]:
    out: list[RegionAlert] = []
    for a in payload.get("alerts", []):
        if a.get("alert_type") != "air_raid" or a.get("finished_at"):
            continue
        ltype = a.get("location_type")
        title = a.get("location_title") or ""
        level = a.get("alert_level") if a.get("alert_level") in ("red", "yellow") else None
        started = parse(a.get("started_at")) or utcnow()
        oblast = oblast_slug_by_name(a.get("location_oblast")) or oblast_slug_by_name(title)

        if ltype == "oblast" or (ltype == "city" and oblast_slug_by_name(title) in ("kyiv", "sevastopol")):
            slug = oblast_slug_by_name(title)
            if not slug:
                log.warning("alerts.in.ua: unknown oblast %r", title)
                continue
            o = OBLAST_BY_SLUG[slug]
            out.append(RegionAlert(slug, "state", o.name_uk, o.name_en, None, level, started,
                                   str(a.get("location_uid") or "")))
            continue

        # raion, or hromada/city → attribute to its raion
        raion = title if ltype == "raion" else a.get("location_raion")
        if not raion:
            log.debug("alerts.in.ua: no raion for %r (%s)", title, ltype)
            continue
        uid = str(a.get("location_uid") or "") if ltype == "raion" else None
        name_en = a.get("location_title_en") if ltype == "raion" else None
        out.append(RegionAlert(district_slug(raion), "district", raion, name_en, oblast, level, started, uid))
    return out


class AlertsInUa:
    name = "alerts_in_ua"

    def __init__(self, token: str, base_url: str = "https://api.alerts.in.ua/v1"):
        if not token:
            raise ValueError("ALERTS_IN_UA_TOKEN is required for alerts_provider=alerts_in_ua")
        self._client = httpx.AsyncClient(
            base_url=base_url, timeout=15, headers={"Authorization": f"Bearer {token}"})
        self._last_modified: str | None = None
        self._last: list[RegionAlert] | None = None

    async def fetch(self) -> list[RegionAlert] | None:
        headers = {"If-Modified-Since": self._last_modified} if self._last_modified else {}
        try:
            r = await self._client.get("/alerts/active.json", headers=headers)
        except httpx.HTTPError as e:
            log.warning("alerts.in.ua request failed: %s", e)
            return None
        if r.status_code == 304 and self._last is not None:
            return self._last
        if r.status_code == 429:
            log.warning("alerts.in.ua: 429 rate limited — increase ALERTS_POLL_SECONDS")
            return None
        if r.status_code != 200:
            log.warning("alerts.in.ua: HTTP %s %s", r.status_code, r.text[:200])
            return None
        self._last_modified = r.headers.get("Last-Modified")
        self._last = normalize(r.json())
        return self._last

    async def aclose(self) -> None:
        await self._client.aclose()
