"""Entry point: collector tasks (alerts poller, Telegram ingest, LLM extraction) + HTTP API in one process."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import signal

import uvicorn

from . import db as dbm
from .alerts import poll_loop
from .api import create_app
from .config import Settings, get_settings
from .extract import LLMClient, worker_loop
from .geo import Geocoder
from .sources.alerts_in_ua import AlertsInUa
from .sources.ukrainealarm import UkraineAlarm
from .telegram import telethon_loop, web_loop

log = logging.getLogger("ua_alerts")


def build_provider(s: Settings):
    if s.alerts_provider == "alerts_in_ua":
        return AlertsInUa(s.alerts_in_ua_token, s.alerts_in_ua_url)
    if s.alerts_provider == "ukrainealarm":
        return UkraineAlarm(s.ukrainealarm_api_key, s.ukrainealarm_url)
    return None


async def supervise(name: str, factory, retry: float = 30.0) -> None:
    """Restart a background task if it crashes."""
    while True:
        try:
            await factory()
            log.warning("%s: exited, restarting in %.0fs", name, retry)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("%s: crashed, restarting in %.0fs", name, retry)
        await asyncio.sleep(retry)


async def run(s: Settings) -> None:
    db = await dbm.connect(s.db_path)
    notify = asyncio.Event()
    tasks: list[asyncio.Task] = []
    closers = []

    provider = build_provider(s)
    if provider:
        closers.append(provider.aclose)
        tasks.append(asyncio.create_task(
            supervise("alerts", lambda: poll_loop(db, provider, s.alerts_poll_seconds)), name="alerts"))
    else:
        log.warning("alerts provider is off — only Telegram threats will be collected")

    if s.tg_mode == "telethon":
        tasks.append(asyncio.create_task(supervise("telegram", lambda: telethon_loop(
            db, s.channels, s.tg_api_id, s.tg_api_hash, s.tg_session, notify)), name="telegram"))
    elif s.tg_mode == "web":
        tasks.append(asyncio.create_task(supervise("telegram", lambda: web_loop(
            db, s.channels, s.tg_web_poll_seconds, notify)), name="telegram"))

    llm_ready = bool(s.llm_api_key) or "api.openai.com" not in s.llm_base_url
    if s.tg_mode != "off" and llm_ready:
        llm = LLMClient(s.llm_base_url, s.llm_api_key, s.llm_model, s.llm_timeout, s.llm_json_mode)
        geo = Geocoder(db, s.nominatim_url if s.geocoder == "nominatim" else None, s.nominatim_user_agent)
        closers += [llm.aclose, geo.aclose]
        tasks.append(asyncio.create_task(
            supervise("extract", lambda: worker_loop(db, llm, geo, notify)), name="extract"))
    elif s.tg_mode != "off":
        log.warning("LLM_API_KEY not set — messages are stored but threats are not extracted")

    app = create_app(db, s.tg_confirm_channel)
    server = uvicorn.Server(uvicorn.Config(app, host=s.host, port=s.port, log_level=s.log_level.lower(),
                                           access_log=False))
    server.install_signal_handlers = lambda: None  # we handle signals ourselves
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    api_task = asyncio.create_task(server.serve(), name="api")
    log.info("API on http://%s:%d  (provider=%s, telegram=%s, llm=%s)", s.host, s.port, s.alerts_provider,
             s.tg_mode, s.llm_model if llm_ready else "off")
    await stop.wait()

    log.info("shutting down")
    server.should_exit = True
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await api_task
    for c in closers:
        with contextlib.suppress(Exception):
            await c()
    await db.close()


def main() -> None:
    s = get_settings()
    logging.basicConfig(level=s.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telethon").setLevel(logging.WARNING)
    asyncio.run(run(s))


if __name__ == "__main__":
    main()
