"""SQLite WAL storage for matches, persistent PUUID identities, aliases, and encounter queries."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any

from app.constants import QUEUE_GROUPS, get_queue_label
from app.roles import most_common_role, normalize_role
from app.scoring import compute_match_scores, get_role_sort_key, get_tag_label


def normalize_text(value: str | None) -> str:
    """Fold Unicode case and strip combining diacritics for forgiving player search."""
    if not value:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(value))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.casefold().strip()


def _format_riot_id(game_name: str, tag_line: str) -> str:
    gn = (game_name or "Unknown").strip()
    tl = (tag_line or "").strip()
    return f"{gn}#{tl}" if tl else gn


def _split_riot_id(riot_id: str) -> tuple[str, str]:
    raw = (riot_id or "").strip()
    if "#" in raw:
        gn, tl = raw.split("#", 1)
        return gn.strip(), tl.strip()
    return raw, ""


def _is_bot_puuid(puuid: str | None) -> bool:
    if not puuid:
        return True
    p = puuid.strip()
    return p == "BOT" or p.startswith("BOT_") or p == "0"


class Database:
    """Thread-safe SQLite WAL database wrapper for LoL encounter tracking."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=30.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.create_function("u_norm", 1, normalize_text)
        self._configure()
        self.init_schema()

    def _configure(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")

    def init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS players (
                    puuid TEXT PRIMARY KEY,
                    current_game_name TEXT NOT NULL,
                    current_tag_line TEXT NOT NULL,
                    current_riot_id TEXT NOT NULL,
                    first_seen_at INTEGER NOT NULL,
                    last_seen_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS player_aliases (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    puuid TEXT NOT NULL,
                    game_name TEXT NOT NULL,
                    tag_line TEXT NOT NULL,
                    riot_id TEXT NOT NULL,
                    first_seen_at INTEGER NOT NULL,
                    last_seen_at INTEGER NOT NULL,
                    match_count INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(puuid, riot_id),
                    FOREIGN KEY (puuid) REFERENCES players(puuid) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS matches (
                    match_id TEXT PRIMARY KEY,
                    game_creation INTEGER NOT NULL,
                    game_duration INTEGER NOT NULL,
                    queue_id INTEGER NOT NULL,
                    game_mode TEXT,
                    my_puuid TEXT NOT NULL,
                    my_win INTEGER NOT NULL,
                    my_team_id INTEGER NOT NULL,
                    my_champion_id INTEGER NOT NULL,
                    my_champion_name TEXT NOT NULL,
                    my_kills INTEGER NOT NULL,
                    my_deaths INTEGER NOT NULL,
                    my_assists INTEGER NOT NULL,
                    is_remake INTEGER NOT NULL DEFAULT 0,
                    fetched_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS match_participants (
                    match_id TEXT NOT NULL,
                    puuid TEXT NOT NULL,
                    riot_id TEXT NOT NULL,
                    game_name TEXT NOT NULL,
                    tag_line TEXT NOT NULL,
                    team_id INTEGER NOT NULL,
                    champion_id INTEGER NOT NULL,
                    champion_name TEXT NOT NULL,
                    kills INTEGER NOT NULL,
                    deaths INTEGER NOT NULL,
                    assists INTEGER NOT NULL,
                    win INTEGER NOT NULL,
                    team_position TEXT,
                    cs INTEGER NOT NULL DEFAULT 0,
                    is_me INTEGER NOT NULL DEFAULT 0,
                    same_team_as_me INTEGER NOT NULL DEFAULT 0,
                    is_bot INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (match_id, puuid),
                    FOREIGN KEY (match_id) REFERENCES matches(match_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS tracked_accounts (
                    puuid TEXT PRIMARY KEY,
                    game_name TEXT NOT NULL,
                    tag_line TEXT NOT NULL,
                    riot_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    region TEXT NOT NULL,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    added_at INTEGER NOT NULL,
                    last_sync_at INTEGER,
                    backfill_completed INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_mp_puuid ON match_participants(puuid);
                CREATE INDEX IF NOT EXISTS idx_mp_puuid_match ON match_participants(puuid, match_id);
                CREATE INDEX IF NOT EXISTS idx_mp_match_id ON match_participants(match_id);
                CREATE INDEX IF NOT EXISTS idx_mp_is_me ON match_participants(is_me);
                CREATE INDEX IF NOT EXISTS idx_matches_creation ON matches(game_creation DESC);
                CREATE INDEX IF NOT EXISTS idx_matches_queue ON matches(queue_id);
                CREATE INDEX IF NOT EXISTS idx_aliases_puuid ON player_aliases(puuid);
                CREATE INDEX IF NOT EXISTS idx_aliases_riot_id ON player_aliases(riot_id COLLATE NOCASE);
                """
            )
            self._conn.commit()
            self._migrate_schema()
            self._backfill_missing_scores()

    def _migrate_schema(self) -> None:
        """Safely add rich post-game stats columns to existing databases without data loss."""
        with self._lock:
            match_cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(matches)").fetchall()
            }
            if "stats_enriched" not in match_cols:
                self._conn.execute(
                    "ALTER TABLE matches ADD COLUMN stats_enriched INTEGER NOT NULL DEFAULT 0"
                )

            mp_cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(match_participants)").fetchall()
            }
            mp_additions = [
                ("total_damage_dealt_to_champions", "INTEGER NOT NULL DEFAULT 0"),
                ("total_damage_taken", "INTEGER NOT NULL DEFAULT 0"),
                ("gold_earned", "INTEGER NOT NULL DEFAULT 0"),
                ("vision_score", "INTEGER NOT NULL DEFAULT 0"),
                ("champ_level", "INTEGER NOT NULL DEFAULT 0"),
                ("items_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("multikill_max", "INTEGER NOT NULL DEFAULT 0"),
                ("perf_score", "REAL NOT NULL DEFAULT 0.0"),
                ("perf_tag", "TEXT NOT NULL DEFAULT ''"),
            ]
            for col_name, col_def in mp_additions:
                if col_name not in mp_cols:
                    self._conn.execute(
                        f"ALTER TABLE match_participants ADD COLUMN {col_name} {col_def}"
                    )
            self._conn.commit()

    def _backfill_missing_scores(self) -> None:
        """Compute baseline perf_score/perf_tag for any previously stored matches missing scores."""
        with self._lock:
            pending = self._conn.execute(
                """
                SELECT DISTINCT m.match_id, m.game_duration, m.is_remake, m.stats_enriched
                FROM matches m
                JOIN match_participants mp ON mp.match_id = m.match_id
                WHERE mp.perf_score = 0.0
                """
            ).fetchall()
            if not pending:
                return

            for row in pending:
                mid = str(row["match_id"])
                parts = [
                    dict(p)
                    for p in self._conn.execute(
                        "SELECT * FROM match_participants WHERE match_id = ?",
                        (mid,),
                    ).fetchall()
                ]
                scores = compute_match_scores(
                    parts,
                    game_duration=int(row["game_duration"] or 0),
                    is_remake=bool(row["is_remake"]),
                    stats_enriched=bool(row["stats_enriched"]),
                )
                for p_puuid, sc in scores.items():
                    self._conn.execute(
                        """
                        UPDATE match_participants
                        SET perf_score = ?, perf_tag = ?
                        WHERE match_id = ? AND puuid = ?
                        """,
                        (sc["perf_score"], sc["perf_tag"], mid, p_puuid),
                    )
            self._conn.commit()

    @staticmethod
    def _extract_rich_fields(p: dict[str, Any]) -> dict[str, Any]:
        items = [int(p.get(f"item{i}") or 0) for i in range(7)]
        if int(p.get("pentaKills") or 0) > 0:
            multikill = 5
        elif int(p.get("quadraKills") or 0) > 0:
            multikill = 4
        elif int(p.get("tripleKills") or 0) > 0:
            multikill = 3
        elif int(p.get("doubleKills") or 0) > 0:
            multikill = 2
        else:
            multikill = 0
        return {
            "total_damage_dealt_to_champions": int(p.get("totalDamageDealtToChampions") or 0),
            "total_damage_taken": int(p.get("totalDamageTaken") or 0),
            "gold_earned": int(p.get("goldEarned") or 0),
            "vision_score": int(p.get("visionScore") or 0),
            "champ_level": int(p.get("champLevel") or 0),
            "items_json": json.dumps(items),
            "multikill_max": multikill,
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM app_settings WHERE key = ?",
                (key,),
            ).fetchone()
            return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        now_ms = int(time.time() * 1000)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, now_ms),
            )
            self._conn.commit()

    def list_tracked_accounts(self) -> list[dict[str, Any]]:
        """Return all tracked accounts in tab order with their archived match counts."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    ta.puuid,
                    ta.game_name,
                    ta.tag_line,
                    ta.riot_id,
                    ta.platform,
                    ta.region,
                    ta.sort_order,
                    ta.added_at,
                    ta.last_sync_at,
                    ta.backfill_completed,
                    (
                        SELECT COUNT(*)
                        FROM match_participants mp
                        WHERE mp.puuid = ta.puuid AND mp.is_bot = 0
                    ) AS match_count
                FROM tracked_accounts ta
                ORDER BY ta.sort_order ASC, ta.added_at ASC
                """
            ).fetchall()
            return [
                {
                    "puuid": str(r["puuid"]),
                    "game_name": str(r["game_name"]),
                    "tag_line": str(r["tag_line"]),
                    "riot_id": str(r["riot_id"]),
                    "platform": str(r["platform"]),
                    "region": str(r["region"]),
                    "sort_order": int(r["sort_order"]),
                    "added_at": int(r["added_at"]),
                    "last_sync_at": int(r["last_sync_at"]) if r["last_sync_at"] else None,
                    "backfill_completed": bool(r["backfill_completed"]),
                    "match_count": int(r["match_count"] or 0),
                }
                for r in rows
            ]

    def get_tracked_account(self, puuid: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute(
                """
                SELECT
                    ta.puuid,
                    ta.game_name,
                    ta.tag_line,
                    ta.riot_id,
                    ta.platform,
                    ta.region,
                    ta.sort_order,
                    ta.added_at,
                    ta.last_sync_at,
                    ta.backfill_completed,
                    (
                        SELECT COUNT(*)
                        FROM match_participants mp
                        WHERE mp.puuid = ta.puuid AND mp.is_bot = 0
                    ) AS match_count
                FROM tracked_accounts ta
                WHERE ta.puuid = ?
                """,
                (puuid,),
            ).fetchone()
            if not r:
                return None
            return {
                "puuid": str(r["puuid"]),
                "game_name": str(r["game_name"]),
                "tag_line": str(r["tag_line"]),
                "riot_id": str(r["riot_id"]),
                "platform": str(r["platform"]),
                "region": str(r["region"]),
                "sort_order": int(r["sort_order"]),
                "added_at": int(r["added_at"]),
                "last_sync_at": int(r["last_sync_at"]) if r["last_sync_at"] else None,
                "backfill_completed": bool(r["backfill_completed"]),
                "match_count": int(r["match_count"] or 0),
            }

    def upsert_tracked_account(
        self,
        puuid: str,
        game_name: str,
        tag_line: str,
        platform: str,
        region: str,
        *,
        backfill_completed: int | None = None,
    ) -> dict[str, Any]:
        """Add or update a tracked account while preserving tab order and added_at."""
        gn = (game_name or "").strip()
        tl = (tag_line or "").strip()
        riot_id = _format_riot_id(gn, tl)
        plat = (platform or "na1").strip().lower()
        reg = (region or "americas").strip().lower()
        now_ms = int(time.time() * 1000)

        with self._lock:
            existing = self._conn.execute(
                "SELECT sort_order, added_at, backfill_completed FROM tracked_accounts WHERE puuid = ?",
                (puuid,),
            ).fetchone()
            if existing:
                bf = int(existing["backfill_completed"]) if backfill_completed is None else int(bool(backfill_completed))
                self._conn.execute(
                    """
                    UPDATE tracked_accounts
                    SET game_name = ?, tag_line = ?, riot_id = ?, platform = ?, region = ?,
                        backfill_completed = ?
                    WHERE puuid = ?
                    """,
                    (gn, tl, riot_id, plat, reg, bf, puuid),
                )
            else:
                max_row = self._conn.execute(
                    "SELECT COALESCE(MAX(sort_order), -1) + 1 AS next_order FROM tracked_accounts"
                ).fetchone()
                next_order = int(max_row["next_order"] or 0)
                bf = 0 if backfill_completed is None else int(bool(backfill_completed))
                self._conn.execute(
                    """
                    INSERT INTO tracked_accounts (
                        puuid, game_name, tag_line, riot_id, platform, region,
                        sort_order, added_at, last_sync_at, backfill_completed
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                    """,
                    (puuid, gn, tl, riot_id, plat, reg, next_order, now_ms, bf),
                )
            self._conn.commit()
        return self.get_tracked_account(puuid)  # type: ignore[return-value]

    def remove_tracked_account(self, puuid: str) -> bool:
        """Remove an account from tracked_accounts while keeping all archived matches intact."""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM tracked_accounts WHERE puuid = ?",
                (puuid,),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def mark_account_synced(self, puuid: str, *, backfill_completed: bool | None = None) -> None:
        now_ms = int(time.time() * 1000)
        with self._lock:
            if backfill_completed is None:
                self._conn.execute(
                    "UPDATE tracked_accounts SET last_sync_at = ? WHERE puuid = ?",
                    (now_ms, puuid),
                )
            else:
                self._conn.execute(
                    "UPDATE tracked_accounts SET last_sync_at = ?, backfill_completed = ? WHERE puuid = ?",
                    (now_ms, int(bool(backfill_completed)), puuid),
                )
            self._conn.commit()

    def get_stored_match_ids(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute("SELECT match_id FROM matches").fetchall()
            return {str(r["match_id"]) for r in rows}

    def save_match(self, match_json: dict[str, Any], my_puuid: str) -> bool:
        """Persist a Match-v5 payload idempotently. Returns True if newly inserted."""
        metadata = match_json.get("metadata") or {}
        info = match_json.get("info") or {}
        match_id = str(metadata.get("matchId") or "").strip()
        if not match_id:
            return False

        participants = info.get("participants") or []
        if not participants:
            return False

        my_part = next((p for p in participants if p.get("puuid") == my_puuid), None)
        if my_part is None:
            return False

        game_creation = int(info.get("gameCreation") or info.get("gameStartTimestamp") or 0)
        raw_duration = int(info.get("gameDuration") or 0)
        # Older Riot Match-v5 records without gameEndTimestamp store duration in ms.
        if not info.get("gameEndTimestamp") and raw_duration > 100000:
            game_duration = raw_duration // 1000
        else:
            game_duration = raw_duration

        queue_id = int(info.get("queueId") or 0)
        game_mode = str(info.get("gameMode") or "")
        my_team_id = int(my_part.get("teamId") or 100)
        my_win = 1 if my_part.get("win") else 0
        is_remake = 1 if (game_duration < 300 or bool(my_part.get("gameEndedInEarlySurrender"))) else 0
        fetched_at = int(time.time() * 1000)

        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM matches WHERE match_id = ?",
                (match_id,),
            ).fetchone()
            if exists:
                return False

            try:
                normalized_parts: list[dict[str, Any]] = []
                for idx, p in enumerate(participants):
                    raw_puuid = str(p.get("puuid") or "").strip()
                    is_bot = _is_bot_puuid(raw_puuid)
                    team_id = int(p.get("teamId") or 0)
                    champ_id = int(p.get("championId") or 0)
                    stored_puuid = f"BOT_{match_id}_{team_id}_{champ_id}_{idx}" if is_bot else raw_puuid
                    rich = self._extract_rich_fields(p)
                    cs = int(p.get("totalMinionsKilled") or 0) + int(p.get("neutralMinionsKilled") or 0)
                    normalized_parts.append(
                        {
                            "raw": p,
                            "puuid": stored_puuid,
                            "is_bot": is_bot,
                            "team_id": team_id,
                            "champion_id": champ_id,
                            "champion_name": str(p.get("championName") or "Unknown"),
                            "kills": int(p.get("kills") or 0),
                            "deaths": int(p.get("deaths") or 0),
                            "assists": int(p.get("assists") or 0),
                            "win": 1 if p.get("win") else 0,
                            "team_position": str(p.get("teamPosition") or p.get("individualPosition") or ""),
                            "cs": cs,
                            **rich,
                        }
                    )

                scores = compute_match_scores(
                    normalized_parts,
                    game_duration=game_duration,
                    is_remake=bool(is_remake),
                    stats_enriched=True,
                )

                self._conn.execute(
                    """
                    INSERT INTO matches (
                        match_id, game_creation, game_duration, queue_id, game_mode,
                        my_puuid, my_win, my_team_id, my_champion_id, my_champion_name,
                        my_kills, my_deaths, my_assists, is_remake, stats_enriched, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        match_id,
                        game_creation,
                        game_duration,
                        queue_id,
                        game_mode,
                        my_puuid,
                        my_win,
                        my_team_id,
                        int(my_part.get("championId") or 0),
                        str(my_part.get("championName") or "Unknown"),
                        int(my_part.get("kills") or 0),
                        int(my_part.get("deaths") or 0),
                        int(my_part.get("assists") or 0),
                        is_remake,
                        fetched_at,
                    ),
                )

                for np in normalized_parts:
                    p = np["raw"]
                    stored_puuid = np["puuid"]
                    is_bot = np["is_bot"]
                    team_id = np["team_id"]
                    game_name = str(
                        p.get("riotIdGameName") or p.get("summonerName") or ("Bot" if is_bot else "Unknown")
                    ).strip()
                    tag_line = str(p.get("riotIdTagline") or "").strip()
                    riot_id = _format_riot_id(game_name, tag_line)
                    is_me = 1 if (not is_bot and stored_puuid == my_puuid) else 0
                    same_team = 1 if team_id == my_team_id else 0
                    sc = scores.get(stored_puuid, {})

                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO match_participants (
                            match_id, puuid, riot_id, game_name, tag_line,
                            team_id, champion_id, champion_name, kills, deaths, assists,
                            win, team_position, cs, is_me, same_team_as_me, is_bot,
                            total_damage_dealt_to_champions, total_damage_taken,
                            gold_earned, vision_score, champ_level, items_json,
                            multikill_max, perf_score, perf_tag
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            match_id,
                            stored_puuid,
                            riot_id,
                            game_name,
                            tag_line,
                            team_id,
                            np["champion_id"],
                            np["champion_name"],
                            np["kills"],
                            np["deaths"],
                            np["assists"],
                            np["win"],
                            np["team_position"],
                            np["cs"],
                            is_me,
                            same_team,
                            1 if is_bot else 0,
                            np["total_damage_dealt_to_champions"],
                            np["total_damage_taken"],
                            np["gold_earned"],
                            np["vision_score"],
                            np["champ_level"],
                            np["items_json"],
                            np["multikill_max"],
                            float(sc.get("perf_score") or 5.0),
                            str(sc.get("perf_tag") or "normal"),
                        ),
                    )

                    if not is_bot:
                        # Only overwrite current Riot ID when this match is at least as recent as last_seen_at.
                        # This guarantees reverse-chronological backfill never reverts a player to an old nick.
                        self._conn.execute(
                            """
                            INSERT INTO players (
                                puuid, current_game_name, current_tag_line, current_riot_id,
                                first_seen_at, last_seen_at
                            ) VALUES (?, ?, ?, ?, ?, ?)
                            ON CONFLICT(puuid) DO UPDATE SET
                                current_game_name = CASE
                                    WHEN excluded.last_seen_at >= players.last_seen_at THEN excluded.current_game_name
                                    ELSE players.current_game_name
                                END,
                                current_tag_line = CASE
                                    WHEN excluded.last_seen_at >= players.last_seen_at THEN excluded.current_tag_line
                                    ELSE players.current_tag_line
                                END,
                                current_riot_id = CASE
                                    WHEN excluded.last_seen_at >= players.last_seen_at THEN excluded.current_riot_id
                                    ELSE players.current_riot_id
                                END,
                                first_seen_at = MIN(players.first_seen_at, excluded.first_seen_at),
                                last_seen_at = MAX(players.last_seen_at, excluded.last_seen_at)
                            """,
                            (stored_puuid, game_name, tag_line, riot_id, game_creation, game_creation),
                        )

                        self._conn.execute(
                            """
                            INSERT INTO player_aliases (
                                puuid, game_name, tag_line, riot_id,
                                first_seen_at, last_seen_at, match_count
                            ) VALUES (?, ?, ?, ?, ?, ?, 1)
                            ON CONFLICT(puuid, riot_id) DO UPDATE SET
                                first_seen_at = MIN(player_aliases.first_seen_at, excluded.first_seen_at),
                                last_seen_at = MAX(player_aliases.last_seen_at, excluded.last_seen_at),
                                match_count = player_aliases.match_count + 1
                            """,
                            (stored_puuid, game_name, tag_line, riot_id, game_creation, game_creation),
                        )

                self._conn.commit()
                return True
            except Exception:
                self._conn.rollback()
                raise

    def enrich_match_stats(self, match_json: dict[str, Any]) -> bool:
        """Persist rich post-game stats and recalculated scores for an existing match in SQLite."""
        metadata = match_json.get("metadata") or {}
        info = match_json.get("info") or {}
        match_id = str(metadata.get("matchId") or "").strip()
        participants = info.get("participants") or []
        if not match_id or not participants:
            return False

        raw_duration = int(info.get("gameDuration") or 0)
        if not info.get("gameEndTimestamp") and raw_duration > 100000:
            game_duration = raw_duration // 1000
        else:
            game_duration = raw_duration

        with self._lock:
            row = self._conn.execute(
                "SELECT is_remake FROM matches WHERE match_id = ?",
                (match_id,),
            ).fetchone()
            if not row:
                return False
            is_remake = bool(row["is_remake"])

            normalized_parts: list[dict[str, Any]] = []
            for idx, p in enumerate(participants):
                raw_puuid = str(p.get("puuid") or "").strip()
                is_bot = _is_bot_puuid(raw_puuid)
                team_id = int(p.get("teamId") or 0)
                champ_id = int(p.get("championId") or 0)
                stored_puuid = f"BOT_{match_id}_{team_id}_{champ_id}_{idx}" if is_bot else raw_puuid
                rich = self._extract_rich_fields(p)
                cs = int(p.get("totalMinionsKilled") or 0) + int(p.get("neutralMinionsKilled") or 0)
                normalized_parts.append(
                    {
                        "puuid": stored_puuid,
                        "is_bot": is_bot,
                        "team_id": team_id,
                        "champion_id": champ_id,
                        "kills": int(p.get("kills") or 0),
                        "deaths": int(p.get("deaths") or 0),
                        "assists": int(p.get("assists") or 0),
                        "win": 1 if p.get("win") else 0,
                        "team_position": str(p.get("teamPosition") or p.get("individualPosition") or ""),
                        "cs": cs,
                        **rich,
                    }
                )

            scores = compute_match_scores(
                normalized_parts,
                game_duration=game_duration,
                is_remake=is_remake,
                stats_enriched=True,
            )

            try:
                for np in normalized_parts:
                    sc = scores.get(np["puuid"], {})
                    self._conn.execute(
                        """
                        UPDATE match_participants
                        SET
                            team_position = CASE WHEN ? != '' THEN ? ELSE team_position END,
                            cs = ?,
                            total_damage_dealt_to_champions = ?,
                            total_damage_taken = ?,
                            gold_earned = ?,
                            vision_score = ?,
                            champ_level = ?,
                            items_json = ?,
                            multikill_max = ?,
                            perf_score = ?,
                            perf_tag = ?
                        WHERE match_id = ? AND puuid = ?
                        """,
                        (
                            np["team_position"],
                            np["team_position"],
                            np["cs"],
                            np["total_damage_dealt_to_champions"],
                            np["total_damage_taken"],
                            np["gold_earned"],
                            np["vision_score"],
                            np["champ_level"],
                            np["items_json"],
                            np["multikill_max"],
                            float(sc.get("perf_score") or 5.0),
                            str(sc.get("perf_tag") or "normal"),
                            match_id,
                            np["puuid"],
                        ),
                    )
                self._conn.execute(
                    "UPDATE matches SET stats_enriched = 1 WHERE match_id = ?",
                    (match_id,),
                )
                self._conn.commit()
                return True
            except Exception:
                self._conn.rollback()
                raise

    def get_unenriched_match_ids(self, puuid: str | None = None, limit: int = 500) -> list[str]:
        """Return match IDs whose detailed post-game stats have not yet been enriched."""
        safe_limit = max(1, min(5000, int(limit)))
        with self._lock:
            if puuid:
                rows = self._conn.execute(
                    """
                    SELECT m.match_id
                    FROM matches m
                    JOIN match_participants me ON me.match_id = m.match_id AND me.puuid = ?
                    WHERE m.stats_enriched = 0
                    ORDER BY m.game_creation DESC
                    LIMIT ?
                    """,
                    (puuid, safe_limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT match_id FROM matches
                    WHERE stats_enriched = 0
                    ORDER BY game_creation DESC
                    LIMIT ?
                    """,
                    (safe_limit,),
                ).fetchall()
            return [str(r["match_id"]) for r in rows]

    def observe_live_player_alias(self, puuid: str, riot_id: str, now_ms: int | None = None) -> None:
        """Update a known player's latest Riot ID when observed in Spectator-v5."""
        if _is_bot_puuid(puuid) or not riot_id or not riot_id.strip():
            return
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        game_name, tag_line = _split_riot_id(riot_id)
        formatted = _format_riot_id(game_name, tag_line)

        with self._lock:
            row = self._conn.execute(
                "SELECT current_riot_id, last_seen_at FROM players WHERE puuid = ?",
                (puuid,),
            ).fetchone()
            if not row:
                return
            if ts >= int(row["last_seen_at"]) and row["current_riot_id"] != formatted:
                self._conn.execute(
                    """
                    UPDATE players
                    SET current_game_name = ?, current_tag_line = ?, current_riot_id = ?, last_seen_at = ?
                    WHERE puuid = ?
                    """,
                    (game_name, tag_line, formatted, ts, puuid),
                )
            self._conn.execute(
                """
                INSERT INTO player_aliases (
                    puuid, game_name, tag_line, riot_id,
                    first_seen_at, last_seen_at, match_count
                ) VALUES (?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(puuid, riot_id) DO UPDATE SET
                    last_seen_at = MAX(player_aliases.last_seen_at, excluded.last_seen_at)
                """,
                (puuid, game_name, tag_line, formatted, ts, ts),
            )
            self._conn.commit()

    def _previous_names_map(self, puuids: list[str] | None = None) -> dict[str, list[str]]:
        with self._lock:
            if puuids is not None:
                if not puuids:
                    return {}
                placeholders = ",".join("?" for _ in puuids)
                rows = self._conn.execute(
                    f"""
                    SELECT pa.puuid, pa.riot_id, p.current_riot_id, pa.last_seen_at
                    FROM player_aliases pa
                    JOIN players p ON p.puuid = pa.puuid
                    WHERE pa.puuid IN ({placeholders})
                    ORDER BY pa.last_seen_at DESC
                    """,
                    puuids,
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT pa.puuid, pa.riot_id, p.current_riot_id, pa.last_seen_at
                    FROM player_aliases pa
                    JOIN players p ON p.puuid = pa.puuid
                    ORDER BY pa.last_seen_at DESC
                    """
                ).fetchall()

        result: dict[str, list[str]] = {}
        seen: dict[str, set[str]] = {}
        for r in rows:
            puuid = str(r["puuid"])
            alias = str(r["riot_id"])
            current = str(r["current_riot_id"])
            cur_norm = normalize_text(current)
            alias_norm = normalize_text(alias)
            if not alias_norm or alias_norm == cur_norm:
                continue
            bucket = seen.setdefault(puuid, set())
            if alias_norm not in bucket:
                bucket.add(alias_norm)
                result.setdefault(puuid, []).append(alias)
        return result

    def get_overview_stats(self, my_puuid: str) -> dict[str, Any]:
        with self._lock:
            match_row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total_matches,
                    SUM(CASE WHEN me.win = 1 AND m.is_remake = 0 THEN 1 ELSE 0 END) AS wins,
                    SUM(CASE WHEN me.win = 0 AND m.is_remake = 0 THEN 1 ELSE 0 END) AS losses,
                    SUM(CASE WHEN m.is_remake = 1 THEN 1 ELSE 0 END) AS remakes,
                    MIN(m.game_creation) AS oldest_match_at,
                    MAX(m.game_creation) AS newest_match_at
                FROM matches m
                JOIN match_participants me ON me.match_id = m.match_id AND me.puuid = ?
                """,
                (my_puuid,),
            ).fetchone()

            unique_rows = self._conn.execute(
                """
                SELECT DISTINCT mp.puuid AS puuid
                FROM match_participants mp
                JOIN match_participants me ON me.match_id = mp.match_id AND me.puuid = ?
                WHERE mp.puuid != ? AND mp.is_bot = 0
                """,
                (my_puuid, my_puuid),
            ).fetchall()
            encountered_puuids = [str(r["puuid"]) for r in unique_rows]

            repeat_rows = self._conn.execute(
                """
                SELECT mp.puuid, p.current_riot_id, COUNT(*) AS cnt
                FROM match_participants mp
                JOIN match_participants me ON me.match_id = mp.match_id AND me.puuid = ?
                JOIN matches m ON m.match_id = mp.match_id
                JOIN players p ON p.puuid = mp.puuid
                WHERE mp.puuid != ? AND mp.is_bot = 0
                GROUP BY mp.puuid
                HAVING COUNT(*) >= 2
                ORDER BY cnt DESC, MAX(m.game_creation) DESC
                """,
                (my_puuid, my_puuid),
            ).fetchall()

            total_matches = int(match_row["total_matches"] or 0)
            wins = int(match_row["wins"] or 0)
            losses = int(match_row["losses"] or 0)
            remakes = int(match_row["remakes"] or 0)

        prev_map = self._previous_names_map([str(r["puuid"]) for r in repeat_rows])
        nick_changed_repeat = sum(1 for r in repeat_rows if prev_map.get(str(r["puuid"])))

        all_prev_map = self._previous_names_map(encountered_puuids) if encountered_puuids else {}
        nick_changed_total = sum(1 for puuid, names in all_prev_map.items() if puuid != my_puuid and names)

        most_enc = None
        if repeat_rows:
            top = repeat_rows[0]
            most_enc = {
                "puuid": str(top["puuid"]),
                "riot_id": str(top["current_riot_id"]),
                "count": int(top["cnt"]),
            }

        return {
            "total_matches": total_matches,
            "wins": wins,
            "losses": losses,
            "remakes": remakes,
            "win_rate": round((wins / (wins + losses)) * 100, 1) if (wins + losses) else 0.0,
            "oldest_match_at": int(match_row["oldest_match_at"]) if match_row["oldest_match_at"] else None,
            "newest_match_at": int(match_row["newest_match_at"]) if match_row["newest_match_at"] else None,
            "unique_players": len(encountered_puuids),
            "repeat_players": len(repeat_rows),
            "nick_changed_players": nick_changed_total,
            "nick_changed_repeat_players": nick_changed_repeat,
            "most_encountered": most_enc,
        }

    def get_player_history_for_puuids(
        self,
        puuids: list[str],
        my_puuid: str,
        exclude_match_id: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Bulk indexed lookup of all prior encounters for a set of lobby PUUIDs."""
        clean_puuids = [p for p in dict.fromkeys(puuids) if not _is_bot_puuid(p) and p != my_puuid]
        if not clean_puuids:
            return {}

        placeholders = ",".join("?" for _ in clean_puuids)
        params: list[Any] = [my_puuid, *clean_puuids]
        exclude_clause = ""
        if exclude_match_id:
            exclude_clause = "AND m.match_id != ?"
            params.append(exclude_match_id)

        with self._lock:
            player_rows = self._conn.execute(
                f"""
                SELECT puuid, current_game_name, current_tag_line, current_riot_id,
                       first_seen_at, last_seen_at
                FROM players
                WHERE puuid IN ({placeholders})
                """,
                clean_puuids,
            ).fetchall()

            match_rows = self._conn.execute(
                f"""
                SELECT
                    mp.puuid,
                    mp.match_id,
                    m.game_creation,
                    m.game_duration,
                    m.queue_id,
                    me.win AS my_win,
                    m.is_remake,
                    me.champion_id AS my_champion_id,
                    me.champion_name AS my_champion_name,
                    me.team_position AS my_position,
                    me.kills AS my_kills,
                    me.deaths AS my_deaths,
                    me.assists AS my_assists,
                    CASE WHEN mp.team_id = me.team_id THEN 1 ELSE 0 END AS same_team_as_me,
                    mp.team_id,
                    mp.champion_id AS their_champion_id,
                    mp.champion_name AS their_champion_name,
                    mp.kills AS their_kills,
                    mp.deaths AS their_deaths,
                    mp.assists AS their_assists,
                    mp.riot_id AS their_riot_id,
                    mp.team_position AS their_position,
                    mp.cs AS their_cs,
                    mp.total_damage_dealt_to_champions AS their_damage,
                    mp.gold_earned AS their_gold,
                    mp.vision_score AS their_vision,
                    mp.perf_score AS their_perf_score,
                    mp.perf_tag AS their_perf_tag,
                    m.stats_enriched AS stats_enriched
                FROM match_participants mp
                JOIN match_participants me ON me.match_id = mp.match_id AND me.puuid = ?
                JOIN matches m ON m.match_id = mp.match_id
                WHERE mp.puuid IN ({placeholders})
                  AND mp.is_bot = 0
                  {exclude_clause}
                ORDER BY m.game_creation DESC
                """,
                params,
            ).fetchall()

        players_by_puuid = {str(r["puuid"]): dict(r) for r in player_rows}
        prev_names = self._previous_names_map(clean_puuids)

        grouped: dict[str, list[sqlite3.Row]] = {}
        for r in match_rows:
            grouped.setdefault(str(r["puuid"]), []).append(r)

        result: dict[str, dict[str, Any]] = {}
        for puuid in clean_puuids:
            rows = grouped.get(puuid)
            if not rows:
                continue

            my_wins = 0
            my_losses = 0
            remakes = 0
            same_team_count = 0
            same_team_wins = 0
            same_team_losses = 0
            enemy_team_count = 0
            enemy_team_wins = 0
            enemy_team_losses = 0
            sum_k = 0
            sum_d = 0
            sum_a = 0
            sum_score = 0.0
            sum_dmg = 0
            dmg_games = 0
            sum_cs_min = 0.0
            mvp_ace_count = 0
            feed_count = 0
            history_items: list[dict[str, Any]] = []

            for r in rows:
                is_remake = bool(r["is_remake"])
                win = bool(r["my_win"])
                same_team = bool(r["same_team_as_me"])
                tk = int(r["their_kills"] or 0)
                td = int(r["their_deaths"] or 0)
                ta = int(r["their_assists"] or 0)
                tdmg = int(r["their_damage"] or 0)
                tcs = int(r["their_cs"] or 0)
                tscore = round(float(r["their_perf_score"] or 0.0), 1)
                ttag = str(r["their_perf_tag"] or "normal")
                dur = int(r["game_duration"] or 0)
                enriched = bool(r["stats_enriched"])

                sum_k += tk
                sum_d += td
                sum_a += ta
                sum_score += tscore
                sum_cs_min += tcs / max(1.0, dur / 60.0)
                if enriched and tdmg > 0:
                    sum_dmg += tdmg
                    dmg_games += 1
                if not is_remake:
                    if ttag in ("mvp", "ace"):
                        mvp_ace_count += 1
                    elif ttag == "feed":
                        feed_count += 1

                if is_remake:
                    remakes += 1
                elif win:
                    my_wins += 1
                else:
                    my_losses += 1

                if same_team:
                    same_team_count += 1
                    if not is_remake:
                        if win:
                            same_team_wins += 1
                        else:
                            same_team_losses += 1
                else:
                    enemy_team_count += 1
                    if not is_remake:
                        if win:
                            enemy_team_wins += 1
                        else:
                            enemy_team_losses += 1

                history_items.append(
                    {
                        "match_id": str(r["match_id"]),
                        "game_creation": int(r["game_creation"]),
                        "game_duration": dur,
                        "queue_id": int(r["queue_id"]),
                        "queue_label": get_queue_label(int(r["queue_id"])),
                        "same_team": same_team,
                        "their_champion_id": int(r["their_champion_id"]),
                        "their_champion_name": str(r["their_champion_name"]),
                        "their_kills": tk,
                        "their_deaths": td,
                        "their_assists": ta,
                        "their_riot_id": str(r["their_riot_id"]),
                        "their_position": normalize_role(r["their_position"]),
                        "their_cs": tcs,
                        "their_damage": tdmg,
                        "their_gold": int(r["their_gold"] or 0),
                        "their_vision": int(r["their_vision"] or 0),
                        "their_perf_score": tscore,
                        "their_perf_tag": ttag,
                        "their_perf_label": get_tag_label(ttag),
                        "stats_enriched": enriched,
                        "my_champion_id": int(r["my_champion_id"]),
                        "my_champion_name": str(r["my_champion_name"]),
                        "my_position": normalize_role(r["my_position"]),
                        "my_kills": int(r["my_kills"]),
                        "my_deaths": int(r["my_deaths"]),
                        "my_assists": int(r["my_assists"]),
                        "my_win": win,
                        "is_remake": is_remake,
                    }
                )

            n = len(history_items)
            pinfo = players_by_puuid.get(puuid, {})
            cur_riot_id = str(pinfo.get("current_riot_id") or history_items[0]["their_riot_id"])
            main_role = most_common_role(m["their_position"] for m in history_items)
            result[puuid] = {
                "puuid": puuid,
                "current_riot_id": cur_riot_id,
                "previous_names": prev_names.get(puuid, []),
                "main_role": main_role,
                "encounter_count": n,
                "next_encounter_number": n + 1,
                "my_wins": my_wins,
                "my_losses": my_losses,
                "remakes": remakes,
                "win_rate": round((my_wins / (my_wins + my_losses)) * 100, 1) if (my_wins + my_losses) else 0.0,
                "same_team_count": same_team_count,
                "same_team_wins": same_team_wins,
                "same_team_losses": same_team_losses,
                "enemy_team_count": enemy_team_count,
                "enemy_team_wins": enemy_team_wins,
                "enemy_team_losses": enemy_team_losses,
                "avg_kills": round(sum_k / n, 1),
                "avg_deaths": round(sum_d / n, 1),
                "avg_assists": round(sum_a / n, 1),
                "kda_ratio": round((sum_k + sum_a) / max(1, sum_d), 2),
                "avg_perf_score": round(sum_score / n, 1),
                "avg_damage": int(round(sum_dmg / dmg_games)) if dmg_games else 0,
                "avg_cs_per_min": round(sum_cs_min / n, 1),
                "mvp_ace_count": mvp_ace_count,
                "feed_count": feed_count,
                "matches": history_items,
            }

        return result

    def get_all_time_encounters(
        self,
        my_puuid: str,
        search: str = "",
        relation: str = "all",
        min_games: int = 2,
        nick_changed_only: bool = False,
        queue_filter: str = "all",
        sort: str = "games_desc",
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Query all repeatedly encountered players with Unicode-safe alias search and filters."""
        where_parts = ["mp.puuid != ?", "mp.is_bot = 0"]
        params: list[Any] = [my_puuid, my_puuid]

        q_group = (queue_filter or "all").strip().lower()
        if q_group in ("ranked", "ranked_solo", "ranked_flex"):
            ids = sorted(QUEUE_GROUPS[q_group])
            where_parts.append(f"m.queue_id IN ({','.join('?' for _ in ids)})")
            params.extend(ids)
        elif q_group == "normal":
            ids = sorted(QUEUE_GROUPS["normal"])
            where_parts.append(f"m.queue_id IN ({','.join('?' for _ in ids)})")
            params.extend(ids)
        elif q_group == "aram":
            ids = sorted(QUEUE_GROUPS["aram"])
            where_parts.append(f"m.queue_id IN ({','.join('?' for _ in ids)})")
            params.extend(ids)
        elif q_group == "other":
            known = sorted(set().union(*QUEUE_GROUPS.values()))
            where_parts.append(f"m.queue_id NOT IN ({','.join('?' for _ in known)})")
            params.extend(known)

        norm_search = normalize_text(search)
        if norm_search:
            like_val = f"%{norm_search}%"
            where_parts.append(
                """
                (
                    u_norm(p.current_riot_id) LIKE ?
                    OR EXISTS (
                        SELECT 1 FROM player_aliases pa2
                        WHERE pa2.puuid = mp.puuid AND u_norm(pa2.riot_id) LIKE ?
                    )
                )
                """
            )
            params.extend([like_val, like_val])

        where_sql = " AND ".join(where_parts)

        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT
                    mp.puuid,
                    p.current_riot_id,
                    COUNT(*) AS total_games,
                    SUM(CASE WHEN me.win = 1 AND m.is_remake = 0 THEN 1 ELSE 0 END) AS my_wins,
                    SUM(CASE WHEN me.win = 0 AND m.is_remake = 0 THEN 1 ELSE 0 END) AS my_losses,
                    SUM(CASE WHEN m.is_remake = 1 THEN 1 ELSE 0 END) AS remakes,
                    SUM(CASE WHEN mp.team_id = me.team_id THEN 1 ELSE 0 END) AS same_team_games,
                    SUM(CASE WHEN mp.team_id = me.team_id AND me.win = 1 AND m.is_remake = 0 THEN 1 ELSE 0 END) AS same_team_wins,
                    SUM(CASE WHEN mp.team_id = me.team_id AND me.win = 0 AND m.is_remake = 0 THEN 1 ELSE 0 END) AS same_team_losses,
                    SUM(CASE WHEN mp.team_id != me.team_id THEN 1 ELSE 0 END) AS enemy_team_games,
                    SUM(CASE WHEN mp.team_id != me.team_id AND me.win = 1 AND m.is_remake = 0 THEN 1 ELSE 0 END) AS enemy_team_wins,
                    SUM(CASE WHEN mp.team_id != me.team_id AND me.win = 0 AND m.is_remake = 0 THEN 1 ELSE 0 END) AS enemy_team_losses,
                    MAX(m.game_creation) AS last_met_at,
                    MIN(m.game_creation) AS first_met_at,
                    GROUP_CONCAT(mp.champion_name, ',') AS champ_list,
                    GROUP_CONCAT(mp.team_position, ',') AS pos_list,
                    AVG(mp.kills) AS avg_kills,
                    AVG(mp.deaths) AS avg_deaths,
                    AVG(mp.assists) AS avg_assists,
                    SUM(mp.kills) AS sum_kills,
                    SUM(mp.deaths) AS sum_deaths,
                    SUM(mp.assists) AS sum_assists,
                    AVG(mp.perf_score) AS avg_perf_score,
                    AVG(CASE WHEN m.stats_enriched = 1 THEN mp.total_damage_dealt_to_champions ELSE NULL END) AS avg_damage,
                    SUM(CASE WHEN m.is_remake = 0 AND mp.perf_tag IN ('mvp', 'ace') THEN 1 ELSE 0 END) AS mvp_ace_count,
                    SUM(CASE WHEN m.is_remake = 0 AND mp.perf_tag = 'feed' THEN 1 ELSE 0 END) AS feed_count
                FROM match_participants mp
                JOIN match_participants me ON me.match_id = mp.match_id AND me.puuid = ?
                JOIN matches m ON m.match_id = mp.match_id
                JOIN players p ON p.puuid = mp.puuid
                WHERE {where_sql}
                GROUP BY mp.puuid
                HAVING COUNT(*) >= ?
                """,
                [*params, max(1, int(min_games))],
            ).fetchall()

        puuids = [str(r["puuid"]) for r in rows]
        prev_map = self._previous_names_map(puuids)

        rel = (relation or "all").strip().lower()
        items: list[dict[str, Any]] = []
        for r in rows:
            puuid = str(r["puuid"])
            prev_names = prev_map.get(puuid, [])
            same_games = int(r["same_team_games"] or 0)
            enemy_games = int(r["enemy_team_games"] or 0)

            if rel == "teammate" and same_games == 0:
                continue
            if rel == "enemy" and enemy_games == 0:
                continue
            if rel == "only_teammate" and not (same_games > 0 and enemy_games == 0):
                continue
            if rel == "only_enemy" and not (enemy_games > 0 and same_games == 0):
                continue
            if nick_changed_only and not prev_names:
                continue

            wins = int(r["my_wins"] or 0)
            losses = int(r["my_losses"] or 0)
            win_rate = round((wins / (wins + losses)) * 100, 1) if (wins + losses) else 0.0
            sum_k = int(r["sum_kills"] or 0)
            sum_d = int(r["sum_deaths"] or 0)
            sum_a = int(r["sum_assists"] or 0)
            kda_ratio = round((sum_k + sum_a) / max(1, sum_d), 2)

            raw_champs = (r["champ_list"] or "").split(",") if r["champ_list"] else []
            champ_counts = Counter(c for c in raw_champs if c).most_common(3)
            top_champs = [name for name, _ in champ_counts]
            main_role = most_common_role((r["pos_list"] or "").split(","))

            items.append(
                {
                    "puuid": puuid,
                    "current_riot_id": str(r["current_riot_id"]),
                    "previous_names": prev_names,
                    "main_role": main_role,
                    "total_games": int(r["total_games"]),
                    "my_wins": wins,
                    "my_losses": losses,
                    "remakes": int(r["remakes"] or 0),
                    "win_rate": win_rate,
                    "same_team_games": same_games,
                    "same_team_wins": int(r["same_team_wins"] or 0),
                    "same_team_losses": int(r["same_team_losses"] or 0),
                    "enemy_team_games": enemy_games,
                    "enemy_team_wins": int(r["enemy_team_wins"] or 0),
                    "enemy_team_losses": int(r["enemy_team_losses"] or 0),
                    "first_met_at": int(r["first_met_at"]),
                    "last_met_at": int(r["last_met_at"]),
                    "top_champions": top_champs,
                    "top_champions_counts": [n for _, n in champ_counts],
                    "avg_kills": round(float(r["avg_kills"] or 0.0), 1),
                    "avg_deaths": round(float(r["avg_deaths"] or 0.0), 1),
                    "avg_assists": round(float(r["avg_assists"] or 0.0), 1),
                    "kda_ratio": kda_ratio,
                    "avg_perf_score": round(float(r["avg_perf_score"] or 0.0), 1),
                    "avg_damage": int(round(float(r["avg_damage"]))) if r["avg_damage"] is not None else 0,
                    "mvp_ace_count": int(r["mvp_ace_count"] or 0),
                    "feed_count": int(r["feed_count"] or 0),
                }
            )

        sort_key = (sort or "games_desc").strip().lower()
        if sort_key == "recent_desc":
            items.sort(key=lambda x: (x["last_met_at"], x["total_games"]), reverse=True)
        elif sort_key == "winrate_desc":
            items.sort(key=lambda x: (x["win_rate"], x["total_games"]), reverse=True)
        elif sort_key == "winrate_asc":
            items.sort(key=lambda x: (x["win_rate"], -x["total_games"]))
        elif sort_key == "player_score_desc":
            items.sort(key=lambda x: (x["avg_perf_score"], x["kda_ratio"], x["total_games"]), reverse=True)
        elif sort_key == "player_score_asc":
            items.sort(key=lambda x: (x["avg_perf_score"], x["kda_ratio"], -x["total_games"]))
        elif sort_key == "name_asc":
            items.sort(key=lambda x: normalize_text(x["current_riot_id"]))
        else:
            items.sort(key=lambda x: (x["total_games"], x["last_met_at"]), reverse=True)

        total_filtered = len(items)
        safe_offset = max(0, int(offset))
        safe_limit = max(1, min(500, int(limit)))
        sliced = items[safe_offset : safe_offset + safe_limit]

        return {
            "total": total_filtered,
            "limit": safe_limit,
            "offset": safe_offset,
            "items": sliced,
        }

    def get_player_detail(self, puuid: str, my_puuid: str) -> dict[str, Any] | None:
        with self._lock:
            p = self._conn.execute(
                """
                SELECT puuid, current_game_name, current_tag_line, current_riot_id,
                       first_seen_at, last_seen_at
                FROM players
                WHERE puuid = ?
                """,
                (puuid,),
            ).fetchone()
            if not p:
                return None

            aliases = self._conn.execute(
                """
                SELECT riot_id, game_name, tag_line, first_seen_at, last_seen_at, match_count
                FROM player_aliases
                WHERE puuid = ?
                ORDER BY last_seen_at DESC
                """,
                (puuid,),
            ).fetchall()

        hist_map = self.get_player_history_for_puuids([puuid], my_puuid=my_puuid)
        hist = hist_map.get(puuid)
        if not hist:
            return None

        return {
            **hist,
            "first_seen_at": int(p["first_seen_at"]),
            "last_seen_at": int(p["last_seen_at"]),
            "aliases": [dict(a) for a in aliases],
        }

    def get_champion_role_stats(self, champion_ids: list[int]) -> dict[int, dict[str, int]]:
        """Return empirical role counts {champion_id: {role: count}} from stored matches."""
        clean = sorted({int(cid) for cid in champion_ids if cid and int(cid) > 0})
        if not clean:
            return {}
        marks = ",".join("?" for _ in clean)
        out: dict[int, dict[str, int]] = {}
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT champion_id, team_position, COUNT(*) AS cnt
                FROM match_participants
                WHERE champion_id IN ({marks})
                  AND team_position IN ('TOP', 'JUNGLE', 'MIDDLE', 'BOTTOM', 'UTILITY')
                GROUP BY champion_id, team_position
                """,
                clean,
            ).fetchall()
        for r in rows:
            cid = int(r["champion_id"])
            pos = str(r["team_position"])
            out.setdefault(cid, {})[pos] = int(r["cnt"] or 0)
        return out

    def get_player_role_stats(self, puuids: list[str]) -> dict[str, dict[str, int]]:
        """Return empirical role counts {puuid: {role: count}} from stored matches."""
        clean = sorted({str(p) for p in puuids if p and not str(p).startswith("BOT")})
        if not clean:
            return {}
        marks = ",".join("?" for _ in clean)
        out: dict[str, dict[str, int]] = {}
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT puuid, team_position, COUNT(*) AS cnt
                FROM match_participants
                WHERE puuid IN ({marks})
                  AND team_position IN ('TOP', 'JUNGLE', 'MIDDLE', 'BOTTOM', 'UTILITY')
                GROUP BY puuid, team_position
                """,
                clean,
            ).fetchall()
        for r in rows:
            pid = str(r["puuid"])
            pos = str(r["team_position"])
            out.setdefault(pid, {})[pos] = int(r["cnt"] or 0)
        return out

    def get_recent_matches(self, my_puuid: str, limit: int = 10) -> list[dict[str, Any]]:
        safe_limit = max(1, min(50, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT m.match_id, m.game_creation, m.game_duration, m.queue_id, m.game_mode,
                       me.win AS my_win, me.team_id AS my_team_id,
                       me.champion_id AS my_champion_id, me.champion_name AS my_champion_name,
                       me.team_position AS my_position,
                       me.kills AS my_kills, me.deaths AS my_deaths, me.assists AS my_assists,
                       m.is_remake
                FROM matches m
                JOIN match_participants me ON me.match_id = m.match_id AND me.puuid = ?
                ORDER BY m.game_creation DESC
                LIMIT ?
                """,
                (my_puuid, safe_limit),
            ).fetchall()
            repeat_counts: dict[str, int] = {}
            ids = [str(r["match_id"]) for r in rows]
            if ids:
                marks = ",".join("?" for _ in ids)
                for rc in self._conn.execute(
                    f"""
                    SELECT p.match_id AS match_id, COUNT(DISTINCT p.puuid) AS n
                    FROM match_participants p
                    WHERE p.match_id IN ({marks})
                      AND p.puuid != ?
                      AND p.puuid NOT LIKE 'BOT%'
                      AND EXISTS (
                        SELECT 1 FROM match_participants q
                        JOIN match_participants mq ON mq.match_id = q.match_id AND mq.puuid = ?
                        WHERE q.puuid = p.puuid AND q.match_id != p.match_id
                      )
                    GROUP BY p.match_id
                    """,
                    (*ids, my_puuid, my_puuid),
                ).fetchall():
                    repeat_counts[str(rc["match_id"])] = int(rc["n"])
            return [
                {
                    "repeat_count": repeat_counts.get(str(r["match_id"]), 0),
                    "match_id": str(r["match_id"]),
                    "game_creation": int(r["game_creation"]),
                    "game_duration": int(r["game_duration"]),
                    "queue_id": int(r["queue_id"]),
                    "queue_label": get_queue_label(int(r["queue_id"])),
                    "my_win": bool(r["my_win"]),
                    "my_team_id": int(r["my_team_id"]),
                    "my_champion_id": int(r["my_champion_id"]),
                    "my_champion_name": str(r["my_champion_name"]),
                    "my_position": normalize_role(r["my_position"]),
                    "my_kills": int(r["my_kills"]),
                    "my_deaths": int(r["my_deaths"]),
                    "my_assists": int(r["my_assists"]),
                    "is_remake": bool(r["is_remake"]),
                }
                for r in rows
            ]

    def get_match_with_participants(self, match_id: str | None, my_puuid: str) -> dict[str, Any] | None:
        with self._lock:
            if match_id:
                match_row = self._conn.execute(
                    """
                    SELECT m.*, me.win AS perspective_win
                    FROM matches m
                    JOIN match_participants me ON me.match_id = m.match_id AND me.puuid = ?
                    WHERE m.match_id = ?
                    """,
                    (my_puuid, match_id),
                ).fetchone()
            else:
                match_row = self._conn.execute(
                    """
                    SELECT m.*, me.win AS perspective_win
                    FROM matches m
                    JOIN match_participants me ON me.match_id = m.match_id AND me.puuid = ?
                    ORDER BY m.game_creation DESC
                    LIMIT 1
                    """,
                    (my_puuid,),
                ).fetchone()
            if not match_row:
                return None

            participants = self._conn.execute(
                """
                SELECT * FROM match_participants
                WHERE match_id = ?
                ORDER BY team_id ASC, (puuid = ?) DESC, kills DESC
                """,
                (match_row["match_id"], my_puuid),
            ).fetchall()

        match_dict = dict(match_row)
        match_dict["my_win"] = match_dict.pop("perspective_win")
        return {
            "match": match_dict,
            "participants": [dict(p) for p in participants],
        }

    def get_oldest_match_creation(self, my_puuid: str) -> int | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT MIN(m.game_creation) AS oldest
                FROM matches m
                JOIN match_participants me ON me.match_id = m.match_id AND me.puuid = ?
                """,
                (my_puuid,),
            ).fetchone()
            return int(row["oldest"]) if row and row["oldest"] else None

    def get_full_match_scoreboard(
        self,
        match_id: str,
        account_puuid: str | None = None,
        focus_puuid: str | None = None,
    ) -> dict[str, Any] | None:
        """Load complete 10-player post-game scoreboard with scores, shares, items, and encounter counts."""
        with self._lock:
            match_row = self._conn.execute(
                "SELECT * FROM matches WHERE match_id = ?",
                (match_id,),
            ).fetchone()
            if not match_row:
                return None

            raw_parts = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM match_participants WHERE match_id = ?",
                    (match_id,),
                ).fetchall()
            ]
            if not raw_parts:
                return None

            non_bot_puuids = [str(p["puuid"]) for p in raw_parts if not p.get("is_bot")]
            current_ids: dict[str, str] = {}
            if non_bot_puuids:
                ph = ",".join("?" for _ in non_bot_puuids)
                for pr in self._conn.execute(
                    f"SELECT puuid, current_riot_id FROM players WHERE puuid IN ({ph})",
                    non_bot_puuids,
                ).fetchall():
                    current_ids[str(pr["puuid"])] = str(pr["current_riot_id"])

            enc_counts: dict[str, int] = {}
            if account_puuid and non_bot_puuids:
                ph = ",".join("?" for _ in non_bot_puuids)
                for er in self._conn.execute(
                    f"""
                    SELECT mp.puuid, COUNT(*) AS cnt
                    FROM match_participants mp
                    JOIN match_participants me ON me.match_id = mp.match_id AND me.puuid = ?
                    WHERE mp.puuid IN ({ph}) AND mp.is_bot = 0
                    GROUP BY mp.puuid
                    """,
                    [account_puuid, *non_bot_puuids],
                ).fetchall():
                    enc_counts[str(er["puuid"])] = int(er["cnt"] or 0)

        prev_map = self._previous_names_map(non_bot_puuids) if non_bot_puuids else {}
        game_duration = int(match_row["game_duration"] or 0)
        is_remake = bool(match_row["is_remake"])
        stats_enriched = bool(match_row["stats_enriched"])

        scores = compute_match_scores(
            raw_parts,
            game_duration=game_duration,
            is_remake=is_remake,
            stats_enriched=stats_enriched,
        )

        blue_players: list[dict[str, Any]] = []
        red_players: list[dict[str, Any]] = []
        blue_win = False
        red_win = False

        for p in raw_parts:
            puuid = str(p["puuid"])
            tid = int(p["team_id"] or 100)
            win = bool(p["win"])
            if tid == 100:
                blue_win = win
            else:
                red_win = win

            sc = scores.get(puuid, {})
            try:
                items_raw = json.loads(p.get("items_json") or "[]")
                if not isinstance(items_raw, list):
                    items_raw = []
            except Exception:
                items_raw = []
            items = [int(x or 0) for x in (items_raw + [0] * 7)[:7]]

            entry = {
                "puuid": puuid,
                "riot_id": current_ids.get(puuid) or str(p["riot_id"]),
                "match_riot_id": str(p["riot_id"]),
                "previous_names": prev_map.get(puuid, []),
                "team_id": tid,
                "champion_id": int(p["champion_id"] or 0),
                "champion_name": str(p["champion_name"] or "Unknown"),
                "champ_level": int(p.get("champ_level") or 0),
                "team_position": normalize_role(p.get("team_position")),
                "role_label": sc.get("role_label", ""),
                "kills": int(p["kills"] or 0),
                "deaths": int(p["deaths"] or 0),
                "assists": int(p["assists"] or 0),
                "cs": int(p.get("cs") or 0),
                "cs_per_min": sc.get("cs_per_min", 0.0),
                "total_damage_dealt_to_champions": int(p.get("total_damage_dealt_to_champions") or 0),
                "total_damage_taken": int(p.get("total_damage_taken") or 0),
                "gold_earned": int(p.get("gold_earned") or 0),
                "vision_score": int(p.get("vision_score") or 0),
                "items": items,
                "multikill_max": int(p.get("multikill_max") or 0),
                "win": win,
                "is_bot": bool(p.get("is_bot")),
                "is_me": bool(account_puuid and puuid == account_puuid),
                "is_focused": bool(focus_puuid and puuid == focus_puuid),
                "encounter_count": enc_counts.get(puuid, 0),
                "kda_ratio": sc.get("kda_ratio", 0.0),
                "is_perfect_kda": sc.get("is_perfect_kda", False),
                "kp_pct": sc.get("kp_pct", 0.0),
                "damage_share_pct": sc.get("damage_share_pct", 0.0),
                "damage_pct_of_max": sc.get("damage_pct_of_max", 0.0),
                "gold_share_pct": sc.get("gold_share_pct", 0.0),
                "perf_score": sc.get("perf_score", 5.0),
                "perf_rank": sc.get("perf_rank", 0),
                "perf_tag": sc.get("perf_tag", "normal"),
                "perf_label": sc.get("perf_label", ""),
            }

            if tid == 100:
                blue_players.append(entry)
            else:
                red_players.append(entry)

        sort_role = lambda x: (get_role_sort_key(x["team_position"]), -x["perf_score"])
        blue_players.sort(key=sort_role)
        red_players.sort(key=sort_role)

        def _team_summary(players: list[dict[str, Any]], team_id: int, win: bool) -> dict[str, Any]:
            return {
                "team_id": team_id,
                "team_label": "Mavi Takım" if team_id == 100 else "Kırmızı Takım",
                "win": win,
                "total_kills": sum(p["kills"] for p in players),
                "total_deaths": sum(p["deaths"] for p in players),
                "total_assists": sum(p["assists"] for p in players),
                "total_damage": sum(p["total_damage_dealt_to_champions"] for p in players),
                "total_gold": sum(p["gold_earned"] for p in players),
                "players": players,
            }

        account_win = None
        if account_puuid:
            acc_p = next((p for p in raw_parts if str(p["puuid"]) == account_puuid), None)
            if acc_p is not None:
                account_win = bool(acc_p["win"])

        return {
            "match_id": str(match_row["match_id"]),
            "game_creation": int(match_row["game_creation"] or 0),
            "game_duration": game_duration,
            "queue_id": int(match_row["queue_id"] or 0),
            "queue_label": get_queue_label(int(match_row["queue_id"] or 0)),
            "game_mode": str(match_row["game_mode"] or ""),
            "is_remake": is_remake,
            "stats_enriched": stats_enriched,
            "account_puuid": account_puuid,
            "account_win": account_win,
            "focus_puuid": focus_puuid,
            "blue_team": _team_summary(blue_players, 100, blue_win),
            "red_team": _team_summary(red_players, 200, red_win),
        }

    def get_stored_game_for_player(
        self,
        match_id: str,
        puuid: str,
        ddragon: Any = None,
    ) -> dict[str, Any] | None:
        """Return an extract_game()-shaped row from SQLite if the match is enriched and includes puuid."""
        with self._lock:
            match_row = self._conn.execute(
                """
                SELECT match_id, game_creation, game_duration, queue_id, game_mode,
                       is_remake, stats_enriched
                FROM matches
                WHERE match_id = ?
                """,
                (match_id,),
            ).fetchone()
            if not match_row or not match_row["stats_enriched"]:
                return None

            raw_parts = self._conn.execute(
                "SELECT * FROM match_participants WHERE match_id = ?",
                (match_id,),
            ).fetchall()
            if not raw_parts:
                return None

            parts = [dict(r) for r in raw_parts]

        me = next((p for p in parts if str(p.get("puuid") or "") == puuid), None)
        if not me:
            return None

        duration = int(match_row["game_duration"] or 0)
        remake = bool(match_row["is_remake"])
        team_id = int(me.get("team_id") or 100)
        team = [p for p in parts if int(p.get("team_id") or 100) == team_id]
        team_kills = sum(int(p.get("kills") or 0) for p in team)
        team_damage = sum(int(p.get("total_damage_dealt_to_champions") or 0) for p in team)
        k = int(me.get("kills") or 0)
        d = int(me.get("deaths") or 0)
        a = int(me.get("assists") or 0)
        cs = int(me.get("cs") or 0)
        dmg = int(me.get("total_damage_dealt_to_champions") or 0)
        mins = max(duration / 60.0, 1.0)
        champ_id = int(me.get("champion_id") or 0)
        raw_name = str(me.get("champion_name") or "")
        champ_name = ddragon.by_id(champ_id, raw_name)["name"] if ddragon is not None else raw_name
        scores = compute_match_scores(parts, duration, remake, stats_enriched=True)
        sc = scores.get(puuid) or {}
        multikill_max = int(me.get("multikill_max") or 0)

        return {
            "match_id": str(match_row["match_id"]),
            "queue_id": int(match_row["queue_id"] or 0),
            "game_mode": match_row["game_mode"],
            "creation": int(match_row["game_creation"] or 0),
            "duration": duration,
            "remake": remake,
            "win": bool(me.get("win")),
            "champion_id": champ_id,
            "champion_name": champ_name,
            "role": str(me.get("team_position") or ""),
            "kills": k,
            "deaths": d,
            "assists": a,
            "cs_per_min": round(cs / mins, 1),
            "vision_per_min": round(int(me.get("vision_score") or 0) / mins, 2),
            "gold_per_min": round(int(me.get("gold_earned") or 0) / mins),
            "damage_share": round((dmg / team_damage) if team_damage else 0.0, 3),
            "kill_participation": round(((k + a) / team_kills) if team_kills else 0.0, 3),
            "first_blood": False,
            "multikill_penta": 1 if multikill_max >= 5 else 0,
            "multikill_quadra": 1 if multikill_max == 4 else 0,
            "perf_score": float(sc.get("perf_score") or me.get("perf_score") or 5.0),
            "perf_tag": str(sc.get("perf_tag") or me.get("perf_tag") or "normal"),
            "perf_rank": int(sc.get("perf_rank") or 0),
        }
