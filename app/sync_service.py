"""Background backfill, incremental sync, live lobby scanning, and preview enrichment."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.config import Settings
from app.constants import get_queue_label
from app.database import Database
from app.ddragon import DDragonCache
from app.riot_client import RiotApiClient, RiotApiError, RiotApiKeyExpiredError

logger = logging.getLogger(__name__)


class SyncService:
    """Coordinates Riot API sync operations, live game enrichment, and progress tracking."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        riot: RiotApiClient,
        ddragon: DDragonCache,
    ) -> None:
        self.settings = settings
        self.db = db
        self.riot = riot
        self.ddragon = ddragon

        self._sync_lock = asyncio.Lock()
        self._backfill_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

        self.my_puuid: str = settings.riot_puuid or (db.get_setting("my_puuid") or "")
        self.my_game_name: str = db.get_setting("my_game_name") or settings.riot_game_name
        self.my_tag_line: str = db.get_setting("my_tag_line") or settings.riot_tag_line

        self._status: dict[str, Any] = {
            "state": "idle",  # idle | discovering | backfilling | incremental | completed | api_key_expired | error | unconfigured
            "phase_label": "Hazır",
            "total_discovered": 0,
            "already_stored": 0,
            "fetched_this_run": 0,
            "remaining": 0,
            "total_in_db": 0,
            "progress_pct": 0.0,
            "eta_seconds": None,
            "rate_limit_wait_sec": 0,
            "oldest_match_at": None,
            "newest_match_at": None,
            "last_error": None,
            "last_sync_at": None,
            "last_incremental_added": 0,
            "started_at": None,
            "finished_at": None,
        }

        self.riot._on_rate_limit = self._handle_rate_limit_notice

    def _handle_rate_limit_notice(self, wait_seconds: int) -> None:
        self._status["rate_limit_wait_sec"] = int(wait_seconds)
        self._status["phase_label"] = f"Rate limit bekleniyor ({wait_seconds} sn)..."

    def get_status(self) -> dict[str, Any]:
        stats = self.db.get_overview_stats(self.my_puuid) if self.my_puuid else {}
        return {
            **self._status,
            "total_in_db": stats.get("total_matches", 0),
            "oldest_match_at": stats.get("oldest_match_at"),
            "newest_match_at": stats.get("newest_match_at"),
            "my_puuid": self.my_puuid,
            "my_riot_id": f"{self.my_game_name}#{self.my_tag_line}" if self.my_tag_line else self.my_game_name,
            "platform": self.settings.riot_platform,
            "region": self.settings.riot_region,
            "is_running": self._sync_lock.locked(),
        }

    def is_running(self) -> bool:
        return self._sync_lock.locked()

    async def ensure_identity(self, *, force_refresh: bool = False) -> str:
        """Resolve and cache the tracked player's PUUID and latest Riot ID."""
        if not self.riot.api_key:
            self._status["state"] = "unconfigured"
            self._status["phase_label"] = "Riot API Key tanımlı değil"
            raise RiotApiKeyExpiredError("Riot API Key tanımlı değil.", status_code=401)

        if self.my_puuid and not force_refresh:
            try:
                acc = await self.riot.get_account_by_puuid(
                    self.my_puuid, self.settings.riot_region, priority=True
                )
                self._save_identity(acc)
            except RiotApiKeyExpiredError:
                self._mark_key_expired("Riot API anahtarı geçersiz veya süresi dolmuş.")
                raise
            except RiotApiError as exc:
                logger.warning("Could not refresh identity via PUUID (%s); keeping cached %s", exc, self.my_puuid)
            return self.my_puuid

        try:
            acc = await self.riot.get_account_by_riot_id(
                self.settings.riot_game_name,
                self.settings.riot_tag_line,
                self.settings.riot_region,
                priority=True,
            )
            self._save_identity(acc)
            return self.my_puuid
        except RiotApiKeyExpiredError:
            self._mark_key_expired("Riot API anahtarı geçersiz veya süresi dolmuş.")
            raise

    def _save_identity(self, acc: dict[str, Any]) -> None:
        self.my_puuid = str(acc["puuid"])
        self.my_game_name = str(acc.get("gameName") or self.settings.riot_game_name)
        self.my_tag_line = str(acc.get("tagLine") or self.settings.riot_tag_line)
        self.settings.riot_puuid = self.my_puuid
        self.settings.riot_game_name = self.my_game_name
        self.settings.riot_tag_line = self.my_tag_line
        self.db.set_setting("my_puuid", self.my_puuid)
        self.db.set_setting("my_game_name", self.my_game_name)
        self.db.set_setting("my_tag_line", self.my_tag_line)

    def _mark_key_expired(self, message: str) -> None:
        self._status["state"] = "api_key_expired"
        self._status["phase_label"] = "API Key süresi dolmuş veya geçersiz"
        self._status["last_error"] = message
        self._status["rate_limit_wait_sec"] = 0

    def start_backfill_background(self) -> bool:
        """Start full backfill as a background task if one is not already active."""
        if self._backfill_task and not self._backfill_task.done():
            return False
        if self._sync_lock.locked():
            return False
        self._stop_event.clear()
        self._backfill_task = asyncio.create_task(self.run_backfill(), name="lol-backfill")
        return True

    async def stop_background_tasks(self) -> None:
        self._stop_event.set()
        if self._backfill_task and not self._backfill_task.done():
            self._backfill_task.cancel()
            try:
                await self._backfill_task
            except asyncio.CancelledError:
                pass

    async def discover_all_match_ids(self, max_total: int = 5000) -> list[str]:
        """Paginate Match-v5 IDs past Riot's start=1000 cap using endTime cursor rollover."""
        discovered: list[str] = []
        seen: set[str] = set()
        end_time: int | None = None
        start = 0

        while len(discovered) < max_total and not self._stop_event.is_set():
            ids = await self.riot.get_match_ids(
                self.my_puuid,
                self.settings.riot_region,
                start=start,
                count=100,
                end_time=end_time,
                priority=False,
            )
            self._status["rate_limit_wait_sec"] = 0
            if not ids:
                break

            new_in_page = 0
            for mid in ids:
                if mid not in seen:
                    seen.add(mid)
                    discovered.append(mid)
                    new_in_page += 1

            self._status["total_discovered"] = len(discovered)
            self._status["phase_label"] = f"Maç ID'leri taranıyor... ({len(discovered)} bulundu)"

            if len(ids) < 100 or new_in_page == 0:
                break

            start += 100
            # Riot Match-v5 only allows start up to 900/1000; roll over using oldest match's timestamp.
            if start >= 1000:
                oldest_id = discovered[-1]
                oldest_match = await self.riot.get_match(oldest_id, self.settings.riot_region, priority=False)
                await asyncio.to_thread(self.db.save_match, oldest_match, self.my_puuid)
                creation_ms = int((oldest_match.get("info") or {}).get("gameCreation") or 0)
                if creation_ms <= 0:
                    break
                end_time = (creation_ms // 1000) - 1
                start = 0

        return discovered

    async def run_backfill(self) -> dict[str, Any]:
        """Discover and fetch every reachable historical match for the tracked player."""
        if self._sync_lock.locked():
            return {"status": "already_running"}

        async with self._sync_lock:
            now_ms = int(time.time() * 1000)
            self._status.update(
                {
                    "state": "discovering",
                    "phase_label": "Maç geçmişi taranıyor...",
                    "fetched_this_run": 0,
                    "remaining": 0,
                    "progress_pct": 0.0,
                    "eta_seconds": None,
                    "rate_limit_wait_sec": 0,
                    "last_error": None,
                    "started_at": now_ms,
                    "finished_at": None,
                }
            )
            try:
                await self.ensure_identity()
                discovered = await self.discover_all_match_ids()
                stored_ids = await asyncio.to_thread(self.db.get_stored_match_ids)
                missing = [mid for mid in discovered if mid not in stored_ids]

                total_disc = len(discovered)
                already = total_disc - len(missing)
                self._status.update(
                    {
                        "state": "backfilling" if missing else "completed",
                        "total_discovered": total_disc,
                        "already_stored": already,
                        "remaining": len(missing),
                        "progress_pct": round((already / total_disc) * 100, 1) if total_disc else 100.0,
                        "phase_label": (
                            f"Maçlar indiriliyor... ({already}/{total_disc})"
                            if missing
                            else "Tüm maçlar güncel"
                        ),
                    }
                )

                t_start = time.monotonic()
                fetched = 0
                for idx, match_id in enumerate(missing, start=1):
                    if self._stop_event.is_set():
                        break
                    try:
                        match_json = await self.riot.get_match(
                            match_id, self.settings.riot_region, priority=False
                        )
                    except RiotApiKeyExpiredError:
                        self._mark_key_expired("Backfill sırasında API Key süresi doldu.")
                        return {"status": "api_key_expired", "fetched": fetched}
                    except RiotApiError as exc:
                        if exc.status_code == 404:
                            logger.warning("Skipping missing match %s (404)", match_id)
                            continue
                        logger.warning("Error fetching match %s: %s", match_id, exc)
                        self._status["last_error"] = str(exc)
                        continue

                    self._status["rate_limit_wait_sec"] = 0
                    saved = await asyncio.to_thread(self.db.save_match, match_json, self.my_puuid)
                    if saved:
                        fetched += 1

                    done_count = already + idx
                    rem = max(0, len(missing) - idx)
                    elapsed = max(0.1, time.monotonic() - t_start)
                    avg_per_match = elapsed / idx
                    eta = int(rem * avg_per_match) if rem > 0 else 0
                    pct = round((done_count / total_disc) * 100, 1) if total_disc else 100.0

                    self._status.update(
                        {
                            "fetched_this_run": fetched,
                            "remaining": rem,
                            "progress_pct": pct,
                            "eta_seconds": eta,
                            "phase_label": f"Maçlar indiriliyor... ({done_count}/{total_disc})",
                        }
                    )

                # Phase 3: refresh latest Riot IDs for repeat players (2+) via Account-v1
                renamed_count = await self.refresh_repeat_player_identities()

                finish_ms = int(time.time() * 1000)
                phase_summary = f"Tamamlandı ({total_disc} maç tarandı, +{fetched} yeni"
                if renamed_count:
                    phase_summary += f", {renamed_count} nick güncellendi"
                phase_summary += ")"

                self._status.update(
                    {
                        "state": "completed",
                        "phase_label": phase_summary,
                        "remaining": 0,
                        "progress_pct": 100.0 if not self._stop_event.is_set() else self._status["progress_pct"],
                        "eta_seconds": 0,
                        "rate_limit_wait_sec": 0,
                        "last_sync_at": finish_ms,
                        "finished_at": finish_ms,
                    }
                )
                return {
                    "status": "completed",
                    "discovered": total_disc,
                    "fetched": fetched,
                    "renamed_repeat_players": renamed_count,
                }
            except RiotApiKeyExpiredError as exc:
                self._mark_key_expired(str(exc))
                return {"status": "api_key_expired", "error": str(exc)}
            except asyncio.CancelledError:
                self._status["state"] = "idle"
                self._status["phase_label"] = "Durduruldu"
                raise
            except Exception as exc:
                logger.exception("Backfill failed")
                self._status["state"] = "error"
                self._status["phase_label"] = f"Hata: {exc}"
                self._status["last_error"] = str(exc)
                return {"status": "error", "error": str(exc)}

    async def refresh_repeat_player_identities(self) -> int:
        """Query Account-v1 by PUUID for all repeat (2+) players to catch post-match Riot ID changes."""
        if not self.my_puuid or self._stop_event.is_set():
            return 0
        repeat_data = await asyncio.to_thread(
            self.db.get_all_time_encounters,
            self.my_puuid,
            min_games=2,
            limit=500,
        )
        items = repeat_data.get("items") or []
        if not items:
            return 0

        renamed = 0
        total = len(items)
        now_ms = int(time.time() * 1000)

        for idx, item in enumerate(items, start=1):
            if self._stop_event.is_set():
                break
            puuid = str(item["puuid"])
            cur_id = str(item["current_riot_id"])
            self._status["phase_label"] = f"Tekrar eden oyuncuların güncel nickleri kontrol ediliyor... ({idx}/{total})"
            try:
                acc = await self.riot.get_account_by_puuid(
                    puuid, self.settings.riot_region, priority=False
                )
            except RiotApiKeyExpiredError:
                self._mark_key_expired("Nick güncellemesi sırasında API Key süresi doldu.")
                break
            except RiotApiError as exc:
                logger.warning("Skipping identity refresh for %s: %s", puuid[:12], exc)
                continue

            game_name = str(acc.get("gameName") or "").strip()
            tag_line = str(acc.get("tagLine") or "").strip()
            if not game_name:
                continue
            live_id = f"{game_name}#{tag_line}" if tag_line else game_name
            if live_id.casefold() != cur_id.casefold():
                await asyncio.to_thread(self.db.observe_live_player_alias, puuid, live_id, now_ms)
                logger.info("Updated renamed repeat player: %s -> %s", cur_id, live_id)
                renamed += 1

        return renamed

    async def run_incremental_sync(self) -> dict[str, Any]:
        """Fetch only newest matches not yet stored in SQLite."""
        if self._sync_lock.locked():
            return {"status": "busy", "added_matches": 0, "message": "Arka plan backfill devam ediyor"}

        async with self._sync_lock:
            prev_state = self._status["state"]
            self._status["state"] = "incremental"
            self._status["phase_label"] = "Yeni maçlar kontrol ediliyor..."
            try:
                await self.ensure_identity()
                stored_ids = await asyncio.to_thread(self.db.get_stored_match_ids)
                new_ids: list[str] = []
                start = 0

                while start <= 200:
                    ids = await self.riot.get_match_ids(
                        self.my_puuid,
                        self.settings.riot_region,
                        start=start,
                        count=20,
                        priority=True,
                    )
                    if not ids:
                        break
                    hit_existing = False
                    for mid in ids:
                        if mid in stored_ids:
                            hit_existing = True
                            break
                        new_ids.append(mid)
                    if hit_existing or len(ids) < 20:
                        break
                    start += 20

                added = 0
                for mid in new_ids:
                    match_json = await self.riot.get_match(mid, self.settings.riot_region, priority=False)
                    if await asyncio.to_thread(self.db.save_match, match_json, self.my_puuid):
                        added += 1

                now_ms = int(time.time() * 1000)
                self._status.update(
                    {
                        "state": "completed" if prev_state in ("completed", "idle", "incremental") else prev_state,
                        "phase_label": f"+{added} yeni maç eklendi" if added else "Arşiv güncel",
                        "last_sync_at": now_ms,
                        "last_incremental_added": added,
                        "rate_limit_wait_sec": 0,
                        "last_error": None,
                    }
                )
                return {
                    "status": "ok",
                    "added_matches": added,
                    "checked_new_ids": len(new_ids),
                    "latest_match_id": new_ids[0] if new_ids else None,
                }
            except RiotApiKeyExpiredError as exc:
                self._mark_key_expired(str(exc))
                return {"status": "api_key_expired", "added_matches": 0, "error": str(exc)}
            except RiotApiError as exc:
                self._status["state"] = "error"
                self._status["last_error"] = str(exc)
                return {"status": "error", "added_matches": 0, "error": str(exc)}

    def _enrich_match_history_items(self, matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
        enriched: list[dict[str, Any]] = []
        for m in matches:
            their_champ = self.ddragon.by_id(m.get("their_champion_id"), m.get("their_champion_name"))
            my_champ = self.ddragon.by_id(m.get("my_champion_id"), m.get("my_champion_name"))
            enriched.append(
                {
                    **m,
                    "their_champion_display": their_champ["name"],
                    "their_champion_icon": their_champ["icon_url"],
                    "my_champion_display": my_champ["name"],
                    "my_champion_icon": my_champ["icon_url"],
                }
            )
        return enriched

    def _build_lobby_response(
        self,
        *,
        game_id: str | int,
        queue_id: int,
        game_start_time: int,
        game_length: int,
        game_mode: str,
        raw_participants: list[dict[str, Any]],
        is_preview: bool = False,
        exclude_match_id: str | None = None,
        preview_match_creation: int | None = None,
        preview_match_result: bool | None = None,
    ) -> dict[str, Any]:
        puuids = [str(p.get("puuid") or "") for p in raw_participants if p.get("puuid")]
        history_map = self.db.get_player_history_for_puuids(
            puuids,
            my_puuid=self.my_puuid,
            exclude_match_id=exclude_match_id,
        )

        blue_team: list[dict[str, Any]] = []
        red_team: list[dict[str, Any]] = []
        recognized: list[dict[str, Any]] = []
        now_ms = int(time.time() * 1000)

        for p in raw_participants:
            puuid = str(p.get("puuid") or "")
            is_bot = bool(p.get("bot")) or puuid == "BOT" or puuid.startswith("BOT_")
            team_id = int(p.get("teamId") or 100)
            riot_id = str(p.get("riotId") or "").strip()
            if not riot_id:
                gn = str(p.get("riotIdGameName") or p.get("summonerName") or ("Bot" if is_bot else "Gizli Oyuncu"))
                tl = str(p.get("riotIdTagline") or "")
                riot_id = f"{gn}#{tl}" if tl else gn

            if not is_preview and not is_bot and puuid and puuid != self.my_puuid:
                self.db.observe_live_player_alias(puuid, riot_id, now_ms=now_ms)

            champ_id = int(p.get("championId") or 0)
            champ_name_raw = str(p.get("championName") or "")
            champ_info = self.ddragon.by_id(champ_id, champ_name_raw)
            is_me = (not is_bot and puuid == self.my_puuid)

            hist = history_map.get(puuid) if (not is_me and not is_bot) else None
            enriched_hist = None
            if hist:
                enriched_hist = {
                    **hist,
                    "matches": self._enrich_match_history_items(hist["matches"]),
                }

            entry: dict[str, Any] = {
                "puuid": puuid,
                "riot_id": riot_id,
                "team_id": team_id,
                "team_label": "Mavi Takım" if team_id == 100 else "Kırmızı Takım",
                "champion_id": champ_id,
                "champion_name": champ_info["name"],
                "champion_icon": champ_info["icon_url"],
                "is_me": is_me,
                "is_bot": is_bot,
                "is_recognized": hist is not None,
                "encounter": enriched_hist,
            }

            if hist:
                recognized.append(entry)

            if team_id == 100:
                blue_team.append(entry)
            else:
                red_team.append(entry)

        # Put tracked player at top of their team, recognized players next.
        sort_key = lambda x: (0 if x["is_me"] else 1, 0 if x["is_recognized"] else 1, -(x["encounter"]["encounter_count"] if x["encounter"] else 0))
        blue_team.sort(key=sort_key)
        red_team.sort(key=sort_key)
        recognized.sort(key=lambda x: (x["encounter"]["encounter_count"], x["encounter"]["my_wins"]), reverse=True)

        return {
            "in_game": True,
            "is_preview": is_preview,
            "game_id": str(game_id),
            "queue_id": queue_id,
            "queue_label": get_queue_label(queue_id),
            "game_mode": game_mode,
            "game_start_time": game_start_time,
            "game_length": game_length,
            "preview_match_creation": preview_match_creation,
            "preview_match_result": preview_match_result,
            "recognized_count": len(recognized),
            "recognized_players": recognized,
            "blue_team": blue_team,
            "red_team": red_team,
            "checked_at": now_ms,
        }

    async def get_live_game(self, *, include_incremental_sync: bool = True) -> dict[str, Any]:
        """Check Spectator-v5 for an active game; if idle, optionally run incremental sync."""
        now_ms = int(time.time() * 1000)
        try:
            await self.ensure_identity()
            game = await self.riot.get_active_game(
                self.my_puuid, self.settings.riot_platform, priority=True
            )
        except RiotApiKeyExpiredError as exc:
            self._mark_key_expired(str(exc))
            return {
                "in_game": False,
                "error": "api_key_expired",
                "message": "Riot API anahtarı geçersiz veya süresi dolmuş. Lütfen anahtarı güncelleyin.",
                "checked_at": now_ms,
            }
        except RiotApiError as exc:
            return {
                "in_game": False,
                "error": "api_error",
                "message": str(exc),
                "checked_at": now_ms,
            }

        if game is None:
            sync_result = None
            if include_incremental_sync and not self._sync_lock.locked():
                sync_result = await self.run_incremental_sync()
            recent = await asyncio.to_thread(self.db.get_recent_matches, self.my_puuid, 5)
            for r in recent:
                ci = self.ddragon.by_id(r["my_champion_id"], r["my_champion_name"])
                r["my_champion_display"] = ci["name"]
                r["my_champion_icon"] = ci["icon_url"]
            return {
                "in_game": False,
                "is_preview": False,
                "message": "Şu an aktif maç bulunamadı",
                "incremental_sync": sync_result,
                "recent_matches": recent,
                "checked_at": now_ms,
            }

        return self._build_lobby_response(
            game_id=game.get("gameId", ""),
            queue_id=int(game.get("gameQueueConfigId") or 0),
            game_start_time=int(game.get("gameStartTime") or 0),
            game_length=int(game.get("gameLength") or 0),
            game_mode=str(game.get("gameMode") or ""),
            raw_participants=list(game.get("participants") or []),
            is_preview=False,
        )

    async def preview_lobby_from_match(self, match_id: str | None = None) -> dict[str, Any]:
        """Simulate the Live Game Scanner UI using an archived match, excluding itself from history."""
        if not self.my_puuid:
            return {"in_game": False, "is_preview": True, "message": "Henüz takip edilen hesap yok."}
        bundle = await asyncio.to_thread(self.db.get_match_with_participants, match_id, self.my_puuid)
        if not bundle:
            return {"in_game": False, "is_preview": True, "message": "Önizleme için arşivlenmiş maç bulunamadı."}

        match = bundle["match"]
        participants = bundle["participants"]
        raw_parts = [
            {
                "puuid": p["puuid"],
                "riotId": p["riot_id"],
                "teamId": p["team_id"],
                "championId": p["champion_id"],
                "championName": p["champion_name"],
                "bot": bool(p["is_bot"]),
            }
            for p in participants
        ]

        return self._build_lobby_response(
            game_id=match["match_id"],
            queue_id=int(match["queue_id"]),
            game_start_time=int(match["game_creation"]),
            game_length=int(match["game_duration"]),
            game_mode=str(match["game_mode"] or ""),
            raw_participants=raw_parts,
            is_preview=True,
            exclude_match_id=str(match["match_id"]),
            preview_match_creation=int(match["game_creation"]),
            preview_match_result=bool(match["my_win"]),
        )
