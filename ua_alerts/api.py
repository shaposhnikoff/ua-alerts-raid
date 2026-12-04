"""HTTP API. /api/v1/* mirrors tryvoha.online (same paths and shapes); /api/v1/display and /threats are extras."""
from __future__ import annotations

from datetime import timedelta

import aiosqlite
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse

from . import db as dbm
from . import stats as st
from .timeutil import PERIODS, iso, minutes, parse, utcnow

STALE_AFTER = timedelta(minutes=3)


def create_app(db: aiosqlite.Connection, confirm_channel: str = "kpszsu") -> FastAPI:
    app = FastAPI(title="ua-alerts-raid", version="1.0",
                  description="Self-hosted air-raid alerts + threats API (tryvoha.online-compatible /api/v1)")
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET"], allow_headers=["*"])

    @app.middleware("http")
    async def cache_headers(request: Request, call_next):
        resp: Response = await call_next(request)
        if request.url.path.startswith("/api/") and resp.status_code == 200:
            resp.headers.setdefault("Cache-Control", "public, max-age=10")
        return resp

    def period_window(period: str):
        if period not in PERIODS:
            raise HTTPException(400, "period must be one of 24h, 7d, 30d")
        now = utcnow()
        return now - PERIODS[period], now

    async def region_or_404(slug: str) -> aiosqlite.Row:
        r = await st.resolve(db, slug)
        if r is None:
            raise HTTPException(404, f"unknown region {slug!r}; see /api/v1/regions")
        return r

    async def updated_at() -> str | None:
        return await dbm.get_meta(db, "alerts_last_ok")

    # ------------------------------------------------------------------ tryvoha-compatible --------------------

    @app.get("/api/v1/regions")
    async def regions():
        return {"regions": await st.list_regions(db)}

    @app.get("/api/v1/alerts")
    async def alerts():
        items = await st.active_alerts(db)
        return {"updated_at": await updated_at(), "active": len(items), "alerts": items}

    @app.get("/api/v1/alerts/{slug}")
    async def alert_one(slug: str):
        r = await region_or_404(slug)
        out = await st.region_state(db, r, utcnow())
        out["updated_at"] = await updated_at()
        return out

    @app.get("/api/v1/stats")
    async def stats_all(period: str = "24h"):
        start, end = period_window(period)
        ranking = []
        for reg in await st.list_regions(db):
            if reg["type"] != "state":
                continue
            eps = st.merge_episodes(await st.region_intervals(db, reg, start, end), start, end)
            sm = st.summarize(eps, end, recent=0)
            if sm["count"]:
                ranking.append({"slug": reg["slug"], "name_uk": reg["name_uk"], "name_en": reg["name_en"],
                                "alerts": sm["count"], "minutes_total": sm["minutes_total"],
                                "minutes_avg": sm["minutes_avg"], "minutes_max": sm["minutes_max"]})
        ranking.sort(key=lambda x: x["minutes_total"], reverse=True)
        th = await st.threats(db, since=start, until=end, confirm_channel=confirm_channel)
        return {"period": period, "from": iso(start), "to": iso(end),
                "threats": st.threat_counts(th), "regions": ranking}

    @app.get("/api/v1/stats/{slug}")
    async def stats_one(slug: str, period: str = "24h"):
        r = await region_or_404(slug)
        start, end = period_window(period)
        eps = st.merge_episodes(await st.region_intervals(db, r, start, end), start, end)
        th = await st.threats(db, since=start, until=end, oblasts=[st.oblast_of(r)],
                              confirm_channel=confirm_channel)
        out = {"slug": r["slug"], "type": r["type"], "period": period, "from": iso(start), "to": iso(end),
               "alerts": st.summarize(eps, end), "threats": st.threat_counts(th)}
        if r["type"] == "state":
            out["districts"] = await st.district_breakdown(db, r["slug"], start, end, end)
        return out

    @app.get("/api/v1/districts/{slug}")
    async def districts(slug: str, period: str = "7d"):
        r = await region_or_404(slug)
        if r["type"] != "state":
            raise HTTPException(400, "slug must be an oblast")
        start, end = period_window(period)
        return {"oblast_slug": r["slug"], "period": period,
                "districts": await st.district_breakdown(db, r["slug"], start, end, end)}

    # ------------------------------------------------------------------ extras -------------------------------

    @app.get("/api/v1/threats")
    async def threats(region: str | None = None, active: bool = True, period: str = "24h"):
        """Threat events (drones/missiles/KABs) extracted from Telegram. active=true → only not-yet-expired."""
        now = utcnow()
        oblasts = [st.oblast_of(await region_or_404(region))] if region else None
        if active:
            items = await st.threats(db, since=now - timedelta(hours=3), active_at=now, oblasts=oblasts,
                                     confirm_channel=confirm_channel)
        else:
            start, end = period_window(period)
            items = await st.threats(db, since=start, until=end, oblasts=oblasts, confirm_channel=confirm_channel)
        for t in items:
            t["age_min"] = minutes(parse(t["ts"]), now)
        return {"updated_at": iso(now), "count": len(items), "threats": items}

    @app.get("/api/v1/display/{slug}")
    async def display(slug: str, also: str = Query("", description="comma-separated extra regions, e.g. kyivska")):
        """One compact call for a wall display / ESP32: alert state, neighbours, active threats, headline."""
        now = utcnow()
        r = await region_or_404(slug)
        state = await st.region_state(db, r, now)
        extra = []
        for s in [x for x in also.split(",") if x.strip()]:
            er = await st.resolve(db, s)
            if er is None:
                continue
            es = await st.region_state(db, er, now)
            extra.append({"slug": es["slug"], "name_uk": es["name_uk"], "active": es["active"],
                          "active_anywhere": es.get("active_anywhere", es["active"]),
                          "level": es.get("level_anywhere") or es["level"], "minutes": es["minutes"]})

        oblasts = list(dict.fromkeys([st.oblast_of(r)] + [e["slug"] for e in extra if st.known_oblast(e["slug"])]))
        th = await st.threats(db, since=now - timedelta(hours=3), active_at=now, oblasts=oblasts,
                              confirm_channel=confirm_channel)
        compact = [{
            "kind": t["kind"], "weapon": t["weapon"], "label_uk": t["label_uk"], "count": t["count"],
            "oblast_slug": t["oblast_slug"], "place": t["place"], "heading": t["heading"],
            "target_oblast": t["target_oblast"], "age_min": minutes(parse(t["ts"]), now), "confirmed": t["confirmed"],
        } for t in reversed(th)]

        last = parse(await updated_at())
        headline = _headline(state, compact)
        out = {
            "slug": r["slug"], "name_uk": r["name_uk"], "updated_at": iso(last), "now": iso(now),
            "stale": last is None or now - last > STALE_AFTER,
            "alert": {"active": state["active"], "level": state["level"], "started_at": state["started_at"],
                      "minutes": state["minutes"], "via_oblast": state.get("via_oblast", False)},
            "also": extra, "threats": compact, "threats_summary": st.threat_counts(compact), "headline": headline,
        }
        if r["type"] == "state":
            out["oblast"] = {"active_anywhere": state["active_anywhere"],
                             "districts_active": len(state["districts_active"]),
                             "level_anywhere": state["level_anywhere"]}
        return out

    @app.get("/healthz")
    async def healthz():
        now = utcnow()
        last = parse(await updated_at())
        async with db.execute("SELECT MAX(ts) AS ts, COUNT(*) AS n FROM messages") as cur:
            m = await cur.fetchone()
        async with db.execute("SELECT status, COUNT(*) AS n FROM messages GROUP BY status") as cur:
            by_status = {row["status"]: row["n"] for row in await cur.fetchall()}
        ok = last is not None and now - last <= STALE_AFTER
        return JSONResponse(
            {"ok": ok, "alerts_last_ok": iso(last), "alerts_last_error": await dbm.get_meta(db, "alerts_last_error"),
             "telegram_last_message": m["ts"], "messages": by_status},
            status_code=200 if ok else 503)

    @app.get("/metrics", response_class=PlainTextResponse)
    async def metrics():
        """Prometheus exposition."""
        now = utcnow()
        lines = ["# TYPE ua_alert_active gauge"]
        for a in await st.active_alerts(db):
            lines.append(f'ua_alert_active{{slug="{a["slug"]}",type="{a["type"]}",level="{a["level"]}",'
                         f'oblast="{a["oblast_slug"] or a["slug"]}"}} 1')
        lines.append("# TYPE ua_threats_active gauge")
        th = await st.threats(db, since=now - timedelta(hours=3), active_at=now, confirm_channel=confirm_channel)
        for kind, n in st.threat_counts(th).items():
            lines.append(f'ua_threats_active{{kind="{kind}"}} {n}')
        last = parse(await updated_at())
        lines.append("# TYPE ua_alerts_poll_age_seconds gauge")
        lines.append(f"ua_alerts_poll_age_seconds {int((now - last).total_seconds()) if last else -1}")
        return "\n".join(lines) + "\n"

    return app


def _headline(state: dict, threats: list[dict]) -> str:
    icon = {"red": "🔴", "yellow": "🟡"}.get(state["level"] or "", "🟢")
    if state["active"]:
        head = f"{icon} Тривога · {state['minutes']} хв"
    elif state.get("active_anywhere"):
        head = "🟠 Тривога в районах області"
    else:
        head = "🟢 Немає тривоги"
    if threats:
        t = threats[0]
        what = t["label_uk"] + (f" ×{t['count']}" if t["count"] else "")
        where = f" → {t['heading']}" if t["heading"] else (f" · {t['place']}" if t["place"] else "")
        head += f" · {what}{where}"
    return head
