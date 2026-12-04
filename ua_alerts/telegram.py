"""Telegram ingestion: Telethon (MTProto user session, real time) or public web previews (t.me/s/<channel>)."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import aiosqlite
import httpx
from bs4 import BeautifulSoup

from .timeutil import iso, parse

log = logging.getLogger(__name__)


async def store_message(db: aiosqlite.Connection, channel: str, msg_id: int, ts: datetime, text: str) -> bool:
    """Insert a message; on edit (same id, different text) reset it for re-extraction.
    Returns True if there is something new to process."""
    text = (text or "").strip()
    if not text:
        return False
    channel = channel.lower()
    async with db.execute("SELECT id, text FROM messages WHERE channel=? AND msg_id=?", (channel, msg_id)) as cur:
        row = await cur.fetchone()
    if row is None:
        await db.execute("INSERT INTO messages(channel, msg_id, ts, text) VALUES (?,?,?,?)",
                         (channel, msg_id, iso(ts), text))
        await db.commit()
        return True
    if row["text"] != text:
        await db.execute("DELETE FROM threats WHERE message_id=?", (row["id"],))
        await db.execute("UPDATE messages SET text=?, status='new', attempts=0 WHERE id=?", (text, row["id"]))
        await db.commit()
        return True
    return False


# ---------------------------------------------------------------- web previews (no account) ---------------

def parse_web_preview(html: str) -> list[tuple[str, int, datetime, str]]:
    """Parse https://t.me/s/<channel> → [(channel, msg_id, ts, text)]."""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for div in soup.select("div.tgme_widget_message[data-post]"):
        post = div["data-post"]
        if "/" not in post:
            continue
        channel, _, mid = post.rpartition("/")
        text_el = div.select_one("div.tgme_widget_message_text")
        time_el = div.select_one("a.tgme_widget_message_date time[datetime]") or div.select_one("time[datetime]")
        if not text_el or not time_el:
            continue
        for br in text_el.find_all("br"):
            br.replace_with("\n")
        ts = parse(time_el["datetime"])
        if ts is None or not mid.isdigit():
            continue
        out.append((channel.lower(), int(mid), ts, text_el.get_text().strip()))
    return out


async def web_loop(db: aiosqlite.Connection, channels: list[str], interval: float, notify: asyncio.Event) -> None:
    log.info("telegram(web): polling %s every %.0fs", ", ".join(channels), interval)
    async with httpx.AsyncClient(timeout=20, headers={"User-Agent": "Mozilla/5.0 ua-alerts-raid"},
                                 follow_redirects=True) as client:
        while True:
            for ch in channels:
                try:
                    r = await client.get(f"https://t.me/s/{ch}")
                    r.raise_for_status()
                    new = 0
                    for channel, mid, ts, text in parse_web_preview(r.text):
                        new += await store_message(db, channel, mid, ts, text)
                    if new:
                        log.debug("telegram(web): %s +%d", ch, new)
                        notify.set()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 — one channel must not stop the others
                    log.warning("telegram(web): %s failed: %s", ch, e)
            await asyncio.sleep(interval)


# ---------------------------------------------------------------- Telethon (real time) --------------------

async def telethon_loop(db: aiosqlite.Connection, channels: list[str], api_id: int, api_hash: str,
                        session: str, notify: asyncio.Event, backfill: int = 30) -> None:
    from telethon import TelegramClient, events, utils

    client = TelegramClient(session, api_id, api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("Telegram session is not authorized — run `python -m ua_alerts.tg_login` once")

    entities = [await client.get_entity(ch) for ch in channels]
    # key by marked peer id (-100…) — that is what Message.chat_id returns for channels
    names = {utils.get_peer_id(e): (getattr(e, "username", None) or str(e.id)).lower() for e in entities}

    async def handle(msg) -> None:
        ch = names.get(msg.chat_id) or str(msg.chat_id)
        if await store_message(db, ch, msg.id, msg.date, msg.message or ""):
            notify.set()

    @client.on(events.NewMessage(chats=entities))
    async def _on_new(event):
        await handle(event.message)

    @client.on(events.MessageEdited(chats=entities))
    async def _on_edit(event):
        await handle(event.message)

    for e in entities:
        async for msg in client.iter_messages(e, limit=backfill):
            if await store_message(db, names[utils.get_peer_id(e)], msg.id, msg.date, msg.message or ""):
                notify.set()

    log.info("telegram(telethon): listening to %s", ", ".join(names.values()))
    try:
        await client.run_until_disconnected()
    finally:
        await client.disconnect()
