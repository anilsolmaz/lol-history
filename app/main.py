"""FastAPI application serving the LoL Encounter & Live Lobby Tracker API and UI."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import os
import time as _time
import hmac as _hmac
_lol_failed_by_ip: dict[str, list[float]] = {}
from fastapi import FastAPI, HTTPException, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.auth import AUTH_COOKIE_NAME, create_auth_token, get_admin_password, get_admin_user, get_current_admin
from app.config import PROJECT_ROOT, Settings, load_settings
from app.constants import PLATFORM_TO_REGION, get_region_for_platform
from app.database import Database
from app.ddragon import DDragonCache
from app.riot_client import RiotApiClient, RiotApiError, RiotApiKeyExpiredError, RiotNotFoundError
from app.lobby_analysis import LobbyAnalyzer
from app.sync_service import SyncService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("lol-history")

STATIC_DIR: Path = PROJECT_ROOT / "static"
ASSET_VERSION = "20261231v3"
NO_CACHE_HTML_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
    "Vary": "Cookie",
}


class LoginPayload(BaseModel):
    username: str = Field(..., min_length=1, max_length=128)
    password: str = Field(..., min_length=1, max_length=256)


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
    require_auth: bool | None = None,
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
    lobby_analyzer = LobbyAnalyzer(riot, ddragon, db=db)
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
        title="LoL Encounter & Live Lobby Tracker",
        version="1.1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.db = db
    app.state.riot = riot
    app.state.ddragon = ddragon
    app.state.sync = sync_service

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["https://lolhistory.anilsolmaz.com", "https://anilsolmaz.com"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    auth_enforced = (not bool(os.environ.get("PYTEST_CURRENT_TEST"))) if require_auth is None else require_auth

    @app.middleware("http")
    async def sso_auth_guard(request: Request, call_next):
        if not auth_enforced:
            return await call_next(request)
        path = request.url.path
        if (
            path in ("/", "/api/health")
            or path.startswith("/static/")
            or path.startswith("/api/auth/")
        ):
            return await call_next(request)
        if path.startswith("/api/"):
            if not get_current_admin(request):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Unauthorized. Operator SSO sign-in required."},
                )
        return await call_next(request)

    @app.get("/api/auth/status")
    async def auth_status(request: Request) -> dict[str, Any]:
        admin = get_current_admin(request)
        if not admin:
            return {"authenticated": False, "role": "guest"}
        return {"authenticated": True, "user": admin}

    @app.post("/api/auth/login")
    async def auth_login(payload: LoginPayload, request: Request, response: Response) -> dict[str, Any]:
        ip = (
            request.headers.get("cf-connecting-ip")
            or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
            or (request.client.host if request.client else "unknown")
        )
        now = _time.time()
        hits = [t for t in _lol_failed_by_ip.get(ip, []) if now - t < 900]
        _lol_failed_by_ip[ip] = hits
        if len(hits) >= 5:
            raise HTTPException(status_code=429, detail="Too many failed attempts. Try again in 15 minutes.")
        admin_user = get_admin_user()
        admin_pass = get_admin_password()
        if not admin_user or not admin_pass:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Authentication service is not configured.")
        u = payload.username.strip()
        pw = payload.password.strip()
        if _hmac.compare_digest(u, admin_user) and _hmac.compare_digest(pw, admin_pass):
            _lol_failed_by_ip.pop(ip, None)
            token = create_auth_token({"username": admin_user, "role": "admin"})
            host = request.headers.get("host", "").lower()
            is_prod = "anilsolmaz.com" in host
            response.set_cookie(
                key=AUTH_COOKIE_NAME,
                value=token,
                max_age=30 * 24 * 60 * 60,
                path="/",
                domain=".anilsolmaz.com" if is_prod else None,
                secure=is_prod,
                httponly=True,
                samesite="lax",
            )
            return {
                "success": True,
                "user": {"username": admin_user, "role": "admin"},
            }
        _lol_failed_by_ip.setdefault(ip, []).append(_time.time())
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password.",
        )

    @app.post("/api/auth/logout")
    async def auth_logout(request: Request, response: Response) -> dict[str, Any]:
        host = request.headers.get("host", "").lower()
        is_prod = "anilsolmaz.com" in host
        response.delete_cookie(
            key=AUTH_COOKIE_NAME,
            path="/",
            domain=".anilsolmaz.com" if is_prod else None,
            secure=is_prod,
            httponly=True,
            samesite="lax",
        )
        response.delete_cookie(key=AUTH_COOKIE_NAME, path="/")
        return {"success": True}

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def serve_index(request: Request) -> FileResponse:
        if not auth_enforced or get_current_admin(request):
            return FileResponse(STATIC_DIR / "index.html", headers=NO_CACHE_HTML_HEADERS)
        guest_file = STATIC_DIR / "guest.html"
        if guest_file.exists():
            return FileResponse(guest_file, headers=NO_CACHE_HTML_HEADERS)
        return FileResponse(STATIC_DIR / "index.html", headers=NO_CACHE_HTML_HEADERS)

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "db_journal_mode": db.get_journal_mode(),
            "ddragon_version": ddragon.version,
            "asset_version": ASSET_VERSION,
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
                detail="Please enter a valid Game Name and #Tagline (e.g. JitanX#TR1).",
            )
        if platform not in PLATFORM_TO_REGION:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported server/platform: {platform}",
            )

        try:
            res = await sync_service.add_account(gn, tl, platform)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RiotApiKeyExpiredError as exc:
            raise HTTPException(
                status_code=400,
                detail="Riot API key is invalid or not configured. Check server configuration.",
            ) from exc
        except RiotNotFoundError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Account {gn}#{tl} ({get_region_for_platform(platform)}) not found. Check Riot ID and server.",
            ) from exc
        except RiotApiError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Riot API verification error: {exc}",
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
            raise HTTPException(status_code=404, detail="Account tab not found.")
        if len(accounts) <= 1:
            raise HTTPException(
                status_code=400,
                detail="At least one account must remain open. Add another account before closing this tab.",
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
            "asset_version": ASSET_VERSION,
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

    @app.post("/api/live/analysis")
    async def start_lobby_analysis(
        puuid: str | None = Query(default=None),
        preview: bool = Query(default=False),
    ) -> dict[str, Any]:
        acct = sync_service.resolve_account(puuid)
        if acct is None and puuid:
            acct = sync_service.resolve_account(None)
        key = acct["puuid"] if acct else sync_service.my_puuid
        cached = sync_service._live_cache.get(key) if key else None
        lobby = sync_service._preview_cache.get(key) if preview else (cached[1] if cached else None)
        if not lobby or not lobby.get("in_game"):
            raise HTTPException(status_code=409, detail="No active lobby found; check the lobby first.")
        platform = acct["platform"] if acct else settings.riot_platform
        return lobby_analyzer.start(lobby, platform)

    @app.get("/api/live/analysis/{job_id}")
    async def get_lobby_analysis(job_id: str) -> dict[str, Any]:
        job = lobby_analyzer.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Analysis job not found.")
        return job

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
            raise HTTPException(status_code=404, detail="Account is not configured yet.")
        detail = await asyncio.to_thread(db.get_player_detail, player_puuid, target_puuid)
        if not detail:
            raise HTTPException(status_code=404, detail="Player record not found.")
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
            raise HTTPException(status_code=404, detail="Match record not found in database.")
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

    return app


app = create_app()
