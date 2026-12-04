"""Runtime configuration (environment variables / .env)."""
from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- storage / http ---
    db_path: str = "data/ua_alerts.db"
    host: str = "0.0.0.0"
    port: int = 8080
    log_level: str = "INFO"

    # --- air-raid alerts provider ---
    # alerts_in_ua: has red/yellow levels natively (token via https://alerts.in.ua API request form)
    # ukrainealarm: official "Повітряна тривога" API (key via api.ukrainealarm.com request); level derived from threats
    alerts_provider: Literal["alerts_in_ua", "ukrainealarm", "off"] = "alerts_in_ua"
    alerts_in_ua_token: str = ""
    alerts_in_ua_url: str = "https://api.alerts.in.ua/v1"
    ukrainealarm_api_key: str = ""
    ukrainealarm_url: str = "https://api.ukrainealarm.com/api/v3"
    alerts_poll_seconds: float = 15.0  # alerts.in.ua hard limit is 12 req/min per IP

    # --- Telegram ---
    # telethon: MTProto user session, real-time (needs api_id/api_hash from my.telegram.org)
    # web: polls public previews t.me/s/<channel>, no account needed, ~20 s delay
    tg_mode: Literal["telethon", "web", "off"] = "web"
    tg_api_id: int = 0
    tg_api_hash: str = ""
    tg_session: str = "data/tg"
    tg_channels: str = "war_monitor,aerisrimor,kpszsu"
    tg_confirm_channel: str = "kpszsu"
    tg_web_poll_seconds: float = 20.0

    # --- LLM extraction (any OpenAI-compatible /chat/completions endpoint) ---
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_timeout: float = 30.0
    llm_json_mode: bool = True  # send response_format=json_object

    # --- geocoding ---
    geocoder: Literal["nominatim", "off"] = "nominatim"
    nominatim_url: str = "https://nominatim.openstreetmap.org/search"
    nominatim_user_agent: str = "ua-alerts-raid/1.0 (contact: admin@example.com)"

    @property
    def channels(self) -> list[str]:
        return [c.strip().lstrip("@") for c in self.tg_channels.split(",") if c.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
