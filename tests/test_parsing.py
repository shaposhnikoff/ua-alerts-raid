from datetime import UTC, datetime

import pytest

from ua_alerts.extract import PREFILTER, parse_llm_output
from ua_alerts.regions import district_slug, oblast_slug_by_name
from ua_alerts.sources import alerts_in_ua, ukrainealarm
from ua_alerts.telegram import parse_web_preview


@pytest.mark.parametrize("name,slug", [
    ("Київська область", "kyivska"), ("м. Київ", "kyiv"), ("Kyiv oblast", "kyivska"), ("Kyiv city", "kyiv"),
    ("Чернівецька область", "chernivetska"), ("Чернігівська область", "chernihivska"),
    ("Кіровоградська обл.", "kirovogradska"), ("kirovogradska", "kirovogradska"),
    ("Автономна Республіка Крим", "crimea"), ("Марс", None),
])
def test_oblast_names(name, slug):
    assert oblast_slug_by_name(name) == slug


def test_district_slug():
    assert district_slug("Броварський район") == "brovarskyi-raion"
    assert district_slug("Кам'янець-Подільський район") == "kamianets-podilskyi-raion"


def test_alerts_in_ua_normalize():
    payload = {"alerts": [
        {"location_title": "Київська область", "location_type": "oblast", "alert_type": "air_raid",
         "alert_level": "red", "started_at": "2026-12-04T08:00:00.000Z", "finished_at": None, "location_uid": "14",
         "location_oblast": "Київська область"},
        {"location_title": "Броварський район", "location_type": "raion", "alert_type": "air_raid",
         "alert_level": "yellow", "started_at": "2026-12-04T09:00:00Z", "location_uid": "1404",
         "location_oblast": "Київська область", "location_title_en": "Brovarskyi district"},
        {"location_title": "Калитянська громада", "location_type": "hromada", "alert_type": "air_raid",
         "alert_level": "yellow", "started_at": "2026-12-04T09:05:00Z",
         "location_oblast": "Київська область", "location_raion": "Броварський район"},
        {"location_title": "м. Київ", "location_type": "city", "alert_type": "air_raid", "alert_level": "yellow",
         "started_at": "2026-12-04T09:10:00Z", "location_oblast": "м. Київ"},
        {"location_title": "Нікопольський район", "location_type": "raion", "alert_type": "artillery_shelling",
         "started_at": "2026-12-04T09:10:00Z", "location_oblast": "Дніпропетровська область"},
    ]}
    res = alerts_in_ua.normalize(payload)
    by = [(a.slug, a.type, a.level, a.oblast_slug) for a in res]
    assert ("kyivska", "state", "red", None) in by
    assert ("brovarskyi-raion", "district", "yellow", "kyivska") in by
    assert ("kyiv", "state", "yellow", None) in by
    assert sum(1 for b in by if b[0] == "brovarskyi-raion") == 2  # raion + hromada → merged later
    assert not any(b[0].startswith("nikopol") for b in by)  # artillery ignored


def test_ukrainealarm_normalize():
    hier = ukrainealarm.Hierarchy({"states": [{
        "regionId": "14", "regionName": "Київська область", "regionType": "State",
        "regionChildIds": [{"regionId": "71", "regionName": "Броварський район", "regionType": "District",
                            "regionChildIds": [{"regionId": "1293", "regionName": "Калитянська територіальна громада",
                                                "regionType": "Community", "regionChildIds": []}]}]}]})
    payload = [
        {"regionId": "1293", "regionType": "Community", "regionName": "Калитянська територіальна громада",
         "lastUpdate": "2026-12-04T09:00:00Z", "activeAlerts": [{"type": "AIR", "lastUpdate": "2026-12-04T09:00:00Z"}]},
        {"regionId": "31", "regionType": "State", "regionName": "м. Київ", "lastUpdate": "2026-12-04T09:01:00Z",
         "activeAlerts": [{"type": "AIR", "lastUpdate": "2026-12-04T09:01:00Z"}]},
        {"regionId": "9", "regionType": "State", "regionName": "Дніпропетровська область",
         "activeAlerts": [{"type": "ARTILLERY", "lastUpdate": "2026-12-04T09:01:00Z"}]},
    ]
    res = {a.slug: a for a in ukrainealarm.normalize(payload, hier)}
    assert set(res) == {"brovarskyi-raion", "kyiv"}
    assert res["brovarskyi-raion"].oblast_slug == "kyivska"
    assert res["kyiv"].level is None


def test_prefilter():
    assert PREFILTER.search("Група ударних БпЛА на Сумщині курсом на Полтавщину")
    assert PREFILTER.search("Швидкісна ціль на Київ")
    assert PREFILTER.search("Балістика з Брянська!")
    assert not PREFILTER.search("Підтримайте канал, дякуємо за донати")


def test_parse_llm_output():
    content = """```json
    {"events": [
      {"weapon": "shahed", "count": "3", "oblast": "Сумська область", "place": "Ромни", "heading": "Полтава",
       "target_oblast": "poltavska", "launch_point": "Курськ"},
      {"weapon": "laser_cannon", "oblast": "kyiv"},
      "garbage"
    ]}
    ```"""
    ev = parse_llm_output(content)
    assert len(ev) == 2
    assert (ev[0].kind, ev[0].count, ev[0].oblast, ev[0].target_oblast, ev[0].ttl) == ("d", 3, "sumska", "poltavska", 120)
    assert (ev[1].weapon, ev[1].kind, ev[1].oblast) == ("other", "u", "kyiv")


def test_web_preview():
    html = """
    <div class="tgme_widget_message" data-post="war_monitor/101">
      <div class="tgme_widget_message_text">🛵 3х БпЛА на Броварщину<br/>курсом на Київ</div>
      <a class="tgme_widget_message_date"><time datetime="2026-12-04T10:15:00+00:00"></time></a>
    </div>
    <div class="tgme_widget_message" data-post="war_monitor/102"><div>photo only</div></div>
    """
    msgs = parse_web_preview(html)
    assert msgs == [("war_monitor", 101, datetime(2026, 12, 4, 10, 15, tzinfo=UTC),
                     "🛵 3х БпЛА на Броварщину\nкурсом на Київ")]
