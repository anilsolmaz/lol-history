"""Environment configuration and atomic .env updater."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from app.constants import get_region_for_platform

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_PATH = PROJECT_ROOT / ".env"


@dataclass
class Settings:
    riot_api_key: str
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


def mask_api_key(key: str | None) -> str:
    """Return a safe masked representation of a Riot API key for UI display."""
    cleaned = (key or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 12:
        return "••••" + cleaned[-4:]
    prefix = cleaned[:10] if cleaned.startswith("RGAPI-") else cleaned[:4]
    return f"{prefix}••••{cleaned[-4:]}"


def update_env_file(env_path: Path, updates: dict[str, str]) -> None:
    """Atomically update or append key=value entries in a .env file with 0600 permissions."""
    env_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    remaining = dict(updates)
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in remaining:
                val = remaining.pop(key)
                new_lines.append(f"{key}={val}")
                continue
        new_lines.append(line)

    for key, val in remaining.items():
        new_lines.append(f"{key}={val}")

    content = "\n".join(new_lines) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(env_path.parent), prefix=".env.tmp.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            tmp_file.write(content)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, env_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise

    for key, val in updates.items():
        os.environ[key] = val
