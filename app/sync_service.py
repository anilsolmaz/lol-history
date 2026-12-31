"""Multi-account background backfill queue, diff-only sync, live lobby scanning, and cooldown cache."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.config import Settings
from app.constants import PLATFORM_TO_REGION, get_queue_label, get_region_for_platform
from app.database import Database
from app.ddragon import DDragonCache
from app.riot_client import RiotApiClient, RiotApiError, RiotApiKeyExpiredError
from app.roles import infer_team_roles, normalize_role
from app.scoring import get_role_sort_key

logger = logging.getLogger(__name__)


def _default_status() -> dict[str, Any]:
    return {
        "state": "idle",  # idle | queued | discovering | backfilling | incremental | completed | api_key_expired | error | unconfigured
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


class SyncService:
    """Coordinates multi-account Riot API sync operations, live game cooldown caching, and enrichment."""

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
        self._queue_task: asyncio.Task[None] | None = None
        self._backfill_queue: list[str] = []
        self._active_sync_puuid: str | None = None
        self._cancelled_puuids: set[str] = set()
        self._stop_event = asyncio.Event()

        self._statuses: dict[str, dict[str, Any]] = {}
        self._live_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._preview_cache: dict[str, dict[str, Any]] = {}

        self.my_puuid: str = settings.riot_puuid or (db.get_setting("my_puuid") or "")
        self.my_game_name: str = db.get_setting("my_game_name") or settings.riot_game_name
        self.my_tag_line: str = db.get_setting("my_tag_line") or settings.riot_tag_line

        # Auto-seed tracked_accounts from existing .env / app_settings on first upgrade
        existing = self.db.list_tracked_accounts()
        if not existing and self.my_puuid:
            self.db.upsert_tracked_account(
                puuid=self.my_puuid,
                game_name=self.my_game_name,
                tag_line=self.my_tag_line,
                platform=settings.riot_platform,
                region=settings.riot_region,
            )
        elif existing:
            primary = existing[0]
            self.my_puuid = primary["puuid"]
            self.my_game_name = primary["game_name"]
            self.my_tag_line = primary["tag_line"]

        self.riot._on_rate_limit = self._handle_rate_limit_notice

    def _status_for(self, puuid: str) -> dict[str, Any]:
        if puuid not in self._statuses:
            self._statuses[puuid] = _default_status()
        return self._statuses[puuid]

    def _handle_rate_limit_notice(self, wait_seconds: int) -> None:
        target = self._active_sync_puuid or self.my_puuid
        if target:
            st = self._status_for(target)
            st["rate_limit_wait_sec"] = int(wait_seconds)
            st["phase_label"] = f"Rate limit bekleniyor ({wait_seconds} sn)..."

    def clear_live_cache(self, puuid: str | None = None) -> None:
        """Clear cached Spectator-v5 responses for one account or all accounts."""
        if puuid:
            self._live_cache.pop(puuid, None)
        else:
            self._live_cache.clear()

    def resolve_account(self, puuid: str | None = None) -> dict[str, Any] | None:
        """Resolve requested tracked account, or fall back to primary account."""
        if puuid:
            acct = self.db.get_tracked_account(puuid)
            if acct:
                return acct
            if puuid == self.my_puuid and self.my_puuid:
                return {
                    "puuid": self.my_puuid,
                    "game_name": self.my_game_name,
                    "tag_line": self.my_tag_line,
                    "riot_id": f"{self.my_game_name}#{self.my_tag_line}" if self.my_tag_line else self.my_game_name,
                    "platform": self.settings.riot_platform,
                    "region": self.settings.riot_region,
                    "sort_order": 0,
                    "added_at": 0,
                    "last_sync_at": None,
                    "backfill_completed": False,
                    "match_count": 0,
                }
            return None

        accounts = self.db.list_tracked_accounts()
        if accounts:
            return accounts[0]
        if self.my_puuid:
            return {
                "puuid": self.my_puuid,
                "game_name": self.my_game_name,
                "tag_line": self.my_tag_line,
                "riot_id": f"{self.my_game_name}#{self.my_tag_line}" if self.my_tag_line else self.my_game_name,
                "platform": self.settings.riot_platform,
                "region": self.settings.riot_region,
                "sort_order": 0,
                "added_at": 0,
                "last_sync_at": None,
                "backfill_completed": False,
                "match_count": 0,
            }
        return None

    def list_accounts(self) -> list[dict[str, Any]]:
        """Return all tracked accounts enriched with live sync progress state."""
        accounts = self.db.list_tracked_accounts()
        result: list[dict[str, Any]] = []
        for acc in accounts:
            puuid = acc["puuid"]
            st = self._build_status_payload(acc)
            result.append({**acc, "sync": st})
        return result

    def _build_status_payload(self, acct: dict[str, Any] | None) -> dict[str, Any]:
        if not acct:
            base = _default_status()
            return {
                **base,
                "my_puuid": "",
                "my_riot_id": f"{self.my_game_name}#{self.my_tag_line}" if self.my_tag_line else self.my_game_name,
                "platform": self.settings.riot_platform,
                "region": self.settings.riot_region,
                "is_running": False,
                "queued": False,
            }
        puuid = acct["puuid"]
        base = dict(self._status_for(puuid))
        stats = self.db.get_overview_stats(puuid)
        is_active = self._active_sync_puuid == puuid and self._sync_lock.locked()
        is_queued = puuid in self._backfill_queue
        if is_queued and not is_active and base["state"] in ("idle", "completed"):
            base["state"] = "queued"
            base["phase_label"] = "Sırada bekliyor..."
        return {
            **base,
            "total_in_db": stats.get("total_matches", 0),
            "oldest_match_at": stats.get("oldest_match_at"),
            "newest_match_at": stats.get("newest_match_at"),
            "my_puuid": puuid,
            "my_riot_id": acct["riot_id"],
            "platform": acct["platform"],
            "region": acct["region"],
            "is_running": is_active or is_queued,
            "queued": is_queued,
        }

    def get_status(self, puuid: str | None = None) -> dict[str, Any]:
        acct = self.resolve_account(puuid)
        return self._build_status_payload(acct)

    def is_running(self, puuid: str | None = None) -> bool:
        if puuid is None:
            return self._sync_lock.locked() or bool(self._backfill_queue)
        return (self._active_sync_puuid == puuid and self._sync_lock.locked()) or (puuid in self._backfill_queue)

    def any_sync_running(self) -> bool:
        return self._sync_lock.locked() or bool(self._backfill_queue)

    async def ensure_identity(self, puuid: str | None = None, *, force_refresh: bool = False) -> str:
        """Resolve and cache a tracked account's PUUID and latest Riot ID."""
        if not self.riot.has_api_key:
            target = puuid or self.my_puuid
            if target:
                st = self._status_for(target)
                st["state"] = "unconfigured"
                st["phase_label"] = "Riot API Key tanımlı değil"
            raise RiotApiKeyExpiredError("Riot API Key tanımlı değil.", status_code=401)

        acct = self.resolve_account(puuid) if puuid else self.resolve_account()
        if acct and acct["puuid"] and not force_refresh:
            target_puuid = acct["puuid"]
            try:
                api_acc = await self.riot.get_account_by_puuid(
                    target_puuid, acct["region"], priority=True
                )
                self._save_account_identity(api_acc, acct["platform"], acct["region"])
            except RiotApiKeyExpiredError:
                self._mark_key_expired(target_puuid, "Riot API anahtarı geçersiz veya süresi dolmuş.")
                raise
            except RiotApiError as exc:
                logger.warning("Could not refresh identity via PUUID (%s); keeping cached %s", exc, target_puuid)
            return target_puuid

        # Initial seed resolution from .env Riot ID
        try:
            api_acc = await self.riot.get_account_by_riot_id(
                self.settings.riot_game_name,
                self.settings.riot_tag_line,
                self.settings.riot_region,
                priority=True,
            )
            saved = self._save_account_identity(api_acc, self.settings.riot_platform, self.settings.riot_region)
            return saved["puuid"]
        except RiotApiKeyExpiredError:
            self._mark_key_expired(self.my_puuid, "Riot API anahtarı geçersiz veya süresi dolmuş.")
            raise

    def _save_identity(self, acc: dict[str, Any]) -> None:
        """Legacy helper used by primary account settings update."""
        self._save_account_identity(acc, self.settings.riot_platform, self.settings.riot_region)

    def _save_account_identity(self, acc: dict[str, Any], platform: str, region: str) -> dict[str, Any]:
        puuid = str(acc["puuid"])
        game_name = str(acc.get("gameName") or self.settings.riot_game_name).strip()
        tag_line = str(acc.get("tagLine") or self.settings.riot_tag_line).strip()
        plat = platform.strip().lower()
        reg = region.strip().lower()

        saved = self.db.upsert_tracked_account(puuid, game_name, tag_line, plat, reg)
        # Keep primary account attributes synchronized
        accounts = self.db.list_tracked_accounts()
        if accounts and accounts[0]["puuid"] == puuid:
            self.my_puuid = puuid
            self.my_game_name = game_name
            self.my_tag_line = tag_line
            self.settings.riot_puuid = puuid
            self.settings.riot_game_name = game_name
            self.settings.riot_tag_line = tag_line
            self.db.set_setting("my_puuid", puuid)
            self.db.set_setting("my_game_name", game_name)
            self.db.set_setting("my_tag_line", tag_line)
        return saved

    def _mark_key_expired(self, puuid: str | None, message: str) -> None:
        target = puuid or self.my_puuid
        if target:
            st = self._status_for(target)
            st["state"] = "api_key_expired"
            st["phase_label"] = "API Key süresi dolmuş veya geçersiz"
            st["last_error"] = message
            st["rate_limit_wait_sec"] = 0

    def start_backfill_background(self, puuid: str | None = None, *, force_identity_refresh: bool = False) -> bool:
        """Enqueue a diff-only backfill for one account (or all tracked accounts if puuid is None)."""
        targets: list[str] = []
        if puuid:
            targets = [puuid]
        else:
            accts = self.db.list_tracked_accounts()
            if accts:
                targets = [a["puuid"] for a in accts]
            elif self.my_puuid:
                targets = [self.my_puuid]
            else:
                targets = ["__PRIMARY__"]

        enqueued = False
        for target in targets:
            if target == self._active_sync_puuid and self._sync_lock.locked():
                continue
            if target in self._backfill_queue:
                continue
            self._cancelled_puuids.discard(target)
            self._backfill_queue.append(target)
            if target != "__PRIMARY__":
                st = self._status_for(target)
                if not (self._active_sync_puuid == target and self._sync_lock.locked()):
                    st["state"] = "queued"
                    st["phase_label"] = "Sırada bekliyor..."
                    if force_identity_refresh:
                        st["_force_refresh_nicks"] = True
            enqueued = True

        self._stop_event.clear()
        if not self._queue_task or self._queue_task.done():
            self._queue_task = asyncio.create_task(self._drain_backfill_queue(), name="lol-backfill-queue")
        return enqueued

    async def _drain_backfill_queue(self) -> None:
        while self._backfill_queue and not self._stop_event.is_set():
            next_puuid = self._backfill_queue.pop(0)
            if next_puuid in self._cancelled_puuids:
                self._cancelled_puuids.discard(next_puuid)
                continue
            target = None if next_puuid == "__PRIMARY__" else next_puuid
            force_nicks = False
            if target and target in self._statuses:
                force_nicks = bool(self._statuses[target].pop("_force_refresh_nicks", False))
            await self.run_backfill(puuid=target, force_identity_refresh=force_nicks)

    async def stop_background_tasks(self) -> None:
        self._stop_event.set()
        self._backfill_queue.clear()
        if self._queue_task and not self._queue_task.done():
            self._queue_task.cancel()
            try:
                await self._queue_task
            except asyncio.CancelledError:
                pass

    async def add_account(self, game_name: str, tag_line: str, platform: str) -> dict[str, Any]:
        """Validate a Riot ID + platform via Account-v1, save to tracked_accounts, and enqueue diff-only backfill."""
        plat = (platform or "").strip().lower()
        if plat not in PLATFORM_TO_REGION:
            raise ValueError(f"Desteklenmeyen sunucu/platform: {plat}")
        region = get_region_for_platform(plat)

        gn = (game_name or "").strip()
        tl = (tag_line or "").strip().lstrip("#")
        if not gn or not tl:
            raise ValueError("Game Name ve Tagline alanları zorunludur.")

        api_acc = await self.riot.get_account_by_riot_id(gn, tl, region, priority=True)
        saved = self._save_account_identity(api_acc, plat, region)
        self.clear_live_cache(saved["puuid"])
        started = self.start_backfill_background(saved["puuid"])
        return {
            "account": {**saved, "sync": self.get_status(saved["puuid"])},
            "backfill_started": started,
        }

    def remove_account(self, puuid: str) -> bool:
        """Close an account tab without deleting any archived matches from SQLite."""
        self._backfill_queue = [p for p in self._backfill_queue if p != puuid]
        if self._active_sync_puuid == puuid:
            self._cancelled_puuids.add(puuid)
        self._live_cache.pop(puuid, None)
        self._statuses.pop(puuid, None)
        removed = self.db.remove_tracked_account(puuid)

        remaining = self.db.list_tracked_accounts()
        if remaining:
            self.my_puuid = remaining[0]["puuid"]
            self.my_game_name = remaining[0]["game_name"]
            self.my_tag_line = remaining[0]["tag_line"]
        return removed

    async def discover_all_match_ids(
        self,
        target_puuid: str | None = None,
        target_region: str | None = None,
        max_total: int = 5000,
    ) -> list[str]:
        """Paginate Match-v5 IDs past Riot's start=1000 cap using endTime cursor rollover."""
        puuid = target_puuid or self.my_puuid
        region = target_region or self.settings.riot_region
        st = self._status_for(puuid)
        discovered: list[str] = []
        seen: set[str] = set()
        end_time: int | None = None
        start = 0

        while len(discovered) < max_total and not self._stop_event.is_set() and puuid not in self._cancelled_puuids:
            ids = await self.riot.get_match_ids(
                puuid,
                region,
                start=start,
                count=100,
                end_time=end_time,
                priority=False,
            )
            st["rate_limit_wait_sec"] = 0
            if not ids:
                break

            new_in_page = 0
            for mid in ids:
                if mid not in seen:
                    seen.add(mid)
                    discovered.append(mid)
                    new_in_page += 1

            st["total_discovered"] = len(discovered)
            st["phase_label"] = f"Maç ID'leri taranıyor... ({len(discovered)} bulundu)"

            if len(ids) < 100 or new_in_page == 0:
                break

            start += 100
            # Riot Match-v5 only allows start up to 900/1000; roll over using oldest match's timestamp.
            if start >= 1000:
                oldest_id = discovered[-1]
                oldest_match = await self.riot.get_match(oldest_id, region, priority=False)
                await asyncio.to_thread(self.db.save_match, oldest_match, puuid)
                creation_ms = int((oldest_match.get("info") or {}).get("gameCreation") or 0)
                if creation_ms <= 0:
                    break
                end_time = (creation_ms // 1000) - 1
                start = 0

        return discovered

    async def run_backfill(
        self,
        puuid: str | None = None,
        *,
        force_identity_refresh: bool = False,
    ) -> dict[str, Any]:
        """Discover and fetch only missing (diff-only) historical matches for a tracked account."""
        async with self._sync_lock:
            target_puuid = puuid or (self.resolve_account() or {}).get("puuid") or self.my_puuid
            if target_puuid:
                self._active_sync_puuid = target_puuid
                st = self._status_for(target_puuid)
            else:
                st = _default_status()

            now_ms = int(time.time() * 1000)
            st.update(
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
                resolved_puuid = await self.ensure_identity(puuid=target_puuid)
                self._active_sync_puuid = resolved_puuid
                st = self._status_for(resolved_puuid)
                acct = self.resolve_account(resolved_puuid)
                region = acct["region"] if acct else self.settings.riot_region
                already_completed = bool(acct["backfill_completed"]) if acct else False

                discovered = await self.discover_all_match_ids(resolved_puuid, region)
                if resolved_puuid in self._cancelled_puuids:
                    self._cancelled_puuids.discard(resolved_puuid)
                    return {"status": "cancelled"}

                stored_ids = await asyncio.to_thread(self.db.get_stored_match_ids)
                missing = [mid for mid in discovered if mid not in stored_ids]

                total_disc = len(discovered)
                already = total_disc - len(missing)
                st.update(
                    {
                        "state": "backfilling" if missing else "completed",
                        "total_discovered": total_disc,
                        "already_stored": already,
                        "remaining": len(missing),
                        "progress_pct": round((already / total_disc) * 100, 1) if total_disc else 100.0,
                        "phase_label": (
                            f"Eksik maçlar indiriliyor... ({already}/{total_disc})"
                            if missing
                            else "Tüm maçlar güncel"
                        ),
                    }
                )

                t_start = time.monotonic()
                fetched = 0
                for idx, match_id in enumerate(missing, start=1):
                    if self._stop_event.is_set() or resolved_puuid in self._cancelled_puuids:
                        self._cancelled_puuids.discard(resolved_puuid)
                        return {"status": "cancelled", "fetched": fetched}
                    try:
                        match_json = await self.riot.get_match(match_id, region, priority=False)
                    except RiotApiKeyExpiredError:
                        self._mark_key_expired(resolved_puuid, "Backfill sırasında API Key süresi doldu.")
                        return {"status": "api_key_expired", "fetched": fetched}
                    except RiotApiError as exc:
                        if exc.status_code == 404:
                            logger.warning("Skipping missing match %s (404)", match_id)
                            continue
                        logger.warning("Error fetching match %s: %s", match_id, exc)
                        st["last_error"] = str(exc)
                        continue

                    st["rate_limit_wait_sec"] = 0
                    saved = await asyncio.to_thread(self.db.save_match, match_json, resolved_puuid)
                    if saved:
                        fetched += 1

                    done_count = already + idx
                    rem = max(0, len(missing) - idx)
                    elapsed = max(0.1, time.monotonic() - t_start)
                    avg_per_match = elapsed / idx
                    eta = int(rem * avg_per_match) if rem > 0 else 0
                    pct = round((done_count / total_disc) * 100, 1) if total_disc else 100.0

                    st.update(
                        {
                            "fetched_this_run": fetched,
                            "remaining": rem,
                            "progress_pct": pct,
                            "eta_seconds": eta,
                            "phase_label": f"Eksik maçlar indiriliyor... ({done_count}/{total_disc})",
                        }
                    )

                # Enrich any previously stored matches missing damage/gold/vision/items (diff-only!)
                enriched_count = await self.enrich_unenriched_matches(resolved_puuid, region)
                if st["state"] == "api_key_expired":
                    return {"status": "api_key_expired", "fetched": fetched, "enriched_matches": enriched_count}

                # Refresh repeat player current Riot IDs only when new matches arrived,
                # on first completed backfill, or when explicitly forced.
                renamed_count = 0
                if fetched > 0 or not already_completed or force_identity_refresh:
                    renamed_count = await self.refresh_repeat_player_identities(resolved_puuid, region)
                    if st["state"] == "api_key_expired":
                        return {"status": "api_key_expired", "fetched": fetched, "enriched_matches": enriched_count}

                await asyncio.to_thread(
                    self.db.mark_account_synced, resolved_puuid, backfill_completed=True
                )

                finish_ms = int(time.time() * 1000)
                phase_summary = f"Tamamlandı ({total_disc} maç tarandı, +{fetched} yeni"
                if enriched_count:
                    phase_summary += f", {enriched_count} maç detaylandırıldı"
                if renamed_count:
                    phase_summary += f", {renamed_count} nick güncellendi"
                phase_summary += ")"

                st.update(
                    {
                        "state": "completed",
                        "fetched_this_run": fetched,
                        "phase_label": phase_summary,
                        "remaining": 0,
                        "progress_pct": 100.0 if not self._stop_event.is_set() else st["progress_pct"],
                        "eta_seconds": 0,
                        "rate_limit_wait_sec": 0,
                        "last_sync_at": finish_ms,
                        "finished_at": finish_ms,
                    }
                )
                return {
                    "status": "completed",
                    "puuid": resolved_puuid,
                    "discovered": total_disc,
                    "fetched": fetched,
                    "enriched_matches": enriched_count,
                    "renamed_repeat_players": renamed_count,
                }
            except RiotApiKeyExpiredError as exc:
                self._mark_key_expired(target_puuid, str(exc))
                return {"status": "api_key_expired", "error": str(exc)}
            except asyncio.CancelledError:
                st["state"] = "idle"
                st["phase_label"] = "Durduruldu"
                raise
            except Exception as exc:
                logger.exception("Backfill failed for %s", target_puuid)
                st["state"] = "error"
                st["phase_label"] = f"Hata: {exc}"
                st["last_error"] = str(exc)
                return {"status": "error", "error": str(exc)}
            finally:
                self._active_sync_puuid = None

    def _region_from_match_id(self, match_id: str, fallback: str) -> str:
        if "_" in match_id:
            prefix = match_id.split("_", 1)[0].strip().lower()
            if prefix in PLATFORM_TO_REGION:
                return get_region_for_platform(prefix)
        return fallback

    async def enrich_unenriched_matches(self, target_puuid: str, target_region: str) -> int:
        """Backfill rich post-game stats (damage, gold, vision, items, scores) for unenriched matches."""
        unenriched = await asyncio.to_thread(self.db.get_unenriched_match_ids, target_puuid)
        if not unenriched:
            return 0

        st = self._status_for(target_puuid)
        total = len(unenriched)
        enriched = 0
        t_start = time.monotonic()

        st.update(
            {
                "state": "backfilling",
                "total_discovered": total,
                "remaining": total,
                "progress_pct": 0.0,
                "phase_label": f"Detaylı maç istatistikleri tamamlanıyor... (0/{total})",
            }
        )

        for idx, match_id in enumerate(unenriched, start=1):
            if self._stop_event.is_set() or target_puuid in self._cancelled_puuids:
                break
            region = self._region_from_match_id(match_id, target_region)
            try:
                match_json = await self.riot.get_match(match_id, region, priority=False)
            except RiotApiKeyExpiredError:
                self._mark_key_expired(target_puuid, "Maç detayları çekilirken API Key süresi doldu.")
                break
            except RiotApiError as exc:
                logger.warning("Skipping stats enrichment for %s: %s", match_id, exc)
                continue

            ok = await asyncio.to_thread(self.db.enrich_match_stats, match_json)
            if ok:
                enriched += 1

            rem = max(0, total - idx)
            elapsed = max(0.1, time.monotonic() - t_start)
            eta = int(rem * (elapsed / idx)) if rem > 0 else 0
            st.update(
                {
                    "fetched_this_run": enriched,
                    "remaining": rem,
                    "progress_pct": round((idx / total) * 100, 1),
                    "eta_seconds": eta,
                    "rate_limit_wait_sec": 0,
                    "phase_label": f"Detaylı maç istatistikleri tamamlanıyor... ({idx}/{total})",
                }
            )

        return enriched

    async def get_match_scoreboard(
        self,
        match_id: str,
        account_puuid: str | None = None,
        focus_puuid: str | None = None,
    ) -> dict[str, Any] | None:
        """Return 10-player scoreboard from SQLite, enriching on-demand from Riot API if not yet enriched."""
        acct = self.resolve_account(account_puuid)
        target_account = acct["puuid"] if acct else (account_puuid or self.my_puuid or None)
        fallback_region = acct["region"] if acct else self.settings.riot_region

        scoreboard = await asyncio.to_thread(
            self.db.get_full_match_scoreboard,
            match_id,
            target_account,
            focus_puuid,
        )
        if not scoreboard:
            return None

        if not scoreboard.get("stats_enriched") and self.riot.has_api_key:
            region = self._region_from_match_id(match_id, fallback_region)
            try:
                match_json = await self.riot.get_match(match_id, region, priority=True)
                await asyncio.to_thread(self.db.enrich_match_stats, match_json)
                refreshed = await asyncio.to_thread(
                    self.db.get_full_match_scoreboard,
                    match_id,
                    target_account,
                    focus_puuid,
                )
                if refreshed:
                    scoreboard = refreshed
            except RiotApiError as exc:
                logger.warning("On-demand enrichment failed for %s (%s); returning basic DB stats", match_id, exc)

        # Attach Data Dragon champion and item icons
        for team_key in ("blue_team", "red_team"):
            for p in scoreboard[team_key]["players"]:
                ci = self.ddragon.by_id(p["champion_id"], p["champion_name"])
                p["champion_display"] = ci["name"]
                p["champion_icon"] = ci["icon_url"]
                p["item_icons"] = [
                    {"id": int(item_id), "icon_url": self.ddragon.item_icon_url(item_id)}
                    for item_id in p.get("items", [])
                ]

        return scoreboard

    async def refresh_repeat_player_identities(
        self,
        target_puuid: str | None = None,
        target_region: str | None = None,
    ) -> int:
        """Query Account-v1 by PUUID for all repeat (2+) players of an account to catch Riot ID changes."""
        puuid = target_puuid or self.my_puuid
        if not puuid or self._stop_event.is_set() or puuid in self._cancelled_puuids:
            return 0
        acct = self.resolve_account(puuid)
        region = target_region or (acct["region"] if acct else self.settings.riot_region)
        st = self._status_for(puuid)

        repeat_data = await asyncio.to_thread(
            self.db.get_all_time_encounters,
            puuid,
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
            if self._stop_event.is_set() or puuid in self._cancelled_puuids:
                break
            other_puuid = str(item["puuid"])
            cur_id = str(item["current_riot_id"])
            st["phase_label"] = f"Tekrar eden oyuncuların güncel nickleri kontrol ediliyor... ({idx}/{total})"
            try:
                acc = await self.riot.get_account_by_puuid(other_puuid, region, priority=False)
            except RiotApiKeyExpiredError:
                self._mark_key_expired(puuid, "Nick güncellemesi sırasında API Key süresi doldu.")
                break
            except RiotApiError as exc:
                logger.warning("Skipping identity refresh for %s: %s", other_puuid[:12], exc)
                continue

            game_name = str(acc.get("gameName") or "").strip()
            tag_line = str(acc.get("tagLine") or "").strip()
            if not game_name:
                continue
            live_id = f"{game_name}#{tag_line}" if tag_line else game_name
            if live_id.casefold() != cur_id.casefold():
                await asyncio.to_thread(self.db.observe_live_player_alias, other_puuid, live_id, now_ms)
                logger.info("Updated renamed repeat player: %s -> %s", cur_id, live_id)
                renamed += 1

        return renamed

    async def run_incremental_sync(self, puuid: str | None = None) -> dict[str, Any]:
        """Fetch only newest matches not yet stored in SQLite (diff-only) for a tracked account."""
        if self._sync_lock.locked():
            return {"status": "busy", "added_matches": 0, "message": "Arka plan backfill devam ediyor"}

        async with self._sync_lock:
            acct = self.resolve_account(puuid)
            target_puuid = acct["puuid"] if acct else self.my_puuid
            region = acct["region"] if acct else self.settings.riot_region
            if not target_puuid:
                return {"status": "unconfigured", "added_matches": 0}

            self._active_sync_puuid = target_puuid
            st = self._status_for(target_puuid)
            prev_state = st["state"]
            st["state"] = "incremental"
            st["phase_label"] = "Yeni maçlar kontrol ediliyor..."
            try:
                resolved_puuid = await self.ensure_identity(puuid=target_puuid)
                stored_ids = await asyncio.to_thread(self.db.get_stored_match_ids)
                new_ids: list[str] = []
                start = 0

                while start <= 200:
                    ids = await self.riot.get_match_ids(
                        resolved_puuid,
                        region,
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
                    match_json = await self.riot.get_match(mid, region, priority=False)
                    if await asyncio.to_thread(self.db.save_match, match_json, resolved_puuid):
                        added += 1

                await asyncio.to_thread(self.db.mark_account_synced, resolved_puuid)
                now_ms = int(time.time() * 1000)
                st.update(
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
                self._mark_key_expired(target_puuid, str(exc))
                return {"status": "api_key_expired", "added_matches": 0, "error": str(exc)}
            except RiotApiError as exc:
                st["state"] = "error"
                st["last_error"] = str(exc)
                return {"status": "error", "added_matches": 0, "error": str(exc)}
            finally:
                self._active_sync_puuid = None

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
        target_puuid: str,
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
            my_puuid=target_puuid,
            exclude_match_id=exclude_match_id,
        )

        blue_team: list[dict[str, Any]] = []
        red_team: list[dict[str, Any]] = []
        recognized: list[dict[str, Any]] = []
        now_ms = int(time.time() * 1000)
        my_team_id = next(
            (
                int(p.get("teamId") or 100)
                for p in raw_participants
                if not bool(p.get("bot")) and str(p.get("puuid") or "") == target_puuid
            ),
            100,
        )

        for p in raw_participants:
            puuid = str(p.get("puuid") or "")
            is_bot = bool(p.get("bot")) or puuid == "BOT" or puuid.startswith("BOT_")
            team_id = int(p.get("teamId") or 100)
            riot_id = str(p.get("riotId") or "").strip()
            if not riot_id:
                gn = str(p.get("riotIdGameName") or p.get("summonerName") or ("Bot" if is_bot else "Gizli Oyuncu"))
                tl = str(p.get("riotIdTagline") or "")
                riot_id = f"{gn}#{tl}" if tl else gn

            if not is_preview and not is_bot and puuid and puuid != target_puuid:
                self.db.observe_live_player_alias(puuid, riot_id, now_ms=now_ms)

            champ_id = int(p.get("championId") or 0)
            champ_name_raw = str(p.get("championName") or "")
            champ_info = self.ddragon.by_id(champ_id, champ_name_raw)
            is_me = (not is_bot and puuid == target_puuid)
            team_position = normalize_role(p.get("teamPosition") or p.get("team_position"))
            spell1_id = int(p.get("spell1Id") or p.get("spell1_id") or 0)
            spell2_id = int(p.get("spell2Id") or p.get("spell2_id") or 0)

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
                "is_my_team": team_id == my_team_id,
                "champion_id": champ_id,
                "champion_key": champ_info.get("id", ""),
                "champion_name": champ_info["name"],
                "champion_icon": champ_info["icon_url"],
                "champion_loading": champ_info.get("loading_url", ""),
                "team_position": team_position,
                "spell1_id": spell1_id,
                "spell2_id": spell2_id,
                "role": "",
                "role_estimated": False,
                "is_me": is_me,
                "is_bot": is_bot,
                "is_recognized": hist is not None,
                "met_same_team_before": bool(hist and int(hist.get("same_team_count") or 0) > 0),
                "encounter": enriched_hist,
            }

            if hist:
                recognized.append(entry)

            if team_id == 100:
                blue_team.append(entry)
            else:
                red_team.append(entry)

        champ_ids = [int(e["champion_id"]) for e in (*blue_team, *red_team) if e.get("champion_id")]
        champ_role_stats = self.db.get_champion_role_stats(champ_ids)
        player_role_stats = self.db.get_player_role_stats([p for p in puuids if p and not p.startswith("BOT")])
        infer_team_roles(
            blue_team,
            queue_id=queue_id,
            game_mode=game_mode,
            champ_role_stats=champ_role_stats,
            player_role_stats=player_role_stats,
        )
        infer_team_roles(
            red_team,
            queue_id=queue_id,
            game_mode=game_mode,
            champ_role_stats=champ_role_stats,
            player_role_stats=player_role_stats,
        )

        # Strip transient inference-only fields before returning JSON payload.
        for e in (*blue_team, *red_team):
            e.pop("spell1_id", None)
            e.pop("spell2_id", None)
            e.pop("champion_key", None)

        fallback_sort = lambda x: (
            0 if x["is_me"] else 1,
            0 if x["met_same_team_before"] else 1,
            0 if x["is_recognized"] else 1,
            -(x["encounter"]["encounter_count"] if x["encounter"] else 0),
        )
        if len({e["role"] for e in blue_team if e.get("role")}) >= 2:
            blue_team.sort(key=lambda x: (get_role_sort_key(x["role"]), 0 if x["is_me"] else 1))
        else:
            blue_team.sort(key=fallback_sort)
        if len({e["role"] for e in red_team if e.get("role")}) >= 2:
            red_team.sort(key=lambda x: (get_role_sort_key(x["role"]), 0 if x["is_me"] else 1))
        else:
            red_team.sort(key=fallback_sort)
        recognized.sort(
            key=lambda x: (
                1 if x["encounter"]["same_team_count"] > 0 else 0,
                1 if x["is_my_team"] else 0,
                x["encounter"]["same_team_count"],
                x["encounter"]["encounter_count"],
                x["encounter"]["my_wins"],
            ),
            reverse=True,
        )

        return {
            "in_game": True,
            "is_preview": is_preview,
            "account_puuid": target_puuid,
            "my_team_id": my_team_id,
            "game_id": str(game_id),
            "queue_id": queue_id,
            "queue_label": get_queue_label(queue_id),
            "game_mode": game_mode,
            "game_start_time": game_start_time,
            "game_length": game_length,
            "preview_match_creation": preview_match_creation,
            "preview_match_result": preview_match_result,
            "recognized_count": len(recognized),
            "same_team_recognized_count": sum(1 for x in recognized if x["encounter"]["same_team_count"] > 0),
            "recognized_players": recognized,
            "blue_team": blue_team,
            "red_team": red_team,
            "checked_at": now_ms,
        }

    async def get_live_game(
        self,
        puuid: str | None = None,
        *,
        include_incremental_sync: bool = True,
    ) -> dict[str, Any]:
        """Check Spectator-v5 for an active game with per-account cooldown caching (default 8s)."""
        now_ms = int(time.time() * 1000)
        cooldown = max(5, int(self.settings.live_check_cooldown_sec or 8))
        acct = self.resolve_account(puuid)
        target_puuid = acct["puuid"] if acct else self.my_puuid

        # Return cached result if still within cooldown window (zero Riot API calls!)
        if target_puuid and target_puuid in self._live_cache:
            cached_mono, cached_payload = self._live_cache[target_puuid]
            elapsed = time.monotonic() - cached_mono
            if elapsed < cooldown and cached_payload.get("error") != "api_key_expired":
                remaining = max(1, int(cooldown - elapsed + 0.999))
                return {
                    **cached_payload,
                    "cached": True,
                    "cooldown_seconds": cooldown,
                    "cooldown_remaining_sec": remaining,
                }

        try:
            resolved_puuid = await self.ensure_identity(puuid=target_puuid or None)
            acct = self.resolve_account(resolved_puuid)
            platform = acct["platform"] if acct else self.settings.riot_platform
            game = await self.riot.get_active_game(resolved_puuid, platform, priority=True)
        except RiotApiKeyExpiredError as exc:
            self._mark_key_expired(target_puuid, str(exc))
            return {
                "in_game": False,
                "error": "api_key_expired",
                "message": "Riot API anahtarı geçersiz veya süresi dolmuş. Lütfen anahtarı güncelleyin.",
                "checked_at": now_ms,
                "cached": False,
                "cooldown_seconds": cooldown,
                "cooldown_remaining_sec": 0,
            }
        except RiotApiError as exc:
            payload = {
                "in_game": False,
                "error": "api_error",
                "message": str(exc),
                "checked_at": now_ms,
            }
            if target_puuid:
                self._live_cache[target_puuid] = (time.monotonic(), payload)
            return {
                **payload,
                "cached": False,
                "cooldown_seconds": cooldown,
                "cooldown_remaining_sec": cooldown,
            }

        if game is None:
            sync_result = None
            if include_incremental_sync and not self._sync_lock.locked():
                sync_result = await self.run_incremental_sync(resolved_puuid)
            recent = await asyncio.to_thread(self.db.get_recent_matches, resolved_puuid, 5)
            for r in recent:
                ci = self.ddragon.by_id(r["my_champion_id"], r["my_champion_name"])
                r["my_champion_display"] = ci["name"]
                r["my_champion_icon"] = ci["icon_url"]
            payload = {
                "in_game": False,
                "is_preview": False,
                "account_puuid": resolved_puuid,
                "message": "Şu an aktif maç bulunamadı",
                "incremental_sync": sync_result,
                "recent_matches": recent,
                "checked_at": now_ms,
            }
        else:
            payload = self._build_lobby_response(
                target_puuid=resolved_puuid,
                game_id=game.get("gameId", ""),
                queue_id=int(game.get("gameQueueConfigId") or 0),
                game_start_time=int(game.get("gameStartTime") or 0),
                game_length=int(game.get("gameLength") or 0),
                game_mode=str(game.get("gameMode") or ""),
                raw_participants=list(game.get("participants") or []),
                is_preview=False,
            )

        self._live_cache[resolved_puuid] = (time.monotonic(), payload)
        return {
            **payload,
            "cached": False,
            "cooldown_seconds": cooldown,
            "cooldown_remaining_sec": cooldown,
        }

    async def preview_lobby_from_match(
        self,
        puuid: str | None = None,
        match_id: str | None = None,
    ) -> dict[str, Any]:
        """Simulate the Live Game Scanner UI using an archived match, excluding itself from history."""
        acct = self.resolve_account(puuid)
        target_puuid = acct["puuid"] if acct else self.my_puuid
        if not target_puuid:
            return {"in_game": False, "is_preview": True, "message": "Henüz takip edilen hesap yok."}
        bundle = await asyncio.to_thread(self.db.get_match_with_participants, match_id, target_puuid)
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
                "teamPosition": p.get("team_position") or "",
                "bot": bool(p["is_bot"]),
            }
            for p in participants
        ]

        payload = self._build_lobby_response(
            target_puuid=target_puuid,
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
        self._preview_cache[target_puuid] = payload
        return payload
