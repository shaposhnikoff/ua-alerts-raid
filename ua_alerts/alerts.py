"""Alert journal: reconcile provider snapshots into alert_intervals, derive levels, poll loop."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import aiosqlite

from . import db as dbm
from .sources.base import AlertProvider, RegionAlert, merge
from .timeutil import iso, utcnow

log = logging.getLogger(__name__)


async def threat_level(db: aiosqlite.Connection, oblast_slug: str | None, now: datetime) -> str:
    """Level for providers without red/yellow: yellow if only drones are active in/towards the oblast,
    red if missiles/KABs or nothing is known (conservative)."""
    if not oblast_slug:
        return "red"
    async with db.execute(
        "SELECT DISTINCT kind FROM threats WHERE expires_at > ? AND (oblast_slug = ? OR target_oblast = ?)",
        (iso(now), oblast_slug, oblast_slug),
    ) as cur:
        kinds = {r["kind"] for r in await cur.fetchall()}
    if "m" in kinds:
        return "red"
    if kinds & {"d", "rd"}:
        return "yellow"
    return "red"


async def reconcile(db: aiosqlite.Connection, alerts: list[RegionAlert], source: str,
                    now: datetime | None = None) -> dict[str, int]:
    """Apply a full snapshot of active alerts. Returns counters {opened, closed, updated}."""
    now = now or utcnow()
    snap = merge(alerts)
    for a in snap.values():
        if a.type == "district":
            await dbm.upsert_district(db, a.slug, a.name_uk, a.name_en, a.oblast_slug, a.ext_id)

    async with db.execute(
        "SELECT ai.id, ai.region_slug, ai.level, ai.level_src FROM alert_intervals ai WHERE ai.ended_at IS NULL"
    ) as cur:
        open_rows = {r["region_slug"]: r for r in await cur.fetchall()}

    stats = {"opened": 0, "closed": 0, "updated": 0}
    for slug, a in snap.items():
        oblast = a.slug if a.type == "state" else a.oblast_slug
        level, level_src = (a.level, "provider") if a.level else (await threat_level(db, oblast, now), "derived")
        row = open_rows.get(slug)
        if row is None:
            started = min(a.started_at, now)
            await db.execute(
                "INSERT INTO alert_intervals(region_slug, level, level_src, started_at, source) VALUES (?,?,?,?,?)",
                (slug, level, level_src, iso(started), source))
            stats["opened"] += 1
        elif row["level"] != level:
            await db.execute("UPDATE alert_intervals SET level=?, level_src=? WHERE id=?",
                             (level, level_src, row["id"]))
            stats["updated"] += 1

    for slug, row in open_rows.items():
        if slug not in snap:
            await db.execute("UPDATE alert_intervals SET ended_at=? WHERE id=?", (iso(now), row["id"]))
            stats["closed"] += 1

    await dbm.set_meta(db, "alerts_last_ok", iso(now))
    await db.commit()
    return stats


async def refresh_derived_levels(db: aiosqlite.Connection, now: datetime | None = None) -> None:
    """Re-evaluate derived levels when new threats arrive (only for providers without levels)."""
    now = now or utcnow()
    async with db.execute(
        "SELECT ai.id, ai.level, r.type, r.slug, r.oblast_slug FROM alert_intervals ai "
        "JOIN regions r ON r.slug = ai.region_slug WHERE ai.ended_at IS NULL AND ai.level_src = 'derived'"
    ) as cur:
        rows = await cur.fetchall()
    for r in rows:
        level = await threat_level(db, r["slug"] if r["type"] == "state" else r["oblast_slug"], now)
        if level != r["level"]:
            await db.execute("UPDATE alert_intervals SET level=? WHERE id=?", (level, r["id"]))
    await db.commit()


async def poll_loop(db: aiosqlite.Connection, provider: AlertProvider, interval: float) -> None:
    log.info("alerts: polling %s every %.0fs", provider.name, interval)
    while True:
        try:
            snap = await provider.fetch()
            if snap is not None:
                st = await reconcile(db, snap, provider.name)
                if any(st.values()):
                    log.info("alerts: %s (active regions: %d)", st, len({a.slug for a in snap}))
            else:
                await dbm.set_meta(db, "alerts_last_error", iso(utcnow()))
                await db.commit()
        except asyncio.CancelledError:
            raise
        except Exception:  # keep the loop alive whatever happens
            log.exception("alerts: poll iteration failed")
        await asyncio.sleep(interval)
