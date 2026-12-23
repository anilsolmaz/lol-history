"""FastAPI application serving the LoL Encounter & Live Lobby Tracker API and UI."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.config import PROJECT_ROOT, Settings, load_settings, mask_api_key, update_env_file
from app.constants import PLATFORM_TO_REGION, get_region_for_platform
from app.database import Database
from app.ddragon import DDragonCache
from app.riot_client import RiotApiClient, RiotApiError, RiotApiKeyExpiredError, RiotNotFoundError
from app.sync_service import SyncService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("lol-history")

STATIC_DIR: Path = PROJECT_ROOT / "static"


class ApiKeyUpdatePayload(BaseModel):
    api_key: str = Field(..., min_length=10, max_length=128)
    game_name: str | None = Field(default=None, max_length=64)
    tag_line: str | None = Field(default=None, max_length=32)
    platform: str | None = Field(default=None, max_length=10)


def create_app(
    settings_override: Settings | None = None,
    riot_override: RiotApiClient | None = None,
    ddragon_override: DDragonCache | None = None,
    auto_start_sync: bool | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    settings = settings_override or load_settings()
    db = Database(settings.db_path)
    riot = riot_override or RiotApiClient(
        api_key=settings.riot_api_key,
        rate_delay=settings.riot_rate_delay,
    )
    ddragon = ddragon_override or DDragonCache()
    sync_service = SyncService(settings, db, riot, ddragon)
    should_auto_sync = settings.auto_backfill_on_startup if auto_start_sync is None else auto_start_sync

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await ddragon.load()
        if should_auto_sync and settings.riot_api_key:
            sync_service.start_backfill_background()
        yield
        await sync_service.stop_background_tasks()
        if riot_override is None:
            await riot.close()
        db.close()

    app = FastAPI(
        title="LoL Karşılaşma ve Canlı Lobi Takip",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.db = db
    app.state.riot = riot
    app.state.ddragon = ddragon
    app.state.sync = sync_service

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def serve_index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "db_journal_mode": db.get_journal_mode(),
            "ddragon_version": ddragon.version,
        }

    @app.get("/api/overview")
    async def overview() -> dict[str, Any]:
        stats = await asyncio.to_thread(
            db.get_overview_stats, sync_service.my_puuid
        ) if sync_service.my_puuid else {
            "total_matches": 0,
            "wins": 0,
            "losses": 0,
            "remakes": 0,
            "win_rate": 0.0,
            "oldest_match_at": None,
            "newest_match_at": None,
            "unique_players": 0,
            "repeat_players": 0,
            "nick_changed_players": 0,
            "nick_changed_repeat_players": 0,
            "most_encountered": None,
        }
        return {
            "account": {
                "puuid": sync_service.my_puuid,
                "game_name": sync_service.my_game_name,
                "tag_line": sync_service.my_tag_line,
                "riot_id": f"{sync_service.my_game_name}#{sync_service.my_tag_line}"
                if sync_service.my_tag_line
                else sync_service.my_game_name,
                "platform": settings.riot_platform,
                "region": settings.riot_region,
            },
            "stats": stats,
            "sync": sync_service.get_status(),
            "ddragon_version": ddragon.version,
            "has_api_key": bool(riot.api_key),
        }

    @app.get("/api/live")
    async def live_game(sync: bool = Query(default=True)) -> dict[str, Any]:
        return await sync_service.get_live_game(include_incremental_sync=sync)

    @app.get("/api/live/preview")
    async def live_preview(match_id: str | None = Query(default=None)) -> dict[str, Any]:
        return await sync_service.preview_lobby_from_match(match_id=match_id)

    @app.get("/api/encounters")
    async def list_encounters(
        search: str = Query(default=""),
        relation: str = Query(default="all"),
        min_games: int = Query(default=2, ge=1, le=100),
        nick_changed: bool = Query(default=False),
        queue: str = Query(default="all"),
        sort: str = Query(default="games_desc"),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        if not sync_service.my_puuid:
            return {"total": 0, "limit": limit, "offset": offset, "items": []}

        data = await asyncio.to_thread(
            db.get_all_time_encounters,
            sync_service.my_puuid,
            search=search,
            relation=relation,
            min_games=min_games,
            nick_changed_only=nick_changed,
            queue_filter=queue,
            sort=sort,
            limit=limit,
            offset=offset,
        )
        for item in data["items"]:
            item["top_champions_meta"] = [
                ddragon.by_name(name) for name in item.get("top_champions", [])
            ]
        return data

    @app.get("/api/encounters/{puuid}")
    async def encounter_detail(puuid: str) -> dict[str, Any]:
        if not sync_service.my_puuid:
            raise HTTPException(status_code=404, detail="Hesap henüz yapılandırılmadı.")
        detail = await asyncio.to_thread(db.get_player_detail, puuid, sync_service.my_puuid)
        if not detail:
            raise HTTPException(status_code=404, detail="Oyuncu kaydı bulunamadı.")
        detail["matches"] = sync_service._enrich_match_history_items(detail["matches"])
        return detail

    @app.get("/api/matches/recent")
    async def recent_matches(limit: int = Query(default=10, ge=1, le=50)) -> dict[str, Any]:
        if not sync_service.my_puuid:
            return {"items": []}
        rows = await asyncio.to_thread(db.get_recent_matches, sync_service.my_puuid, limit)
        for r in rows:
            ci = ddragon.by_id(r["my_champion_id"], r["my_champion_name"])
            r["my_champion_display"] = ci["name"]
            r["my_champion_icon"] = ci["icon_url"]
        return {"items": rows}

    @app.get("/api/sync/status")
    async def sync_status() -> dict[str, Any]:
        return sync_service.get_status()

    @app.post("/api/sync/backfill")
    async def trigger_backfill() -> dict[str, Any]:
        started = sync_service.start_backfill_background()
        return {
            "started": started,
            "sync": sync_service.get_status(),
        }

    @app.post("/api/sync/incremental")
    async def trigger_incremental() -> dict[str, Any]:
        result = await sync_service.run_incremental_sync()
        return {**result, "sync": sync_service.get_status()}

    @app.get("/api/settings")
    async def get_settings_info() -> dict[str, Any]:
        return {
            "has_api_key": bool(riot.api_key),
            "masked_api_key": mask_api_key(riot.api_key),
            "game_name": sync_service.my_game_name,
            "tag_line": sync_service.my_tag_line,
            "platform": settings.riot_platform,
            "region": settings.riot_region,
            "puuid": sync_service.my_puuid,
            "rate_delay": settings.riot_rate_delay,
            "sync_state": sync_service.get_status()["state"],
            "platforms": sorted(PLATFORM_TO_REGION.keys()),
        }

    @app.post("/api/settings/api-key")
    async def update_api_key(payload: ApiKeyUpdatePayload) -> dict[str, Any]:
        new_key = payload.api_key.strip()
        game_name = (payload.game_name or sync_service.my_game_name or settings.riot_game_name).strip()
        tag_line = (payload.tag_line or sync_service.my_tag_line or settings.riot_tag_line).strip()
        platform = (payload.platform or settings.riot_platform).strip().lower()
        if platform not in PLATFORM_TO_REGION:
            raise HTTPException(status_code=400, detail=f"Desteklenmeyen sunucu/platform: {platform}")
        region = get_region_for_platform(platform)

        # Validate the candidate API key against Riot Account-v1 before touching .env.
        try:
            acc = await riot.get_account_by_riot_id(
                game_name,
                tag_line,
                region,
                priority=True,
                api_key_override=new_key,
            )
        except RiotApiKeyExpiredError as exc:
            raise HTTPException(
                status_code=400,
                detail="Girilen Riot API anahtarı geçersiz veya süresi dolmuş (401/403). .env güncellenmedi.",
            ) from exc
        except RiotNotFoundError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"{game_name}#{tag_line} ({region}) hesabı bulunamadı. Riot ID ve sunucuyu kontrol edin.",
            ) from exc
        except RiotApiError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Riot API doğrulama hatası: {exc}",
            ) from exc

        # Persist atomically in .env and apply in memory.
        updates = {
            "RIOT_API_KEY": new_key,
            "RIOT_GAME_NAME": str(acc.get("gameName") or game_name),
            "RIOT_TAG_LINE": str(acc.get("tagLine") or tag_line),
            "RIOT_PUUID": str(acc["puuid"]),
            "RIOT_PLATFORM": platform,
            "RIOT_REGION": region,
        }
        update_env_file(settings.env_path, updates)

        settings.riot_api_key = new_key
        settings.riot_platform = platform
        settings.riot_region = region
        riot.set_api_key(new_key)
        sync_service._save_identity(acc)
        sync_service._status["state"] = "idle"
        sync_service._status["last_error"] = None
        sync_service._status["phase_label"] = "API Key güncellendi, senkronizasyon başlatılıyor..."

        started = sync_service.start_backfill_background()
        return {
            "ok": True,
            "masked_api_key": mask_api_key(new_key),
            "riot_id": f"{sync_service.my_game_name}#{sync_service.my_tag_line}",
            "platform": platform,
            "region": region,
            "backfill_started": started,
        }

    return app


app = create_app()
