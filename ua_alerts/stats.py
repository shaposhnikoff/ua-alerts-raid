"""Read-side queries: current state, episode merging, statistics, threat dedup."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import aiosqlite

from .regions import OBLAST_BY_SLUG, SLUG_ALIASES
from .timeutil import iso, minutes, parse

LEVEL_RANK = {"yellow": 1, "red": 2}
LABELS_UK = {
    "shahed": "Шахед", "gerbera": "Гербера", "strike_drone": "Ударні БпЛА", "recon_drone": "Розвідувальний БпЛА",
    "cruise_missile": "Крилата ракета", "kalibr": "Калібр", "kh101": "Х-101", "kh59": "Х-59", "kh69": "Х-69",
    "kh22": "Х-22", "iskander_k": "Іскандер-К", "ballistic": "Балістика", "iskander_m": "Іскандер-М",
    "kinzhal": "Кинджал", "kn23": "KN-23", "kab": "КАБ", "missile": "Ракета", "bomber_takeoff": "Зліт бортів",
    "mig31k_takeoff": "Зліт МіГ-31К", "threat_warning": "Загроза", "explosion": "Вибухи", "other": "Інше",
}


# ------------------------------------------------------------------ regions ---------------------------------

async def resolve(db: aiosqlite.Connection, slug: str) -> aiosqlite.Row | None:
    s = slug.strip().lower()
    s = SLUG_ALIASES.get(s, s)
    candidates = [s]
    if s.endswith("-oblast"):
        candidates.insert(0, s[: -len("-oblast")])
    if not s.endswith("-raion"):
        candidates.append(s + "-raion")
    for c in candidates:
        async with db.execute("SELECT * FROM regions WHERE slug=?", (c,)) as cur:
            row = await cur.fetchone()
        if row:
            return row
    return None


async def list_regions(db: aiosqlite.Connection) -> list[dict]:
    async with db.execute("SELECT slug, type, name_uk, name_en, oblast_slug FROM regions "
                          "ORDER BY type DESC, oblast_slug, name_uk") as cur:
        return [dict(r) for r in await cur.fetchall()]


# ------------------------------------------------------------------ current state ---------------------------

async def active_alerts(db: aiosqlite.Connection) -> list[dict]:
    async with db.execute(
        "SELECT r.slug, r.type, r.name_uk, r.name_en, r.oblast_slug, ai.level, ai.started_at "
        "FROM alert_intervals ai JOIN regions r ON r.slug = ai.region_slug "
        "WHERE ai.ended_at IS NULL ORDER BY r.type DESC, ai.started_at"
    ) as cur:
        rows = [dict(r) for r in await cur.fetchall()]
    for r in rows:
        r["type"] = "state" if r["type"] == "state" else "district"
    return rows


async def region_state(db: aiosqlite.Connection, region: aiosqlite.Row, now: datetime) -> dict:
    """tryvoha /alerts/{slug} shape (+ a few extra fields)."""
    act = {a["slug"]: a for a in await active_alerts(db)}
    own = act.get(region["slug"])
    out = {"slug": region["slug"], "type": region["type"], "name_uk": region["name_uk"],
           "name_en": region["name_en"]}
    if region["type"] == "state":
        districts = [
            {"slug": a["slug"], "name_uk": a["name_uk"], "level": a["level"], "started_at": a["started_at"]}
            for a in act.values() if a["type"] == "district" and a["oblast_slug"] == region["slug"]
        ]
        out.update(active=own is not None, level=own["level"] if own else None,
                   started_at=own["started_at"] if own else None, districts_active=districts,
                   active_anywhere=own is not None or bool(districts))
        lvl = [own["level"]] if own else []
        lvl += [d["level"] for d in districts]
        out["level_anywhere"] = max(lvl, key=lambda x: LEVEL_RANK.get(x, 0)) if lvl else None
    else:
        parent = act.get(region["oblast_slug"] or "")
        src = own or parent
        out.update(oblast_slug=region["oblast_slug"], active=src is not None,
                   level=src["level"] if src else None, started_at=src["started_at"] if src else None,
                   via_oblast=own is None and parent is not None)
    out["minutes"] = minutes(parse(out["started_at"]), now) if out.get("started_at") else 0
    return out


# ------------------------------------------------------------------ episodes / stats ------------------------

@dataclass
class Episode:
    start: datetime
    end: datetime | None  # None → still ongoing
    minutes_in_window: int


def merge_episodes(intervals: list[tuple[datetime, datetime | None]], start: datetime, end: datetime) -> list[Episode]:
    """Union overlapping intervals into episodes; durations are clipped to [start, end]."""
    items = sorted((s, e) for s, e in intervals if s < end and (e is None or e > start))
    merged: list[list] = []  # [start, end_or_None, effective_end]
    for s, e in items:
        eff = e or end
        if merged and s <= merged[-1][2]:
            m = merged[-1]
            if e is None or m[1] is None:
                m[1] = None
            elif e > m[1]:
                m[1] = e
            m[2] = max(m[2], eff)
        else:
            merged.append([s, e, eff])
    return [Episode(s, e, minutes(max(s, start), min(eff, end))) for s, e, eff in merged]


def summarize(eps: list[Episode], now: datetime, recent: int = 10) -> dict:
    total = sum(e.minutes_in_window for e in eps)
    return {
        "count": len(eps),
        "minutes_total": total,
        "minutes_avg": round(total / len(eps)) if eps else 0,
        "minutes_max": max((e.minutes_in_window for e in eps), default=0),
        "recent": [
            {"started_at": iso(e.start), "ended_at": iso(e.end), "minutes": minutes(e.start, e.end or now)}
            for e in sorted(eps, key=lambda x: x.start, reverse=True)[:recent]
        ],
    }


async def _intervals(db: aiosqlite.Connection, where: str, args: tuple, start: datetime, end: datetime):
    async with db.execute(
        "SELECT ai.region_slug, ai.started_at, ai.ended_at FROM alert_intervals ai "
        f"JOIN regions r ON r.slug = ai.region_slug WHERE ({where}) "
        "AND ai.started_at < ? AND (ai.ended_at IS NULL OR ai.ended_at > ?)",
        (*args, iso(end), iso(start)),
    ) as cur:
        return [(r["region_slug"], parse(r["started_at"]), parse(r["ended_at"])) for r in await cur.fetchall()]


async def region_intervals(db, region, start, end):
    """Oblast: own state-level alerts ∪ all its districts. District: own ∪ parent oblast state-level alerts."""
    if region["type"] == "state":
        rows = await _intervals(db, "r.slug = ? OR r.oblast_slug = ?", (region["slug"], region["slug"]), start, end)
    else:
        rows = await _intervals(db, "r.slug = ? OR r.slug = ?", (region["slug"], region["oblast_slug"] or ""),
                                start, end)
    return [(s, e) for _, s, e in rows]


async def district_breakdown(db, oblast_slug: str, start, end, now) -> list[dict]:
    """Per-district stats (own district-level alerts only)."""
    rows = await _intervals(db, "r.oblast_slug = ? AND r.type = 'district'", (oblast_slug,), start, end)
    by: dict[str, list] = {}
    for slug, s, e in rows:
        by.setdefault(slug, []).append((s, e))
    async with db.execute("SELECT slug, name_uk, name_en FROM regions WHERE oblast_slug=? AND type='district'",
                          (oblast_slug,)) as cur:
        names = {r["slug"]: r for r in await cur.fetchall()}
    out = []
    for slug, ivs in by.items():
        sm = summarize(merge_episodes(ivs, start, end), now)
        n = names.get(slug)
        out.append({"slug": slug, "name_uk": n["name_uk"] if n else slug, "name_en": n["name_en"] if n else None,
                    "alerts": sm["count"], "minutes_total": sm["minutes_total"],
                    "minutes_avg": sm["minutes_avg"], "minutes_max": sm["minutes_max"]})
    out.sort(key=lambda d: d["minutes_total"], reverse=True)
    return out


# ------------------------------------------------------------------ threats ---------------------------------

def dedupe_threats(rows: list[dict], confirm_channel: str, window_min: int = 10) -> list[dict]:
    """Merge the same threat reported by several channels: same weapon kind + oblast + place within a window."""
    out: list[dict] = []
    for r in sorted(rows, key=lambda x: x["ts"]):
        ts = parse(r["ts"])
        key = (r["kind"], r["oblast_slug"], (r["place"] or "").lower())
        hit = None
        for o in reversed(out):
            if ts - parse(o["ts"]) > timedelta(minutes=window_min):
                break
            if (o["kind"], o["oblast_slug"], (o["place"] or "").lower()) == key and r["channel"] not in o["sources"]:
                hit = o
                break
        if hit:
            hit["sources"].append(r["channel"])
            hit["count"] = max(filter(None, [hit["count"], r["count"]]), default=None)
            hit["expires_at"] = max(hit["expires_at"], r["expires_at"])
            hit["heading"] = hit["heading"] or r["heading"]
            hit["target_oblast"] = hit["target_oblast"] or r["target_oblast"]
            hit["confirmed"] = hit["confirmed"] or r["channel"] == confirm_channel
        else:
            d = dict(r)
            d["sources"] = [r["channel"]]
            d["confirmed"] = r["channel"] == confirm_channel
            out.append(d)
    return out


async def threats(db: aiosqlite.Connection, *, since: datetime, until: datetime | None = None,
                  active_at: datetime | None = None, oblasts: list[str] | None = None,
                  confirm_channel: str = "kpszsu") -> list[dict]:
    q = ("SELECT id, channel, ts, expires_at, kind, weapon, count, oblast_slug, place, heading, target_oblast, "
         "launch_point, lat, lon, vague FROM threats WHERE ts >= ?")
    args: list = [iso(since)]
    if until:
        q += " AND ts < ?"
        args.append(iso(until))
    if active_at:
        q += " AND expires_at > ?"
        args.append(iso(active_at))
    if oblasts:
        ph = ",".join("?" * len(oblasts))
        q += f" AND (oblast_slug IN ({ph}) OR target_oblast IN ({ph}))"
        args += oblasts + oblasts
    async with db.execute(q + " ORDER BY ts", args) as cur:
        rows = [dict(r) for r in await cur.fetchall()]
    out = dedupe_threats(rows, confirm_channel)
    for t in out:
        t["label_uk"] = LABELS_UK.get(t["weapon"], t["weapon"])
        t["vague"] = bool(t["vague"])
        t.pop("channel", None)
    return out


def threat_counts(items: list[dict]) -> dict[str, int]:
    """Number of recognized (deduplicated) threat reports per kind — same meaning as tryvoha `threats`."""
    out: dict[str, int] = {}
    for t in items:
        out[t["kind"]] = out.get(t["kind"], 0) + 1
    return out


def oblast_of(region) -> str:
    return region["slug"] if region["type"] == "state" else (region["oblast_slug"] or "")


def known_oblast(slug: str) -> bool:
    return slug in OBLAST_BY_SLUG
