from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

KST = ZoneInfo("Asia/Seoul")


def now_kst() -> datetime:
    return datetime.now(tz=KST)


def to_kst(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).astimezone(KST)
    return dt.astimezone(KST)


def normalize_database_url(raw_url: str | None) -> str:
    if not raw_url or not raw_url.strip():
        return "sqlite:///./local_bot.db"
    url = raw_url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://") and "+psycopg" not in url:
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


def _parse_bool(val: str | None, default: bool = False) -> bool:
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on", "y"}


def _parse_csv(val: str | None) -> list[str]:
    if not val:
        return []
    return [item.strip() for item in val.split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    api_secret: str
    database_url: str
    recruit_room_name: str
    main_room_name: str
    bootstrap_admin_hashes: list[str]
    admin_setup_password: str
    dashboard_password: str
    macrodroid_webhook_url: str
    voice_room_interval_hours: int
    game_record_cooldown_minutes: int
    send_template_on_command: bool
    silent_recruit_mode: bool
    gemini_api_key: str
    gemini_model: str


def load_settings() -> Settings:
    admin_pw = os.getenv("ADMIN_SETUP_PASSWORD", "").strip()
    dash_pw = os.getenv("DASHBOARD_PASSWORD", "").strip() or admin_pw or "admin1234"
    return Settings(
        api_secret=os.getenv("API_SECRET", "change-this-to-a-strong-secret-key"),
        database_url=normalize_database_url(os.getenv("DATABASE_URL")),
        recruit_room_name=os.getenv("RECRUIT_ROOM_NAME", "구인방").strip(),
        main_room_name=os.getenv("MAIN_ROOM_NAME", "본방").strip(),
        bootstrap_admin_hashes=_parse_csv(os.getenv("BOOTSTRAP_ADMIN_HASHES")),
        admin_setup_password=admin_pw,
        dashboard_password=dash_pw,
        macrodroid_webhook_url=os.getenv("MACRODROID_WEBHOOK_URL", "").strip(),
        voice_room_interval_hours=max(1, int(os.getenv("VOICE_ROOM_INTERVAL_HOURS", "48"))),
        game_record_cooldown_minutes=max(0, int(os.getenv("GAME_RECORD_COOLDOWN_MINUTES", "10"))),
        send_template_on_command=_parse_bool(os.getenv("SEND_TEMPLATE_ON_COMMAND"), default=False),
        silent_recruit_mode=_parse_bool(os.getenv("SILENT_RECRUIT_MODE"), default=True),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-flash-latest").strip() or "gemini-flash-latest",
    )
