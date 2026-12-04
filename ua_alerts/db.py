"""SQLite storage (aiosqlite, WAL). One shared connection for collector + API in the same process."""
from __future__ import annotations

import os

import aiosqlite

from .regions import OBLASTS

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS regions (
    slug        TEXT PRIMARY KEY,
    type        TEXT NOT NULL,              -- 'state' | 'district'
    name_uk     TEXT NOT NULL,
    name_en     TEXT,
    oblast_slug TEXT,                       -- for districts: parent oblast
    ext_id      TEXT                        -- provider id (location_uid / regionId)
);

-- One row per continuous alert of one region. ended_at IS NULL → still active.
CREATE TABLE IF NOT EXISTS alert_intervals (
    id          INTEGER PRIMARY KEY,
    region_slug TEXT NOT NULL,
    level       TEXT NOT NULL,              -- 'red' | 'yellow'
    level_src   TEXT NOT NULL DEFAULT 'provider',  -- 'provider' | 'derived'
    started_at  TEXT NOT NULL,
    ended_at    TEXT,
    source      TEXT
);
CREATE INDEX IF NOT EXISTS ix_alerts_region ON alert_intervals(region_slug, started_at);
CREATE INDEX IF NOT EXISTS ix_alerts_open ON alert_intervals(ended_at);
CREATE INDEX IF NOT EXISTS ix_alerts_end ON alert_intervals(started_at, ended_at);

-- Raw Telegram messages.
CREATE TABLE IF NOT EXISTS messages (
    id       INTEGER PRIMARY KEY,
    channel  TEXT NOT NULL,
    msg_id   INTEGER NOT NULL,
    ts       TEXT NOT NULL,
    text     TEXT NOT NULL,
    status   TEXT NOT NULL DEFAULT 'new',   -- new | skipped | done | error
    attempts INTEGER NOT NULL DEFAULT 0,
    UNIQUE (channel, msg_id)
);
CREATE INDEX IF NOT EXISTS ix_messages_status ON messages(status, id);

-- Structured threat events extracted from messages.
CREATE TABLE IF NOT EXISTS threats (
    id            INTEGER PRIMARY KEY,
    message_id    INTEGER NOT NULL REFERENCES messages(id),
    channel       TEXT NOT NULL,
    ts            TEXT NOT NULL,
    expires_at    TEXT NOT NULL,
    kind          TEXT NOT NULL,            -- d | rd | m | a | u  (same codes as tryvoha)
    weapon        TEXT NOT NULL,
    count         INTEGER,
    oblast_slug   TEXT,
    place         TEXT,
    heading       TEXT,
    target_oblast TEXT,
    launch_point  TEXT,
    lat           REAL,
    lon           REAL,
    vague         INTEGER NOT NULL DEFAULT 0  -- 1 = location known only to oblast level (draw a cone/area)
);
CREATE INDEX IF NOT EXISTS ix_threats_ts ON threats(ts);
CREATE INDEX IF NOT EXISTS ix_threats_oblast ON threats(oblast_slug, ts);

CREATE TABLE IF NOT EXISTS geocache (
    q   TEXT PRIMARY KEY,
    lat REAL,
    lon REAL
);

CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT
);
"""


async def connect(path: str) -> aiosqlite.Connection:
    if path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    db = await aiosqlite.connect(path)
    db.row_factory = aiosqlite.Row
    await db.executescript(SCHEMA)
    await seed_oblasts(db)
    await db.commit()
    return db


async def seed_oblasts(db: aiosqlite.Connection) -> None:
    await db.executemany(
        "INSERT INTO regions(slug, type, name_uk, name_en, oblast_slug) VALUES (?, 'state', ?, ?, NULL) "
        "ON CONFLICT(slug) DO UPDATE SET name_uk=excluded.name_uk, name_en=excluded.name_en",
        [(o.slug, o.name_uk, o.name_en) for o in OBLASTS],
    )


async def upsert_district(db: aiosqlite.Connection, slug: str, name_uk: str, name_en: str | None,
                          oblast_slug: str | None, ext_id: str | None = None) -> None:
    await db.execute(
        "INSERT INTO regions(slug, type, name_uk, name_en, oblast_slug, ext_id) VALUES (?, 'district', ?, ?, ?, ?) "
        "ON CONFLICT(slug) DO UPDATE SET name_uk=excluded.name_uk, "
        "name_en=COALESCE(excluded.name_en, regions.name_en), "
        "oblast_slug=COALESCE(excluded.oblast_slug, regions.oblast_slug), "
        "ext_id=COALESCE(excluded.ext_id, regions.ext_id)",
        (slug, name_uk, name_en, oblast_slug, ext_id),
    )


async def set_meta(db: aiosqlite.Connection, k: str, v: str) -> None:
    await db.execute("INSERT INTO meta(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))


async def get_meta(db: aiosqlite.Connection, k: str) -> str | None:
    async with db.execute("SELECT v FROM meta WHERE k=?", (k,)) as cur:
        row = await cur.fetchone()
    return row["v"] if row else None
