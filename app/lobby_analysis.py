"""Background analysis of the last N games of every player in a live lobby.

Fetches matches breadth-first in waves (newest game for every player first,
then 2nd newest, ...), prioritizes previously-met same-team players, reuses
enriched SQLite matches and shared match payloads to save Riot API quota, and
recomputes each player's card summary after every single fetched match.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import Counter
from typing import Any

from app.constants import get_region_for_platform
from app.riot_client import RiotApiError, RiotApiKeyExpiredError
from app.roles import normalize_role
from app.scoring import compute_match_scores

logger = logging.getLogger("lol-history.analysis")

GAMES_PER_PLAYER = 10
PLAYER_CACHE_TTL_SEC = 30 * 60
MATCH_CACHE_TTL_SEC = 30 * 60
MAX_MATCH_CACHE = 400
MAX_JOBS = 6
WAVE_WORKERS = 2

ROLE_LABELS = {
    "TOP": "Top",
    "JUNGLE": "Jungle",
    "MIDDLE": "Mid",
    "BOTTOM": "ADC",
    "UTILITY": "Support",
}


def _safe_div(a: float, b: float) -> float:
    return a / b if b else 0.0


def extract_game(match: dict[str, Any], puuid: str, ddragon: Any = None) -> dict[str, Any] | None:
    """Reduce a Match-v5 payload to the single player's relevant stats (None if unusable)."""
    info = match.get("info") or {}
    parts = info.get("participants") or []
    me = next((p for p in parts if p.get("puuid") == puuid), None)
    if not me:
        return None
    duration = int(info.get("gameDuration") or 0)
    if info.get("gameDuration") and duration > 100000:  # legacy ms timestamps
        duration //= 1000
    remake = duration < 300 or bool(me.get("gameEndedInEarlySurrender"))
    team_id = me.get("teamId")
    team = [p for p in parts if p.get("teamId") == team_id]
    team_kills = sum(int(p.get("kills") or 0) for p in team)
    team_damage = sum(int(p.get("totalDamageDealtToChampions") or 0) for p in team)
    k, d, a = (int(me.get(x) or 0) for x in ("kills", "deaths", "assists"))
    cs = int(me.get("totalMinionsKilled") or 0) + int(me.get("neutralMinionsKilled") or 0)
    mins = max(duration / 60.0, 1.0)
    champ_id = int(me.get("championId") or 0)
    raw_champ = me.get("championName") or ""
    champ_name = ddragon.by_id(champ_id, raw_champ)["name"] if ddragon is not None else raw_champ
    scores = compute_match_scores(parts, duration, remake, stats_enriched=True)
    sc = scores.get(puuid) or {}
    return {
        "match_id": (match.get("metadata") or {}).get("matchId"),
        "queue_id": int(info.get("queueId") or 0),
        "game_mode": info.get("gameMode"),
        "creation": int(info.get("gameCreation") or 0),
        "duration": duration,
        "remake": remake,
        "win": bool(me.get("win")),
        "champion_id": champ_id,
        "champion_name": champ_name,
        "role": me.get("teamPosition") or me.get("individualPosition") or "",
        "kills": k,
        "deaths": d,
        "assists": a,
        "cs_per_min": round(cs / mins, 1),
        "vision_per_min": round(int(me.get("visionScore") or 0) / mins, 2),
        "gold_per_min": round(int(me.get("goldEarned") or 0) / mins),
        "damage_share": round(_safe_div(int(me.get("totalDamageDealtToChampions") or 0), team_damage), 3),
        "kill_participation": round(_safe_div(k + a, team_kills), 3),
        "first_blood": bool(me.get("firstBloodKill")),
        "multikill_penta": int(me.get("pentaKills") or 0),
        "multikill_quadra": int(me.get("quadraKills") or 0),
        "perf_score": float(sc.get("perf_score") or 5.0),
        "perf_tag": str(sc.get("perf_tag") or "normal"),
        "perf_rank": int(sc.get("perf_rank") or 0),
    }


