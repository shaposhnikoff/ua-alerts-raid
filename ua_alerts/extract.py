"""Telegram message → structured threat events, via an OpenAI-compatible LLM endpoint.

Pipeline per message: cheap keyword prefilter → LLM (JSON) → validation/normalization → geocoding → threats rows.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import timedelta

import aiosqlite
import httpx

from .alerts import refresh_derived_levels
from .geo import Geocoder
from .regions import OBLAST_BY_SLUG, OBLASTS, oblast_slug_by_name
from .timeutil import iso, parse, utcnow

log = logging.getLogger(__name__)

# weapon → (kind, ttl minutes). kind codes match tryvoha: d strike drones, rd recon drones,
# m missiles & KABs, a threat warnings / takeoffs, u other.
WEAPONS: dict[str, tuple[str, int]] = {
    "shahed": ("d", 120), "gerbera": ("d", 120), "strike_drone": ("d", 120),
    "recon_drone": ("rd", 60),
    "cruise_missile": ("m", 25), "kalibr": ("m", 25), "kh101": ("m", 25), "kh59": ("m", 15), "kh69": ("m", 15),
    "kh22": ("m", 15), "iskander_k": ("m", 25),
    "ballistic": ("m", 8), "iskander_m": ("m", 8), "kinzhal": ("m", 8), "kn23": ("m", 8),
    "kab": ("m", 10), "missile": ("m", 15),
    "bomber_takeoff": ("a", 40), "mig31k_takeoff": ("a", 30), "threat_warning": ("a", 30),
    "explosion": ("u", 15), "other": ("u", 30),
}

PREFILTER = re.compile(
    r"бпла|шахед|шахід|герань|гербер|дрон|мопед|ракет|баліст|крилат|калібр|х-?\s?(101|59|69|22|555)|іскандер|"
    r"кинджал|кінджал|\bкаб|\bкр\b|ту-?\s?(95|22|160)|міг-?\s?31|зліт|пуск|загроз|вибух|розвід|орлан|zala|"
    r"supercam|ланцет|швидкісн|\bціл[ьі]|курсом|напрямк|рух на|в бік|uav|drone|missile|ballistic",
    re.IGNORECASE,
)
MAX_AGE = timedelta(hours=3)  # do not spend LLM calls on stale backfill

_OBLAST_LIST = "\n".join(f"- {o.slug}: {o.name_uk}" for o in OBLASTS)

SYSTEM_PROMPT = f"""You extract air-threat events from Ukrainian air-defence monitoring Telegram posts.
Return ONLY a JSON object: {{"events": [ ... ]}}. Return {{"events": []}} if the post does not report a
CURRENT aerial threat (daily summaries, statistics, donations, ads, all-clear, analysis, explosions aftermath
without a threat, or posts about past days).

Each event object:
- "weapon": one of {", ".join(WEAPONS)}
   shahed/gerbera = strike drones (Шахед, Герань, Гербера, "мопед", generic "ударні БпЛА" → strike_drone);
   recon_drone = Орлан, Zala, Supercam, "розвідувальний БпЛА"; kab = КАБ/УМПК guided bombs;
   iskander_m/kinzhal/kn23/ballistic = ballistic; kalibr/kh101/kh59/kh69/kh22/iskander_k/cruise_missile = cruise;
   bomber_takeoff = зліт Ту-95/Ту-160/Ту-22 or tactical aviation; mig31k_takeoff = зліт МіГ-31К;
   threat_warning = "загроза застосування ..." without a concrete object; explosion = "вибухи" reports.
- "count": integer number of objects if stated, else null
- "oblast": slug of the oblast where the threat is NOW (see list), or null if unknown/outside Ukraine
- "place": settlement or raion name in Ukrainian nominative as written in the post (e.g. "Бровари",
   "Броварський район"), or null if only the oblast is known
- "heading": where it is moving ("Біла Церква", "Київ", "північ", "захід"), or null
- "target_oblast": slug of the oblast it is heading to, or null
- "launch_point": launch area if stated ("Курськ", "Шаталово", "Чорне море", "Приморсько-Ахтарськ"), or null

