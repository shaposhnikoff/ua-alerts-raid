from datetime import timedelta

import httpx

from ua_alerts.alerts import reconcile, refresh_derived_levels
from ua_alerts.api import create_app
from ua_alerts.extract import Event, process_message
from ua_alerts.sources.base import RegionAlert
from ua_alerts.stats import dedupe_threats, merge_episodes
from ua_alerts.telegram import store_message
from ua_alerts.timeutil import iso, parse, utcnow


def ra(slug, typ, level, start, oblast=None, name=None):
    return RegionAlert(slug, typ, name or slug, None, oblast, level, start)


async def test_reconcile_open_update_close(db):
    t0 = utcnow() - timedelta(hours=2)
    snap = [ra("kyivska", "state", "red", t0),
            ra("brovarskyi-raion", "district", "yellow", t0, "kyivska", "Броварський район")]
    assert await reconcile(db, snap, "test", t0) == {"opened": 2, "closed": 0, "updated": 0}
    snap[1].level = "red"
    assert await reconcile(db, snap, "test", t0 + timedelta(minutes=5)) == {"opened": 0, "closed": 0, "updated": 1}
    assert await reconcile(db, snap[1:], "test", t0 + timedelta(minutes=30)) == {"opened": 0, "closed": 1, "updated": 0}
    async with db.execute("SELECT region_slug, ended_at FROM alert_intervals ORDER BY id") as cur:
        rows = [tuple(r) for r in await cur.fetchall()]
    assert rows[0] == ("kyivska", iso(t0 + timedelta(minutes=30)))
    assert rows[1][1] is None


def test_merge_episodes():
    now = utcnow()
    s = now - timedelta(hours=24)
    ivs = [(now - timedelta(hours=30), now - timedelta(hours=23)),   # clipped to window: 60 min
           (now - timedelta(hours=5), now - timedelta(hours=4)),     # overlaps next → one episode 5h..3h
           (now - timedelta(hours=4, minutes=30), now - timedelta(hours=3)),
           (now - timedelta(minutes=20), None)]                      # ongoing
    eps = merge_episodes(ivs, s, now)
    assert [e.minutes_in_window for e in eps] == [60, 120, 20]
    assert eps[-1].end is None


async def test_derived_level_from_threats(db):
    now = utcnow()
    await reconcile(db, [ra("kyiv", "state", None, now)], "test", now)
    async with db.execute("SELECT level, level_src FROM alert_intervals") as cur:
        assert tuple(await cur.fetchone()) == ("red", "derived")
    await store_message(db, "war_monitor", 1, now, "БпЛА курсом на Київ")
    await db.execute("INSERT INTO threats(message_id, channel, ts, expires_at, kind, weapon, oblast_slug) "
                     "VALUES (1,'war_monitor',?,?,'d','shahed','kyivska')", (iso(now), iso(now + timedelta(hours=2))))
    await db.execute("UPDATE threats SET target_oblast='kyiv'")
    await db.commit()
    await refresh_derived_levels(db, now)
    async with db.execute("SELECT level FROM alert_intervals") as cur:
        assert (await cur.fetchone())[0] == "yellow"


def test_dedupe_threats():
    now = utcnow()
    base = {"kind": "d", "weapon": "shahed", "count": None, "oblast_slug": "sumska", "place": "Ромни",
            "heading": None, "target_oblast": None, "expires_at": iso(now + timedelta(hours=2))}
    rows = [dict(base, id=1, channel="war_monitor", ts=iso(now)),
            dict(base, id=2, channel="kpszsu", ts=iso(now + timedelta(minutes=3)), count=4, heading="Полтава"),
            dict(base, id=3, channel="war_monitor", ts=iso(now + timedelta(minutes=40)))]
    out = dedupe_threats(rows, "kpszsu")
    assert len(out) == 2
    assert out[0]["sources"] == ["war_monitor", "kpszsu"] and out[0]["confirmed"] and out[0]["count"] == 4
    assert out[0]["heading"] == "Полтава"


class FakeLLM:
    model = "fake"

    async def extract(self, text, channel, ts):
        return [Event("shahed", "d", 120, 3, "kyivska", "Бровари", "Київ", "kyiv", None)]


async def test_process_message_and_api(db):
    now = utcnow()
    t0 = now - timedelta(minutes=25)
    await reconcile(db, [ra("kyiv", "state", "yellow", t0),
                         ra("brovarskyi-raion", "district", "yellow", t0, "kyivska", "Броварський район")],
                    "test", now)
    assert await store_message(db, "war_monitor", 7, now - timedelta(minutes=2), "3 шахеди на Бровари, курсом на Київ")
    assert not await store_message(db, "war_monitor", 7, now - timedelta(minutes=2), "3 шахеди на Бровари, курсом на Київ")
    async with db.execute("SELECT id, channel, ts, text FROM messages WHERE status='new'") as cur:
        row = await cur.fetchone()
    assert await process_message(db, FakeLLM(), None, row) == 1

    app = create_app(db)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = (await c.get("/api/v1/alerts")).json()
        assert r["active"] == 2 and {a["slug"] for a in r["alerts"]} == {"kyiv", "brovarskyi-raion"}

        r = (await c.get("/api/v1/alerts/kyivska-oblast")).json()
        assert r["slug"] == "kyivska" and r["active"] is False and r["active_anywhere"] is True
        assert r["districts_active"][0]["slug"] == "brovarskyi-raion"

        r = (await c.get("/api/v1/alerts/brovarskyi")).json()
        assert r["active"] and r["oblast_slug"] == "kyivska"

        r = (await c.get("/api/v1/stats/kyivska?period=24h")).json()
        assert r["alerts"]["count"] == 1 and r["alerts"]["recent"][0]["ended_at"] is None
        assert r["threats"] == {"d": 1} and r["districts"][0]["slug"] == "brovarskyi-raion"

        r = (await c.get("/api/v1/stats?period=7d")).json()
        assert {x["slug"] for x in r["regions"]} == {"kyiv", "kyivska"}

        r = (await c.get("/api/v1/display/kyiv?also=kyivska")).json()
        assert r["alert"]["active"] and r["alert"]["level"] == "yellow" and 24 <= r["alert"]["minutes"] <= 26
        assert r["also"][0]["slug"] == "kyivska" and r["also"][0]["active_anywhere"]
        assert r["threats"][0]["label_uk"] == "Шахед" and r["threats"][0]["count"] == 3
        assert r["headline"].startswith("🟡 Тривога") and "Шахед ×3 → Київ" in r["headline"]

        assert (await c.get("/api/v1/alerts/atlantis")).status_code == 404
        assert (await c.get("/api/v1/stats?period=1y")).status_code == 400
        assert "ua_alert_active" in (await c.get("/metrics")).text
        assert (await c.get("/healthz")).json()["ok"] is True
        r = await c.get("/api/v1/regions")
        assert any(x["slug"] == "brovarskyi-raion" and x["oblast_slug"] == "kyivska" for x in r.json()["regions"])

    # message edit → threats removed and message re-queued
    assert await store_message(db, "war_monitor", 7, now, "Бровари чисто")
    async with db.execute("SELECT COUNT(*) FROM threats") as cur:
        assert (await cur.fetchone())[0] == 0
    assert parse(iso(now)) == now
