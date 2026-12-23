"""CLI entry point to run a full rate-limit-safe backfill into SQLite."""

from __future__ import annotations

import asyncio
import datetime
import logging

from app.config import load_settings
from app.database import Database
from app.ddragon import DDragonCache
from app.riot_client import RiotApiClient
from app.sync_service import SyncService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("backfill")


async def _run() -> None:
    settings = load_settings()
    db = Database(settings.db_path)
    riot = RiotApiClient(api_key=settings.riot_api_key, rate_delay=settings.riot_rate_delay)
    ddragon = DDragonCache()
    service = SyncService(settings, db, riot, ddragon)

    async def log_progress() -> None:
        last_line = ""
        while True:
            st = service.get_status()
            line = (
                f"[{st['state']}] {st['phase_label']} | "
                f"db={st['total_in_db']} fetched={st['fetched_this_run']} "
                f"remaining={st['remaining']} eta={st['eta_seconds']}s"
            )
            if line != last_line:
                logger.info(line)
                last_line = line
            if st["state"] in ("completed", "api_key_expired", "error") and not st["is_running"]:
                break
            await asyncio.sleep(3.0)

    try:
        await ddragon.load()
        watcher = asyncio.create_task(log_progress())
        result = await service.run_backfill()
        await asyncio.sleep(0.1)
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass

        stats = db.get_overview_stats(service.my_puuid)
        oldest = (
            datetime.datetime.fromtimestamp(stats["oldest_match_at"] / 1000, datetime.timezone.utc).isoformat()
            if stats["oldest_match_at"]
            else "N/A"
        )
        newest = (
            datetime.datetime.fromtimestamp(stats["newest_match_at"] / 1000, datetime.timezone.utc).isoformat()
            if stats["newest_match_at"]
            else "N/A"
        )
        logger.info("Backfill finished: %s", result)
        logger.info(
            "Summary -> total_matches=%d | wins=%d losses=%d | unique_players=%d | repeat_2+=%d | nick_changed=%d | range=%s .. %s",
            stats["total_matches"],
            stats["wins"],
            stats["losses"],
            stats["unique_players"],
            stats["repeat_players"],
            stats["nick_changed_players"],
            oldest,
            newest,
        )
    finally:
        await riot.close()
        db.close()


if __name__ == "__main__":
    asyncio.run(_run())
