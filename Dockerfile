FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DB_PATH=/app/data/ua_alerts.db \
    TG_SESSION=/app/data/tg

WORKDIR /app
COPY pyproject.toml README.md ./
COPY ua_alerts ./ua_alerts
RUN pip install . \
 && useradd --system --uid 10001 --home /app app \
 && mkdir -p /app/data && chown app:app /app/data

USER app
VOLUME ["/app/data"]
EXPOSE 8080

# liveness only (API answers); data freshness is reported by /healthz
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/v1/regions', timeout=4)" || exit 1

CMD ["ua-alerts"]
