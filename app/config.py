"""Read-only environment configuration loader."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from app.constants import get_region_for_platform

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_PATH = PROJECT_ROOT / ".env"


@dataclass
class Settings:
    riot_api_key: str = field(repr=False)
    riot_game_name: str
    riot_tag_line: str
    riot_puuid: str
    riot_platform: str
    riot_region: str
    db_path: Path
    riot_rate_delay: float
    host: str
    port: int
    auto_backfill_on_startup: bool
    env_path: Path
    live_check_cooldown_sec: int = 8


def _parse_bool(val: str | None, default: bool = True) -> bool:
    if val is None or val == "":
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def load_settings(env_path: Path | None = None) -> Settings:
    """Load configuration from .env file and environment variables."""
    target_env = env_path or DEFAULT_ENV_PATH
    if target_env.exists():
        load_dotenv(dotenv_path=target_env, override=False)

    platform = (os.getenv("RIOT_PLATFORM") or "na1").strip().lower()
    region = (os.getenv("RIOT_REGION") or get_region_for_platform(platform)).strip().lower()
    raw_db = (os.getenv("DB_PATH") or "./data/lol_history.db").strip()
    db_path = Path(raw_db)
    if not db_path.is_absolute():
        db_path = (PROJECT_ROOT / db_path).resolve()

    try:
        rate_delay = max(0.05, float(os.getenv("RIOT_RATE_DELAY") or "1.25"))
    except ValueError:
        rate_delay = 1.25

    try:
        port = int(os.getenv("PORT") or "8000")
    except ValueError:
        port = 8000

    try:
        live_cooldown = max(5, min(60, int(os.getenv("LIVE_CHECK_COOLDOWN_SEC") or "8")))
    except ValueError:
        live_cooldown = 8

    return Settings(
        riot_api_key=(os.getenv("RIOT_API_KEY") or "").strip(),
        riot_game_name=(os.getenv("RIOT_GAME_NAME") or "JitanX").strip(),
        riot_tag_line=(os.getenv("RIOT_TAG_LINE") or "SFO").strip(),
        riot_puuid=(os.getenv("RIOT_PUUID") or "").strip(),
        riot_platform=platform,
        riot_region=region,
        db_path=db_path,
        riot_rate_delay=rate_delay,
        host=(os.getenv("HOST") or "127.0.0.1").strip(),
        port=port,
        auto_backfill_on_startup=_parse_bool(os.getenv("AUTO_BACKFILL_ON_STARTUP"), True),
        env_path=target_env,
        live_check_cooldown_sec=live_cooldown,
    )
