# ua-alerts-raid

Личный self-hosted аналог [tryvoha.online](https://tryvoha.online): собирает воздушные тревоги и
сообщения об угрозах (шахеды, ракеты, балистика, КАБы, взлёты бортов) из открытых источников, разбирает
текст LLM-ом в структурированные события и отдаёт всё через HTTP API, **совместимый с `tryvoha.online/api/v1`**,
плюс компактный эндпоинт для настенного дисплея.

> ⚠️ Это не официальная система оповещения. Используйте как дополнительный сигнал, не вместо официальных тревог.

## Архитектура

```
 alerts.in.ua / ukrainealarm ──poll──▶ alerts.reconcile ──▶ alert_intervals ─┐
                                                                               │
 Telegram (@war_monitor,        ──▶ messages ──prefilter──▶ LLM (JSON) ──▶ threats ─┼─▶ SQLite ─▶ FastAPI /api/v1
  @aerisrimor, @kpszsu)             (telethon / t.me/s)        + Nominatim         │            /display, /metrics
                                                                               │
                         derived red/yellow level (если провайдер не даёт уровень) ◀┘
```

Один процесс, одна SQLite (WAL), без внешних зависимостей кроме источников.

| Модуль | Что делает |
|---|---|
| `ua_alerts/sources/alerts_in_ua.py` | `GET /v1/alerts/active.json`, уровни red/yellow, `If-Modified-Since` |
| `ua_alerts/sources/ukrainealarm.py` | официальный API «Повітряна тривога» v3 (`/alerts/status` как детектор изменений) |
| `ua_alerts/alerts.py` | снапшот → интервалы тревог (open/close/level), вывод уровня из угроз |
| `ua_alerts/telegram.py` | Telethon (real-time, правки сообщений) или парсинг `t.me/s/<channel>` без аккаунта |
| `ua_alerts/extract.py` | префильтр по ключевым словам → LLM → валидация, TTL угроз |
| `ua_alerts/geo.py` | геокодинг населённых пунктов (Nominatim, кэш), фолбэк — центр области |
| `ua_alerts/stats.py` | эпизоды (слияние перекрывающихся интервалов районов), статистика, дедуп угроз между каналами |
| `ua_alerts/api.py` | FastAPI: tryvoha-совместимые методы + `/display`, `/threats`, `/healthz`, `/metrics` |

## Что нужно получить

| Что | Где | Обязательно |
|---|---|---|
| Токен **alerts.in.ua** (или ключ **ukrainealarm**) | форма запроса API на alerts.in.ua / api.ukrainealarm.com | да, для тревог |
| Ключ LLM API | OpenAI / Anthropic / OpenRouter (любой OpenAI-совместимый endpoint) | да, для угроз |
| `api_id` / `api_hash` Telegram | https://my.telegram.org → API development tools | только для `TG_MODE=telethon` |

alerts.in.ua предпочтительнее: даёт уровни 🔴/🟡 сам. У ukrainealarm уровней нет — сервис выводит их из угроз:
только дроны в области → `yellow`, ракеты/КАБ или нет данных → `red`.

## Запуск

```bash
cp .env.example .env        # вписать токены
docker compose up -d --build
curl -s localhost:8080/api/v1/alerts | jq
```

Telegram в real-time режиме (вместо опроса веб-превью):

```bash
# в .env: TG_MODE=telethon, TG_API_ID=..., TG_API_HASH=...
docker compose run --rm -it ua-alerts python -m ua_alerts.tg_login   # один раз: телефон, код, 2FA
docker compose up -d
```

Образ также собирается в CI и публикуется в `ghcr.io/shaposhnikoff/ua-alerts-raid` (amd64 + arm64).

## API

Базовый URL `http://<host>:8080/api/v1`, JSON, CORS открыт, время в UTC ISO-8601, длительности в минутах,
`period` = `24h | 7d | 30d`.

| Метод | Что возвращает |
|---|---|
| `GET /regions` | справочник: области, м. Київ, районы (накапливаются по мере появления в данных провайдера) |
| `GET /alerts` | все активные тревоги (области и районы), `level`: `yellow` — дроны, `red` — ракеты / обычная тревога |
| `GET /alerts/{slug}` | состояние региона; для области — `districts_active`, `active_anywhere`, `level_anywhere` |
| `GET /stats?period=24h` | угрозы по типам + рейтинг областей по времени под тревогой |
| `GET /stats/{slug}?period=7d` | эпизоды тревог, `recent`, угрозы, разбивка по районам |
| `GET /districts/{slug}?period=7d` | тревоги по районам области |
| `GET /threats?region=kyivska&active=true` | события угроз: оружие, количество, место, курс, источники, `confirmed` |
| `GET /display/{slug}?also=kyivska` | **всё для дисплея одним запросом** (см. ниже) |
| `GET /healthz` | свежесть данных (503, если провайдер не отвечал > 3 мин) |
| `GET /metrics` | Prometheus: `ua_alert_active`, `ua_threats_active`, `ua_alerts_poll_age_seconds` |

Slug: `kyiv` — город, `kyivska` — область (суффикс `-oblast` допустим), районы — `brovarskyi-raion`
(суффикс `-raion` можно опустить). Коды угроз как у tryvoha: `d` ударные дроны, `rd` разведывательные,
`m` ракеты и КАБ, `a` предупреждения / взлёты, `u` прочее.

Логика подсчёта совпадает с tryvoha: «тревога в области» — время, когда под тревогой была сама область
или хотя бы один её район; перекрывающиеся интервалы склеиваются в один эпизод; текущий эпизод — `ended_at: null`.

### `/display/{slug}` — для дисплея

```bash
curl -s 'localhost:8080/api/v1/display/kyiv?also=kyivska' | jq
```

```json
{
  "slug": "kyiv", "name_uk": "м. Київ",
  "updated_at": "2026-12-04T10:46:30Z", "now": "2026-12-04T10:46:51Z", "stale": false,
  "alert": {"active": true, "level": "yellow", "started_at": "2026-12-04T10:21:06Z", "minutes": 25, "via_oblast": false},
  "also": [{"slug": "kyivska", "name_uk": "Київська область", "active": false, "active_anywhere": true,
            "level": "yellow", "minutes": 0}],
  "threats": [{"kind": "d", "weapon": "shahed", "label_uk": "Шахед", "count": 3, "oblast_slug": "kyivska",
               "place": "Бровари", "heading": "Київ", "target_oblast": "kyiv", "age_min": 2, "confirmed": true}],
  "threats_summary": {"d": 1},
  "headline": "🟡 Тривога · 25 хв · Шахед ×3 → Київ",
  "oblast": {"active_anywhere": true, "districts_active": 1, "level_anywhere": "yellow"}
}
```

`stale: true` означает, что данные о тревогах устарели (провайдер недоступен) — дисплей должен это показать,
а не рисовать «нет тревоги». Опрашивать чаще раза в 10–15 с смысла нет.

## Home Assistant

Готовый пакет: [`examples/homeassistant/ua_alerts.yaml`](examples/homeassistant/ua_alerts.yaml) —
бинарные сенсоры тревоги (город / любая часть области), уровень, длительность, статистика за 24 ч,
уведомление о начале и отбое.

## Как работает разбор Telegram

1. Сообщение (и его правки) сохраняется в `messages`.
2. Префильтр по ключевым словам (`БпЛА`, `шахед`, `балістика`, `КАБ`, `курсом`, `зліт`…) отсекает донаты,
   рекламу и болтовню — LLM не вызывается.
3. LLM возвращает JSON: `weapon`, `count`, `oblast` (slug из фиксированного списка), `place`, `heading`,
   `target_oblast`, `launch_point`. Невалидные значения деградируют в `other` / `null`, а не роняют обработку.
4. По оружию определяется тип и время жизни маркера: дроны 2 ч, крылатые 25 мин, балистика 8 мин, КАБ 10 мин.
5. `place` геокодируется (Nominatim, кэш в SQLite); если места нет — центр области и `vague: true`
   (рисовать область/конус, а не точку).
6. Одинаковые события из разных каналов в окне 10 минут склеиваются; если среди источников есть `@kpszsu`,
   событие `confirmed: true`.

Сообщения старше 3 ч (бэкфилл при старте) в LLM не отправляются.

## Разработка

```bash
pip install -e ".[dev]"
ruff check . && pytest -q
ALERTS_PROVIDER=off TG_MODE=off python -m ua_alerts.main   # API без источников
```

## Источники и ограничения

- Тревоги: alerts.in.ua (лимит 12 запросов/мин с IP) или ukrainealarm.com — по токену, с соблюдением их условий.
- Угрозы: публичные каналы @war_monitor, @aerisrimor, @kpszsu. Режим `web` читает публичные превью `t.me/s/…`.
- Геокодинг: OpenStreetMap Nominatim — не чаще 1 запроса в секунду, с осмысленным `User-Agent` (`NOMINATIM_USER_AGENT`).
- Схема ответа ukrainealarm v3 реализована по публичной документации; если поля изменятся — правка в `normalize()`.