def summarize_games(games: list[dict[str, Any]], current_champion: str, current_champion_id: int) -> dict[str, Any]:
    """Aggregate per-game rows (newest first) into stats and concise Blitz/OP.GG-style tags."""
    played = [g for g in games if not g["remake"]]
    n = len(played)
    if n == 0:
        return {
            "games": len(games),
            "valid_games": 0,
            "avg_score": 0.0,
            "traits": [],
            "recent": [
                {
                    "win": g["win"],
                    "remake": g["remake"],
                    "champion": g["champion_name"],
                    "k": g["kills"],
                    "d": g["deaths"],
                    "a": g["assists"],
                    "queue_id": g["queue_id"],
                    "creation": g["creation"],
                    "perf_score": round(float(g.get("perf_score") or 5.0), 1),
                    "perf_tag": str(g.get("perf_tag") or "normal"),
                }
                for g in games
            ],
        }

    wins = sum(1 for g in played if g["win"])
    kills = sum(g["kills"] for g in played)
    deaths = sum(g["deaths"] for g in played)
    assists = sum(g["assists"] for g in played)
    kda = (kills + assists) / max(deaths, 1)
    avg = lambda key: round(sum(g[key] for g in played) / n, 2)

    avg_score = round(sum(float(g.get("perf_score") or 5.0) for g in played) / n, 1)
    mvp_count = sum(1 for g in played if g.get("perf_tag") == "mvp")
    ace_count = sum(1 for g in played if g.get("perf_tag") == "ace")
    feed_count = sum(1 for g in played if g.get("perf_tag") == "feed")

    streak_type = played[0]["win"]
    streak = 0
    for g in played:
        if g["win"] == streak_type:
            streak += 1
        else:
            break

    champs = Counter(g["champion_name"] for g in played if g["champion_name"])
    roles = Counter(r for g in played if (r := normalize_role(g["role"])))
    main_role_code = roles.most_common(1)[0][0] if roles else ""
    main_role = ROLE_LABELS.get(main_role_code, "") if main_role_code else ""
    cur_games = sum(1 for g in played if g["champion_id"] == current_champion_id or g["champion_name"] == current_champion)
    cur_wins = sum(
        1 for g in played
        if (g["champion_id"] == current_champion_id or g["champion_name"] == current_champion) and g["win"]
    )
    champ_wr = round(cur_wins / cur_games * 100) if cur_games > 0 else None
    top_champ, top_champ_n = (champs.most_common(1)[0] if champs else ("", 0))
    summoners_rift = [g for g in played if g["game_mode"] in ("CLASSIC", None) or g["queue_id"] in (400, 420, 430, 440, 490, 480)]
    cs_games = [g for g in summoners_rift if g["role"] != "UTILITY"] or []
    avg_cs = round(sum(g["cs_per_min"] for g in cs_games) / len(cs_games), 1) if cs_games else 0.0
    avg_deaths = deaths / n
    pentas = sum(g["multikill_penta"] for g in played)
    quadras = sum(g["multikill_quadra"] for g in played)
    first_bloods = sum(1 for g in played if g["first_blood"])
    avg_dmg = avg("damage_share")
    avg_kp = avg("kill_participation")
    avg_vision = avg("vision_per_min")
    avg_duration_min = round(sum(g["duration"] for g in played) / n / 60, 1)

    traits: list[dict[str, str]] = []

    def add(kind: str, label: str, detail: str = "") -> None:
        traits.append({"kind": kind, "label": label, "detail": detail or label})

    if streak >= 3:
        add(
            "good" if streak_type else "bad",
            f"{streak}{'W' if streak_type else 'L'} Streak",
            f"{'Won' if streak_type else 'Lost'} the last {streak} games in a row",
        )
    if n >= 4 and wins / n >= 0.7:
        add("good", f"Hot {wins}W-{n - wins}L", f"{round(wins / n * 100)}% win rate over the last {n} games")
    elif n >= 4 and wins / n <= 0.3:
        add("bad", f"Cold {wins}W-{n - wins}L", f"{round(wins / n * 100)}% win rate over the last {n} games")
    if cur_games == 0 and n >= 3:
        add("bad", "First-Time", f"{current_champion or 'This champion'} not played in the last {n} games")
    elif cur_games >= 5:
        add("good", f"Main {cur_games}/{n}", f"{current_champion}: {cur_games} games in last {n}, {cur_wins}W")
    elif cur_games >= 3:
        add("info", f"{current_champion} {cur_games}/{n}", f"{current_champion}: {cur_games} games in last {n}, {cur_wins}W")
    top_champ_ids = {g["champion_id"] for g in played if g["champion_name"] == top_champ and g["champion_id"]}
    is_same_as_current = (
        top_champ == current_champion
        or (bool(current_champion_id) and current_champion_id in top_champ_ids)
    )
    if top_champ_n >= 6 and not is_same_as_current:
        add("info", f"OTP: {top_champ}", f"Played {top_champ} {top_champ_n} times in the last {n} games")
    if mvp_count >= 2:
        add("good", f"{mvp_count}× MVP", f"Match MVP {mvp_count} times in the last {n} games")
    if feed_count >= 3:
        add("bad", f"{feed_count}× Feed", f"Low-impact performance {feed_count} times in the last {n} games")
    if n >= 2 and avg_deaths >= 8:
        add("bad", f"High Deaths ({avg_deaths:.1f})", f"Averages {avg_deaths:.1f} deaths per game")
    elif avg_deaths <= 3 and n >= 4:
        add("good", f"Low Deaths ({avg_deaths:.1f})", f"Averages {avg_deaths:.1f} deaths per game")
    if n >= 2 and avg_dmg >= 0.27:
        add("good", f"{round(avg_dmg * 100)}% DMG", f"Deals an average of {round(avg_dmg * 100)}% of team damage")
    if n >= 2 and avg_kp >= 0.65:
        add("good", f"{round(avg_kp * 100)}% KP", f"High kill participation ({round(avg_kp * 100)}%)")
    elif avg_kp <= 0.4 and n >= 4:
        add("bad", f"Low KP {round(avg_kp * 100)}%", f"Low kill participation ({round(avg_kp * 100)}%)")
    if n >= 2 and avg_cs >= 7.5:
        add("good", f"{avg_cs} CS/m", f"High farm average ({avg_cs} CS/min)")
    if n >= 2 and avg_vision >= 1.6:
        add("good", f"Vision {avg_vision}", f"High vision score ({avg_vision}/min)")
    elif avg_vision < 0.5 and n >= 4:
        add("bad", "Low Vision", f"Very low vision score ({avg_vision}/min)")
    if pentas:
        add("good", f"{pentas}× Penta", f"{pentas} Pentakill(s) in the last {n} games")
    elif quadras:
        add("good", f"{quadras}× Quadra", f"{quadras} Quadra Kill(s) in the last {n} games")
    if first_bloods >= 3:
        add("info", f"{first_bloods}× First Blood", f"Aggressive early game: {first_bloods} first bloods")
    if len(roles) >= 4 and n >= 6:
        add("info", "Autofill", "Played 4+ different roles in recent games")

    return {
        "games": len(games),
        "valid_games": n,
        "wins": wins,
        "losses": n - wins,
        "winrate": round(wins / n * 100),
        "avg_score": avg_score,
        "mvp_count": mvp_count,
        "ace_count": ace_count,
        "feed_count": feed_count,
        "main_role": main_role,
        "main_role_code": main_role_code,
        "cur_wins": cur_wins,
        "champ_wr": champ_wr,
        "kda": round(kda, 2),
        "avg_kills": round(kills / n, 1),
        "avg_deaths": round(avg_deaths, 1),
        "avg_assists": round(assists / n, 1),
        "cs_per_min": avg_cs,
        "vision_per_min": avg_vision,
        "damage_share": round(avg_dmg * 100),
        "kill_participation": round(avg_kp * 100),
        "gold_per_min": round(sum(g["gold_per_min"] for g in played) / n),
        "avg_duration_min": avg_duration_min,
        "streak": streak,
        "streak_win": bool(streak_type),
        "current_champion_games": cur_games,
        "top_champions": [{"name": c, "games": cnt} for c, cnt in champs.most_common(3)],
        "roles": [{"role": ROLE_LABELS.get(r, r), "games": cnt} for r, cnt in roles.most_common(3)],
        "traits": traits,
        "recent": [
            {
                "win": g["win"],
                "remake": g["remake"],
                "champion": g["champion_name"],
                "k": g["kills"],
                "d": g["deaths"],
                "a": g["assists"],
                "queue_id": g["queue_id"],
                "creation": g["creation"],
                "perf_score": round(float(g.get("perf_score") or 5.0), 1),
                "perf_tag": str(g.get("perf_tag") or "normal"),
            }
            for g in games
        ],
    }


