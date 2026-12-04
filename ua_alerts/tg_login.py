"""One-time interactive Telegram login: creates the Telethon session file used by TG_MODE=telethon.

    docker compose run --rm -it ua-alerts python -m ua_alerts.tg_login
"""
from __future__ import annotations

import asyncio

from telethon import TelegramClient

from .config import get_settings


async def main() -> None:
    s = get_settings()
    if not s.tg_api_id or not s.tg_api_hash:
        raise SystemExit("Set TG_API_ID and TG_API_HASH (https://my.telegram.org → API development tools)")
    client = TelegramClient(s.tg_session, s.tg_api_id, s.tg_api_hash)
    await client.start()  # asks for phone, code and 2FA password in the terminal
    me = await client.get_me()
    print(f"Authorized as {me.first_name} (@{me.username}); session saved to {s.tg_session}.session")
    for ch in s.channels:
        e = await client.get_entity(ch)
        print(f"  channel ok: @{getattr(e, 'username', ch)} — {getattr(e, 'title', '')}")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
