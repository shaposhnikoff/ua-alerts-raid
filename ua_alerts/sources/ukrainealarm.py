"""Official "Повітряна тривога" API (api.ukrainealarm.com, v3). API key: request form on the site.

Endpoints used (header `Authorization: <key>`):
  GET /alerts/status  → {"lastActionIndex": N}   cheap change detector
  GET /alerts         → [{regionId, regionName, regionEngName, regionType: State|District|Community,
                          lastUpdate, activeAlerts: [{regionId, regionType, type: AIR|ARTILLERY|..., lastUpdate}]}]
  GET /regions        → {"states": [{regionId, regionName, regionType, regionChildIds: [...]}]}  hierarchy
The API has no red/yellow level: level=None here and is derived from Telegram threats (alerts.derive_levels).
Field names follow the public v3 schema; if the API changes, adjust normalize().
"""
from __future__ import annotations

import logging

import httpx

from ..regions import OBLAST_BY_SLUG, district_slug, oblast_slug_by_name
from ..timeutil import parse, utcnow
from .base import RegionAlert

log = logging.getLogger(__name__)


class Hierarchy:
    """regionId → (kind, name, district_name, oblast_slug)"""

    def __init__(self, payload: dict):
        self.by_id: dict[str, tuple[str, str, str | None, str | None]] = {}
        for state in payload.get("states", []):
            oblast = oblast_slug_by_name(state.get("regionName"))
            self.by_id[str(state["regionId"])] = ("State", state.get("regionName", ""), None, oblast)
            self._walk(state.get("regionChildIds") or [], oblast, None)

    def _walk(self, children: list[dict], oblast: str | None, district: str | None) -> None:
        for ch in children:
            rtype = ch.get("regionType")
            name = ch.get("regionName", "")
            d = name if rtype == "District" else district
            self.by_id[str(ch["regionId"])] = (rtype, name, d, oblast)
            self._walk(ch.get("regionChildIds") or [], oblast, d)


def normalize(payload: list[dict], hier: Hierarchy | None) -> list[RegionAlert]:
    out: list[RegionAlert] = []
    for reg in payload:
        air = [a for a in reg.get("activeAlerts") or [] if a.get("type") == "AIR"]
        if not air:
            continue
        started = min((parse(a.get("lastUpdate")) for a in air if a.get("lastUpdate")), default=None) \
            or parse(reg.get("lastUpdate")) or utcnow()
        rid = str(reg.get("regionId"))
        rtype = reg.get("regionType")
        name = reg.get("regionName") or ""
        info = hier.by_id.get(rid) if hier else None

        if rtype == "State":
            slug = oblast_slug_by_name(name)
            if not slug:
                log.warning("ukrainealarm: unknown state %r", name)
                continue
            o = OBLAST_BY_SLUG[slug]
            out.append(RegionAlert(slug, "state", o.name_uk, o.name_en, None, None, started, rid))
        elif rtype == "District":
            oblast = info[3] if info else None
            out.append(RegionAlert(district_slug(name), "district", name, reg.get("regionEngName"),
                                   oblast, None, started, rid))
        elif rtype == "Community":
            # Kyiv city is a Community under Kyiv oblast in some API versions
            if oblast_slug_by_name(name) == "kyiv":
                o = OBLAST_BY_SLUG["kyiv"]
                out.append(RegionAlert("kyiv", "state", o.name_uk, o.name_en, None, None, started, rid))
                continue
            if not info or not info[2]:
                log.debug("ukrainealarm: community %r without known district", name)
                continue
            out.append(RegionAlert(district_slug(info[2]), "district", info[2], None, info[3], None, started))
    return out


class UkraineAlarm:
    name = "ukrainealarm"

    def __init__(self, api_key: str, base_url: str = "https://api.ukrainealarm.com/api/v3"):
        if not api_key:
            raise ValueError("UKRAINEALARM_API_KEY is required for alerts_provider=ukrainealarm")
        self._client = httpx.AsyncClient(base_url=base_url, timeout=15, headers={"Authorization": api_key})
        self._hier: Hierarchy | None = None
        self._last_index: int | None = None
        self._last: list[RegionAlert] | None = None

    async def _load_hierarchy(self) -> None:
        r = await self._client.get("/regions")
        r.raise_for_status()
        self._hier = Hierarchy(r.json())
        log.info("ukrainealarm: loaded %d regions", len(self._hier.by_id))

    async def fetch(self) -> list[RegionAlert] | None:
        try:
            if self._hier is None:
                await self._load_hierarchy()
            st = await self._client.get("/alerts/status")
            st.raise_for_status()
            idx = st.json().get("lastActionIndex")
            if idx is not None and idx == self._last_index and self._last is not None:
                return self._last
            r = await self._client.get("/alerts")
            r.raise_for_status()
            self._last = normalize(r.json(), self._hier)
            self._last_index = idx
            return self._last
        except (httpx.HTTPError, ValueError) as e:
            log.warning("ukrainealarm request failed: %s", e)
            return None

    async def aclose(self) -> None:
        await self._client.aclose()
