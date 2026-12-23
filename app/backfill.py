"""CLI entry point to run a full diff-only rate-limit-safe backfill for all tracked accounts."""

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

    try:
        await ddragon.load()
        accounts = db.list_tracked_accounts()
        targets = [a["puuid"] for a in accounts] if accounts else [None]

        for target in targets:
            label = target or f"{settings.riot_game_name}#{settings.riot_tag_line}"
            logger.info("Starting diff-only backfill for account: %s", label)
            result = await service.run_backfill(puuid=target)
            resolved_puuid = result.get("puuid") or target or service.my_puuid
            if not resolved_puuid:
                logger.warning("Account failed: %s", result)
                continue

            stats = db.get_overview_stats(resolved_puuid)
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
