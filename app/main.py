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


class AccountCreatePayload(BaseModel):
    game_name: str | None = Field(default=None, max_length=64)
    tag_line: str | None = Field(default=None, max_length=32)
    riot_id: str | None = Field(default=None, max_length=100)
    platform: str = Field(..., min_length=2, max_length=10)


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
        version="1.1.0",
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

    @app.get("/api/accounts")
    async def list_accounts() -> dict[str, Any]:
        return {
            "accounts": sync_service.list_accounts(),
            "live_cooldown_seconds": settings.live_check_cooldown_sec,
        }

    @app.post("/api/accounts")
    async def create_account(payload: AccountCreatePayload) -> dict[str, Any]:
        gn = (payload.game_name or "").strip()
        tl = (payload.tag_line or "").strip()
        if payload.riot_id and "#" in payload.riot_id:
            parts = payload.riot_id.split("#", 1)
            gn = gn or parts[0].strip()
            tl = tl or parts[1].strip()
        elif gn and "#" in gn and not tl:
            parts = gn.split("#", 1)
            gn = parts[0].strip()
            tl = parts[1].strip()

        tl = tl.lstrip("#").strip()
        platform = payload.platform.strip().lower()
        if not gn or not tl:
            raise HTTPException(
                status_code=400,
                detail="Lütfen geçerli bir Game Name ve #Tagline girin (örn. JitanX#TR1).",
            )
        if platform not in PLATFORM_TO_REGION:
            raise HTTPException(
                status_code=400,
                detail=f"Desteklenmeyen sunucu/platform: {platform}",
            )

        try:
            res = await sync_service.add_account(gn, tl, platform)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RiotApiKeyExpiredError as exc:
            raise HTTPException(
                status_code=400,
                detail="Riot API anahtarı geçersiz veya süresi dolmuş. Önce API Key'i güncelleyin.",
            ) from exc
        except RiotNotFoundError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"{gn}#{tl} ({get_region_for_platform(platform)}) hesabı bulunamadı. Riot ID ve sunucuyu kontrol edin.",
            ) from exc
        except RiotApiError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Riot API doğrulama hatası: {exc}",
            ) from exc

        return {
            "ok": True,
            "account": res["account"],
            "backfill_started": res["backfill_started"],
            "accounts": sync_service.list_accounts(),
        }

    @app.delete("/api/accounts/{puuid}")
    async def delete_account(puuid: str) -> dict[str, Any]:
        accounts = db.list_tracked_accounts()
        if not any(a["puuid"] == puuid for a in accounts):
            raise HTTPException(status_code=404, detail="Hesap sekmesi bulunamadı.")
        if len(accounts) <= 1:
            raise HTTPException(
                status_code=400,
                detail="En az bir hesap açık kalmalıdır. Önce yeni hesap ekleyip sonra bu sekmeyi kapatabilirsiniz.",
            )
        sync_service.remove_account(puuid)
        return {
            "ok": True,
            "removed_puuid": puuid,
            "accounts": sync_service.list_accounts(),
        }

    @app.get("/api/overview")
    async def overview(puuid: str | None = Query(default=None)) -> dict[str, Any]:
        acct = sync_service.resolve_account(puuid)
        if acct is None and puuid:
            acct = sync_service.resolve_account(None)
        target_puuid = acct["puuid"] if acct else ""
        stats = await asyncio.to_thread(
            db.get_overview_stats, target_puuid
        ) if target_puuid else {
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
                "puuid": target_puuid,
                "game_name": acct["game_name"] if acct else sync_service.my_game_name,
                "tag_line": acct["tag_line"] if acct else sync_service.my_tag_line,
                "riot_id": acct["riot_id"] if acct else (
                    f"{sync_service.my_game_name}#{sync_service.my_tag_line}"
                    if sync_service.my_tag_line
                    else sync_service.my_game_name
                ),
                "platform": acct["platform"] if acct else settings.riot_platform,
                "region": acct["region"] if acct else settings.riot_region,
            },
            "accounts": sync_service.list_accounts(),
            "stats": stats,
            "sync": sync_service.get_status(target_puuid or None),
            "ddragon_version": ddragon.version,
            "has_api_key": bool(riot.api_key),
            "live_cooldown_seconds": settings.live_check_cooldown_sec,
        }

    @app.get("/api/live")
    async def live_game(
        puuid: str | None = Query(default=None),
        sync: bool = Query(default=True),
    ) -> dict[str, Any]:
        return await sync_service.get_live_game(puuid=puuid, include_incremental_sync=sync)

    @app.get("/api/live/preview")
    async def live_preview(
        puuid: str | None = Query(default=None),
        match_id: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return await sync_service.preview_lobby_from_match(puuid=puuid, match_id=match_id)

    @app.get("/api/encounters")
    async def list_encounters(
        puuid: str | None = Query(default=None),
        search: str = Query(default=""),
        relation: str = Query(default="all"),
        min_games: int = Query(default=2, ge=1, le=100),
        nick_changed: bool = Query(default=False),
        queue: str = Query(default="all"),
        sort: str = Query(default="games_desc"),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        acct = sync_service.resolve_account(puuid)
        target_puuid = acct["puuid"] if acct else ""
        if not target_puuid:
            return {"total": 0, "limit": limit, "offset": offset, "items": []}

        data = await asyncio.to_thread(
            db.get_all_time_encounters,
            target_puuid,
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
                {**ddragon.by_name(name), "count": cnt}
                for name, cnt in zip(
                    item.get("top_champions", []), item.get("top_champions_counts", [])
                )
            ]
        return data

    @app.get("/api/encounters/{player_puuid}")
    async def encounter_detail(
        player_puuid: str,
        account_puuid: str | None = Query(default=None),
    ) -> dict[str, Any]:
        acct = sync_service.resolve_account(account_puuid)
        target_puuid = acct["puuid"] if acct else ""
        if not target_puuid:
            raise HTTPException(status_code=404, detail="Hesap henüz yapılandırılmadı.")
        detail = await asyncio.to_thread(db.get_player_detail, player_puuid, target_puuid)
        if not detail:
            raise HTTPException(status_code=404, detail="Oyuncu kaydı bulunamadı.")
        detail["matches"] = sync_service._enrich_match_history_items(detail["matches"])
        return detail

    @app.get("/api/matches/recent")
    async def recent_matches(
        puuid: str | None = Query(default=None),
        limit: int = Query(default=10, ge=1, le=50),
    ) -> dict[str, Any]:
        acct = sync_service.resolve_account(puuid)
        target_puuid = acct["puuid"] if acct else ""
        if not target_puuid:
            return {"items": []}
        rows = await asyncio.to_thread(db.get_recent_matches, target_puuid, limit)
        for r in rows:
            ci = ddragon.by_id(r["my_champion_id"], r["my_champion_name"])
            r["my_champion_display"] = ci["name"]
            r["my_champion_icon"] = ci["icon_url"]
        return {"items": rows}

    @app.get("/api/matches/{match_id}")
    async def match_scoreboard(
        match_id: str,
        account_puuid: str | None = Query(default=None),
        focus_puuid: str | None = Query(default=None),
    ) -> dict[str, Any]:
        scoreboard = await sync_service.get_match_scoreboard(
            match_id,
            account_puuid=account_puuid,
            focus_puuid=focus_puuid,
        )
        if not scoreboard:
            raise HTTPException(status_code=404, detail="Maç kaydı veritabanında bulunamadı.")
        return scoreboard

    @app.get("/api/sync/status")
    async def sync_status(puuid: str | None = Query(default=None)) -> dict[str, Any]:
        return {
            **sync_service.get_status(puuid),
            "any_running": sync_service.any_sync_running(),
            "accounts": sync_service.list_accounts(),
        }

    @app.post("/api/sync/backfill")
    async def trigger_backfill(puuid: str | None = Query(default=None)) -> dict[str, Any]:
        started = sync_service.start_backfill_background(puuid=puuid, force_identity_refresh=True)
        return {
            "started": started,
            "sync": sync_service.get_status(puuid),
            "accounts": sync_service.list_accounts(),
        }

    @app.post("/api/sync/incremental")
    async def trigger_incremental(puuid: str | None = Query(default=None)) -> dict[str, Any]:
        result = await sync_service.run_incremental_sync(puuid=puuid)
        return {**result, "sync": sync_service.get_status(puuid)}

    @app.get("/api/settings")
    async def get_settings_info() -> dict[str, Any]:
        primary = sync_service.resolve_account()
        return {
            "has_api_key": bool(riot.api_key),
            "masked_api_key": mask_api_key(riot.api_key),
            "game_name": primary["game_name"] if primary else sync_service.my_game_name,
            "tag_line": primary["tag_line"] if primary else sync_service.my_tag_line,
            "platform": primary["platform"] if primary else settings.riot_platform,
            "region": primary["region"] if primary else settings.riot_region,
            "puuid": primary["puuid"] if primary else sync_service.my_puuid,
            "rate_delay": settings.riot_rate_delay,
            "live_cooldown_seconds": settings.live_check_cooldown_sec,
            "sync_state": sync_service.get_status()["state"],
            "platforms": sorted(PLATFORM_TO_REGION.keys()),
        }

    @app.post("/api/settings/api-key")
    async def update_api_key(payload: ApiKeyUpdatePayload) -> dict[str, Any]:
        new_key = payload.api_key.strip()
        primary = sync_service.resolve_account()
        game_name = (payload.game_name or (primary["game_name"] if primary else settings.riot_game_name)).strip()
        tag_line = (payload.tag_line or (primary["tag_line"] if primary else settings.riot_tag_line)).strip()
        platform = (payload.platform or (primary["platform"] if primary else settings.riot_platform)).strip().lower()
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
        sync_service._save_account_identity(acc, platform, region)
        sync_service.clear_live_cache()
        sync_service.reset_key_error_states()

        started = sync_service.start_backfill_background()
        return {
            "ok": True,
            "masked_api_key": mask_api_key(new_key),
            "riot_id": f"{acc.get('gameName') or game_name}#{acc.get('tagLine') or tag_line}",
            "platform": platform,
            "region": region,
            "backfill_started": started,
        }

    return app


app = create_app()