def _fetch_priority_key(p: dict[str, Any]) -> tuple[int, int, int, int]:
    """Order players within each wave: prior same-team -> any recognized -> teammates -> enemies -> self."""
    return (
        0 if p.get("met_same_team_before") else 1,
        0 if p.get("is_recognized") else 1,
        0 if (p.get("is_my_team") and not p.get("is_me")) else (1 if not p.get("is_my_team") else 2),
        int(p.get("team_id") or 100),
    )


class LobbyAnalyzer:
    def __init__(self, riot: Any, ddragon: Any, db: Any = None) -> None:
        self.riot = riot
        self.ddragon = ddragon
        self.db = db
        self._jobs: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # puuid -> (monotonic ts, list of per-game rows newest-first)
        self._player_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        # match_id -> (monotonic ts, raw Riot Match-v5 payload)
        self._match_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._inflight_matches: dict[str, asyncio.Future[dict[str, Any]]] = {}

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        job = self._jobs.get(job_id)
        if not job:
            return None
        out = self._public(job)
        if job["status"] == "running" and hasattr(self.riot, "get_rate_limit_wait_sec"):
            out["rate_limit_wait_sec"] = int(self.riot.get_rate_limit_wait_sec() or 0)
        else:
            out["rate_limit_wait_sec"] = 0
        return out

    @staticmethod
    def _public(job: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in job.items() if not k.startswith("_")}

    def start(self, lobby: dict[str, Any], platform: str) -> dict[str, Any]:
        game_id = str(lobby.get("game_id") or "")
        for job in self._jobs.values():
            if job.get("platform") == platform and job["game_id"] == game_id and job["status"] in ("running", "done"):
                return self.get_job(job["job_id"]) or self._public(job)

        players: list[dict[str, Any]] = []
        for p in list(lobby.get("blue_team") or []) + list(lobby.get("red_team") or []):
            is_skipped = bool(p.get("is_bot") or not p.get("puuid"))
            champ_loading = p.get("champion_loading") or (
                self.ddragon.by_id(p.get("champion_id"), p.get("champion_name")).get("loading_url", "")
                if self.ddragon
                else ""
            )
            enc = p.get("encounter") or {}
            players.append(
                {
                    "puuid": p.get("puuid") or "",
                    "riot_id": p.get("riot_id"),
                    "team_id": p.get("team_id"),
                    "is_my_team": bool(p.get("is_my_team")),
                    "champion_id": p.get("champion_id"),
                    "champion_name": p.get("champion_name"),
                    "champion_icon": p.get("champion_icon"),
                    "champion_loading": champ_loading,
                    "role": normalize_role(p.get("role") or p.get("team_position")),
                    "role_estimated": bool(p.get("role_estimated")),
                    "is_me": bool(p.get("is_me")),
                    "is_bot": bool(p.get("is_bot")),
                    "is_recognized": bool(p.get("is_recognized")),
                    "met_same_team_before": bool(p.get("met_same_team_before") or int(enc.get("same_team_count") or 0) > 0),
                    "encounter": p.get("encounter"),
                    "status": "skipped" if is_skipped else "pending",
                    "games_fetched": 0,
                    "games_total": 0 if is_skipped else GAMES_PER_PLAYER,
                    "summary": None,
                    "error": None,
                }
            )
        pending_count = sum(1 for p in players if p["status"] == "pending")
        job_id = uuid.uuid4().hex[:12]
        job: dict[str, Any] = {
            "job_id": job_id,
            "platform": platform,
            "game_id": game_id,
            "queue_label": lobby.get("queue_label"),
            "is_preview": bool(lobby.get("is_preview")),
            "my_team_id": int(lobby.get("my_team_id") or 100),
            "recognized_count": int(lobby.get("recognized_count") or 0),
            "same_team_recognized_count": int(lobby.get("same_team_recognized_count") or 0),
            "status": "running",
            "error": None,
            "created_at": int(time.time() * 1000),
            "total": pending_count,
            "done": 0,
            "wave": 0,
            "max_waves": GAMES_PER_PLAYER,
            "total_games_fetched": 0,
            "total_games_target": pending_count * GAMES_PER_PLAYER,
            "queued_requests": 0,
            "rate_limit_wait_sec": 0,
            "players": players,
        }
        self._jobs[job_id] = job
        while len(self._jobs) > MAX_JOBS:
            oldest = min(self._jobs, key=lambda k: self._jobs[k]["created_at"])
            self._jobs.pop(oldest, None)
            self._tasks.pop(oldest, None)
        self._tasks[job_id] = asyncio.create_task(self._run(job, platform))
        return self._public(job)

    async def _fetch_match_cached(self, match_id: str, region: str) -> dict[str, Any]:
        """Fetch a Match-v5 payload once, reusing TTL cache and deduplicating concurrent requests."""
        cached = self._match_cache.get(match_id)
        if cached and time.monotonic() - cached[0] < MATCH_CACHE_TTL_SEC:
            return cached[1]

        inflight = self._inflight_matches.get(match_id)
        if inflight is not None:
            return await inflight

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._inflight_matches[match_id] = fut
        try:
            data = await self.riot.get_match(match_id, region, priority=True)
            self._match_cache[match_id] = (time.monotonic(), data)
            if len(self._match_cache) > MAX_MATCH_CACHE:
                oldest = min(self._match_cache, key=lambda k: self._match_cache[k][0])
                self._match_cache.pop(oldest, None)
            if not fut.done():
                fut.set_result(data)
            return data
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
            raise
        finally:
            self._inflight_matches.pop(match_id, None)

    async def _run(self, job: dict[str, Any], platform: str) -> None:
        region = get_region_for_platform(platform)
        active = [p for p in job["players"] if p["status"] == "pending"]
        prioritized = sorted(active, key=_fetch_priority_key)
        player_ids: dict[str, list[str]] = {}
        player_slots: dict[str, dict[int, dict[str, Any] | None]] = {}

        def sync_totals() -> None:
            job["total_games_target"] = sum(
                int(p.get("games_total") or 0)
                for p in job["players"]
                if p["status"] not in ("skipped", "error")
            )
            job["total_games_fetched"] = sum(
                int(p.get("games_fetched") or 0)
                for p in job["players"]
                if p["status"] not in ("skipped", "error")
            )

        def recompute_player(p: dict[str, Any], *, cache_if_done: bool = True) -> None:
            puuid = p["puuid"]
            slots = player_slots.get(puuid, {})
            ordered = [slots[i] for i in sorted(slots) if slots[i] is not None]
            p["games_fetched"] = len(slots)
            p["summary"] = summarize_games(ordered, p["champion_name"] or "", int(p["champion_id"] or 0))
            if not p.get("role") and p["summary"].get("main_role_code"):
                p["role"] = p["summary"]["main_role_code"]
                p["role_estimated"] = True
            if p["status"] not in ("done", "error", "skipped") and p["games_fetched"] >= int(p.get("games_total") or 0):
                p["status"] = "done"
                job["done"] += 1
                if cache_if_done:
                    self._player_cache[puuid] = (time.monotonic(), ordered)
                    if len(self._player_cache) > 200:
                        oldest = min(self._player_cache, key=lambda k: self._player_cache[k][0])
                        self._player_cache.pop(oldest, None)
            sync_totals()

        try:
            # Stage 0: Instant completion for players already fresh in _player_cache.
            need_ids: list[dict[str, Any]] = []
            now_mono = time.monotonic()
            for p in prioritized:
                puuid = p["puuid"]
                cached = self._player_cache.get(puuid)
                if cached and now_mono - cached[0] < PLAYER_CACHE_TTL_SEC:
                    games = cached[1]
                    p["games_total"] = len(games)
                    player_slots[puuid] = {i: g for i, g in enumerate(games)}
                    recompute_player(p, cache_if_done=False)
                else:
                    need_ids.append(p)

            # Stage 1: Match ID discovery in priority order (same-team repeat players first).
            discovered_players: list[dict[str, Any]] = []
            for p in need_ids:
                if job["status"] == "error":
                    return
                p["status"] = "loading"
                puuid = p["puuid"]
                try:
                    ids = await self.riot.get_match_ids(puuid, region, count=GAMES_PER_PLAYER, priority=True)
                    target_ids = list(ids)[:GAMES_PER_PLAYER]
                    player_ids[puuid] = target_ids
                    player_slots[puuid] = {}
                    p["games_total"] = len(target_ids)
                    sync_totals()
                    if not target_ids:
                        recompute_player(p)
                    else:
                        discovered_players.append(p)
                except RiotApiKeyExpiredError as exc:
                    job["status"] = "error"
                    job["error"] = "Riot API key is invalid or expired."
                    p["status"] = "error"
                    p["error"] = str(exc)
                    job["done"] += 1
                    sync_totals()
                    return
                except RiotApiError as exc:
                    p["status"] = "error"
                    p["error"] = str(exc)[:160]
                    p["games_total"] = 0
                    job["done"] += 1
                    sync_totals()

            # Stage 2: Zero-API-call warm-fill from in-memory match cache & enriched SQLite archive.
            for p in discovered_players:
                puuid = p["puuid"]
                warm_hit = False
                for k, mid in enumerate(player_ids.get(puuid, [])):
                    cached_match = self._match_cache.get(mid)
                    if cached_match and time.monotonic() - cached_match[0] < MATCH_CACHE_TTL_SEC:
                        player_slots[puuid][k] = extract_game(cached_match[1], puuid, ddragon=self.ddragon)
                        warm_hit = True
                    elif self.db is not None and hasattr(self.db, "get_stored_game_for_player"):
                        stored = await asyncio.to_thread(self.db.get_stored_game_for_player, mid, puuid, self.ddragon)
                        if stored is not None:
                            player_slots[puuid][k] = stored
                            warm_hit = True
                if warm_hit:
                    recompute_player(p)

            # Stage 3: Strict breadth-first wave queue (k=0 for all players before k=1, ...).
            remaining_total = sum(
                1
                for p in discovered_players
                if p["status"] == "loading"
                for k in range(len(player_ids.get(p["puuid"], [])))
                if k not in player_slots[p["puuid"]]
            )
            job["queued_requests"] = remaining_total
            max_len = max((len(player_ids.get(p["puuid"], [])) for p in discovered_players), default=0)
            job["max_waves"] = max_len or GAMES_PER_PLAYER

            abort_error: str | None = None
            for k in range(max_len):
                if job["status"] == "error" or abort_error:
                    break
                wave_items = [
                    (p, player_ids[p["puuid"]][k])
                    for p in discovered_players
                    if p["status"] == "loading"
                    and k < len(player_ids.get(p["puuid"], []))
                    and k not in player_slots[p["puuid"]]
                ]
                if not wave_items:
                    continue

                job["wave"] = k + 1
                wave_q: asyncio.Queue[tuple[dict[str, Any], str]] = asyncio.Queue()
                for item in wave_items:
                    wave_q.put_nowait(item)

                async def wave_worker() -> None:
                    nonlocal abort_error
                    while not abort_error:
                        try:
                            p_item, mid = wave_q.get_nowait()
                        except asyncio.QueueEmpty:
                            return
                        puuid = p_item["puuid"]
                        try:
                            match = await self._fetch_match_cached(mid, region)
                            row = extract_game(match, puuid, ddragon=self.ddragon)
                            player_slots[puuid][k] = row
                        except RiotApiKeyExpiredError as exc:
                            abort_error = "Riot API key is invalid or expired."
                            job["status"] = "error"
                            job["error"] = abort_error
                            p_item["status"] = "error"
                            p_item["error"] = str(exc)
                            job["done"] += 1
                            sync_totals()
                            return
                        except RiotApiError:
                            player_slots[puuid][k] = None
                        except Exception:  # noqa: BLE001
                            logger.exception("lobby analysis failed for match %s", mid)
                            player_slots[puuid][k] = None
                        finally:
                            job["queued_requests"] = max(0, int(job.get("queued_requests") or 0) - 1)
                            if p_item["status"] == "loading":
                                recompute_player(p_item)

                worker_count = min(WAVE_WORKERS, len(wave_items))
                await asyncio.gather(*(wave_worker() for _ in range(worker_count)))

            # Finalize any player whose slots finished cleanly.
            for p in discovered_players:
                if p["status"] == "loading" and job["status"] != "error":
                    recompute_player(p)

            job["queued_requests"] = 0
            if job["status"] == "running":
                job["status"] = "done"
        except Exception:  # noqa: BLE001
            logger.exception("lobby analysis crashed")
            job["status"] = "error"
            job["error"] = "Analysis stopped unexpectedly."