Regional names: "Київщина"=kyivska, "Київ"/"столиця"=kyiv (city), "Сумщина"=sumska, "Харківщина"=kharkivska, etc.
One post may contain several events (several groups/regions) — emit one event per group per oblast.
Oblast slugs:
{_OBLAST_LIST}
"""


@dataclass
class Event:
    weapon: str
    kind: str
    ttl: int
    count: int | None
    oblast: str | None
    place: str | None
    heading: str | None
    target_oblast: str | None
    launch_point: str | None


def _slug(v) -> str | None:
    if not v or not isinstance(v, str):
        return None
    v = v.strip().lower()
    return v if v in OBLAST_BY_SLUG else oblast_slug_by_name(v)


def _str(v) -> str | None:
    return v.strip()[:120] if isinstance(v, str) and v.strip() else None


def parse_llm_output(content: str) -> list[Event]:
    """Validate and normalize the model's JSON. Unknown values degrade gracefully instead of failing."""
    m = re.search(r"\{.*\}", content, re.DOTALL)
    if not m:
        raise ValueError(f"no JSON object in LLM output: {content[:200]!r}")
    data = json.loads(m.group(0))
    raw = data.get("events", []) if isinstance(data, dict) else []
    events: list[Event] = []
    for e in raw:
        if not isinstance(e, dict):
            continue
        weapon = str(e.get("weapon") or "other").strip().lower()
        if weapon not in WEAPONS:
            weapon = "other"
        kind, ttl = WEAPONS[weapon]
        count = e.get("count")
        try:
            count = int(count) if count is not None else None
        except (TypeError, ValueError):
            count = None
        events.append(Event(weapon, kind, ttl, count, _slug(e.get("oblast")), _str(e.get("place")),
                            _str(e.get("heading")), _slug(e.get("target_oblast")), _str(e.get("launch_point"))))
    return events


class LLMClient:
    def __init__(self, base_url: str, api_key: str, model: str, timeout: float, json_mode: bool = True):
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout, headers=headers)
        self.model = model
        self.json_mode = json_mode

    async def extract(self, text: str, channel: str, ts: str) -> list[Event]:
        body = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": f"Channel: @{channel}\nPosted (UTC): {ts}\n\n{text}"},
            ],
        }
        if self.json_mode:
            body["response_format"] = {"type": "json_object"}
        r = await self._client.post("/chat/completions", json=body)
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"]
        return parse_llm_output(content)

    async def aclose(self) -> None:
        await self._client.aclose()


async def process_message(db: aiosqlite.Connection, llm: LLMClient, geo: Geocoder | None, row) -> int:
    """Extract threats from one message row. Returns number of events stored."""
    ts = parse(row["ts"])
    if utcnow() - ts > MAX_AGE or not PREFILTER.search(row["text"]):
        await db.execute("UPDATE messages SET status='skipped' WHERE id=?", (row["id"],))
        await db.commit()
        return 0
    events = await llm.extract(row["text"], row["channel"], row["ts"])
    await db.execute("DELETE FROM threats WHERE message_id=?", (row["id"],))
    for ev in events:
        lat = lon = None
        vague = True
        if geo:
            lat, lon, vague = await geo.locate(ev.place, ev.oblast)
        elif ev.oblast:
            o = OBLAST_BY_SLUG[ev.oblast]
            lat, lon = o.lat, o.lon
        await db.execute(
            "INSERT INTO threats(message_id, channel, ts, expires_at, kind, weapon, count, oblast_slug, place, "
            "heading, target_oblast, launch_point, lat, lon, vague) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (row["id"], row["channel"], row["ts"], iso(ts + timedelta(minutes=ev.ttl)), ev.kind, ev.weapon,
             ev.count, ev.oblast, ev.place, ev.heading, ev.target_oblast, ev.launch_point, lat, lon, int(vague)))
    await db.execute("UPDATE messages SET status='done' WHERE id=?", (row["id"],))
    await db.commit()
    return len(events)


async def worker_loop(db: aiosqlite.Connection, llm: LLMClient, geo: Geocoder | None,
                      notify: asyncio.Event, max_attempts: int = 3) -> None:
    log.info("extract: LLM worker started (model=%s)", llm.model)
    while True:
        try:
            await asyncio.wait_for(notify.wait(), timeout=15)
        except TimeoutError:
            pass
        notify.clear()
        while True:
            async with db.execute(
                "SELECT id, channel, ts, text FROM messages WHERE status='new' ORDER BY ts LIMIT 20"
            ) as cur:
                rows = await cur.fetchall()
            if not rows:
                break
            for row in rows:
                try:
                    n = await process_message(db, llm, geo, row)
                    if n:
                        log.info("extract: @%s → %d event(s)", row["channel"], n)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 — keep worker alive, retry later
                    log.warning("extract: message %s failed: %s", row["id"], e)
                    await db.execute(
                        "UPDATE messages SET attempts=attempts+1, "
                        "status=CASE WHEN attempts+1 >= ? THEN 'error' ELSE 'new' END WHERE id=?",
                        (max_attempts, row["id"]))
                    await db.commit()
                    await asyncio.sleep(5)
            await refresh_derived_levels(db)
