"""Background analysis of the last N games of every player in a live lobby.

Fetching ~10 games for 10 players takes a while (rate limits), so the work runs
as a background job that the UI polls; results are rendered once it finishes.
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

logger = logging.getLogger("lol-history.analysis")

GAMES_PER_PLAYER = 10
PLAYER_CACHE_TTL_SEC = 30 * 60
MAX_JOBS = 6
PLAYER_CONCURRENCY = 3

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
    }


def summarize_games(games: list[dict[str, Any]], current_champion: str, current_champion_id: int) -> dict[str, Any]:
    """Aggregate per-game rows (newest first) into stats and notable-trait tags."""
    played = [g for g in games if not g["remake"]]
    n = len(played)
    if n == 0:
        return {"games": len(games), "valid_games": 0, "traits": [], "recent": []}

    wins = sum(1 for g in played if g["win"])
    kills = sum(g["kills"] for g in played)
    deaths = sum(g["deaths"] for g in played)
    assists = sum(g["assists"] for g in played)
    kda = (kills + assists) / max(deaths, 1)
    avg = lambda key: round(sum(g[key] for g in played) / n, 2)

    streak_type = played[0]["win"]
    streak = 0
    for g in played:
        if g["win"] == streak_type:
            streak += 1
        else:
            break

    champs = Counter(g["champion_name"] for g in played if g["champion_name"])
    roles = Counter(g["role"] for g in played if g["role"])
    cur_games = sum(1 for g in played if g["champion_id"] == current_champion_id or g["champion_name"] == current_champion)
    cur_wins = sum(
        1 for g in played
        if (g["champion_id"] == current_champion_id or g["champion_name"] == current_champion) and g["win"]
    )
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
    last3 = played[:3]

    traits: list[dict[str, str]] = []

    def add(kind: str, label: str) -> None:
        traits.append({"kind": kind, "label": label})  # kind: good | bad | info

    if n >= 4 and wins / n >= 0.7:
        add("good", f"Formda: {wins}G-{n - wins}M")
    elif n >= 4 and wins / n <= 0.3:
        add("bad", f"Kötü form: {wins}G-{n - wins}M")
    if streak >= 3:
        add("good" if streak_type else "bad", f"{streak} maçlık {'galibiyet' if streak_type else 'mağlubiyet'} serisi")
    if cur_games == 0:
        add("bad", f"{current_champion or 'Bu şampiyon'} son {n} maçta hiç oynanmamış")
    elif cur_games >= 5:
        add("good", f"{current_champion} ana şampiyonu: {cur_games}/{n} maç, {cur_wins}G")
    elif cur_games >= 3:
        add("info", f"{current_champion}: {cur_games}/{n} maç, {cur_wins}G")
    top_champ_ids = {g["champion_id"] for g in played if g["champion_name"] == top_champ and g["champion_id"]}
    is_same_as_current = (
        top_champ == current_champion
        or (bool(current_champion_id) and current_champion_id in top_champ_ids)
    )
    if top_champ_n >= 6 and not is_same_as_current:
        add("info", f"One-trick eğilimi: {top_champ} ({top_champ_n}/{n})")
    if kda >= 4:
        add("good", f"Yüksek KDA {kda:.1f}")
    elif kda < 1.8 and n >= 4:
        add("bad", f"Düşük KDA {kda:.1f}")
    if avg_deaths >= 8:
        add("bad", f"Çok ölüyor (ort. {avg_deaths:.1f})")
    elif avg_deaths <= 3 and n >= 4:
        add("good", f"Az ölüyor (ort. {avg_deaths:.1f})")
    if avg_dmg >= 0.27:
        add("good", f"Takım hasarının %{round(avg_dmg * 100)}'ini veriyor")
    if avg_kp >= 0.65:
        add("good", f"Yüksek kill katılımı %{round(avg_kp * 100)}")
    elif avg_kp <= 0.4 and n >= 4:
        add("bad", f"Düşük kill katılımı %{round(avg_kp * 100)}")
    if avg_cs >= 7.5:
        add("good", f"Farm makinesi ({avg_cs} CS/dk)")
    if avg_vision >= 1.6:
        add("good", f"Vizyona önem veriyor ({avg_vision}/dk)")
    elif avg_vision < 0.5 and n >= 4:
        add("bad", f"Çok düşük vizyon ({avg_vision}/dk)")
    if pentas:
        add("good", f"{pentas} PENTAKILL")
    elif quadras:
        add("good", f"{quadras} quadra kill")
    if first_bloods >= 3:
        add("info", f"Erken agresif: {first_bloods} first blood")
    if len(last3) == 3 and all(not g["win"] for g in last3) and streak_type is False and streak < 3:
        add("bad", "Son 3 maçı kaybetti")
    if avg_duration_min <= 22:
        add("info", f"Kısa maçlar (ort. {avg_duration_min} dk)")
    elif avg_duration_min >= 35:
        add("info", f"Uzun maçlar (ort. {avg_duration_min} dk)")
    if len(roles) >= 4 and n >= 6:
        add("info", "Her rolü oynuyor (otofil)")

    return {
        "games": len(games),
        "valid_games": n,
        "wins": wins,
        "losses": n - wins,
        "winrate": round(wins / n * 100),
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
            }
            for g in games
        ],
    }


class LobbyAnalyzer:
    def __init__(self, riot: Any, ddragon: Any) -> None:
        self.riot = riot
        self.ddragon = ddragon
        self._jobs: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # puuid -> (monotonic ts, list of per-game rows newest-first)
        self._player_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        job = self._jobs.get(job_id)
        return self._public(job) if job else None

    @staticmethod
    def _public(job: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in job.items() if not k.startswith("_")}

    def start(self, lobby: dict[str, Any], platform: str) -> dict[str, Any]:
        game_id = str(lobby.get("game_id") or "")
        for job in self._jobs.values():
            if job.get("platform") == platform and job["game_id"] == game_id and job["status"] in ("running", "done"):
                return self._public(job)

        players: list[dict[str, Any]] = []
        for p in list(lobby.get("blue_team") or []) + list(lobby.get("red_team") or []):
            players.append(
                {
                    "puuid": p.get("puuid") or "",
                    "riot_id": p.get("riot_id"),
                    "team_id": p.get("team_id"),
                    "champion_id": p.get("champion_id"),
                    "champion_name": p.get("champion_name"),
                    "champion_icon": p.get("champion_icon"),
                    "is_me": bool(p.get("is_me")),
                    "is_bot": bool(p.get("is_bot")),
                    "is_recognized": bool(p.get("is_recognized")),
                    "encounter": p.get("encounter"),
                    "status": "skipped" if p.get("is_bot") or not p.get("puuid") else "pending",
                    "summary": None,
                    "error": None,
                }
            )
        job_id = uuid.uuid4().hex[:12]
        job: dict[str, Any] = {
            "job_id": job_id,
            "platform": platform,
            "game_id": game_id,
            "queue_label": lobby.get("queue_label"),
            "is_preview": bool(lobby.get("is_preview")),
            "recognized_count": int(lobby.get("recognized_count") or 0),
            "status": "running",
            "error": None,
            "created_at": int(time.time() * 1000),
            "total": sum(1 for p in players if p["status"] == "pending"),
            "done": 0,
            "players": players,
        }
        self._jobs[job_id] = job
        while len(self._jobs) > MAX_JOBS:
            oldest = min(self._jobs, key=lambda k: self._jobs[k]["created_at"])
            self._jobs.pop(oldest, None)
            self._tasks.pop(oldest, None)
        self._tasks[job_id] = asyncio.create_task(self._run(job, platform))
        return self._public(job)

    async def _run(self, job: dict[str, Any], platform: str) -> None:
        sem = asyncio.Semaphore(PLAYER_CONCURRENCY)
        region = get_region_for_platform(platform)

        async def work(p: dict[str, Any]) -> None:
            if p["status"] != "pending":
                return
            async with sem:
                if job["status"] == "error":
                    return
                p["status"] = "loading"
                try:
                    games = await self._load_games(p["puuid"], region)
                    p["summary"] = summarize_games(games, p["champion_name"] or "", int(p["champion_id"] or 0))
                    p["status"] = "done"
                except RiotApiKeyExpiredError as exc:
                    job["status"] = "error"
                    job["error"] = "Riot API anahtarı geçersiz veya süresi dolmuş."
                    p["status"] = "error"
                    p["error"] = str(exc)
                except RiotApiError as exc:
                    p["status"] = "error"
                    p["error"] = str(exc)[:160]
                except Exception as exc:  # noqa: BLE001
                    logger.exception("lobby analysis failed for a player")
                    p["status"] = "error"
                    p["error"] = type(exc).__name__
                finally:
                    job["done"] += 1

        try:
            await asyncio.gather(*(work(p) for p in job["players"]))
            if job["status"] == "running":
                job["status"] = "done"
        except Exception:  # noqa: BLE001
            logger.exception("lobby analysis crashed")
            job["status"] = "error"
            job["error"] = "Analiz beklenmedik şekilde durdu."

    async def _load_games(self, puuid: str, region: str) -> list[dict[str, Any]]:
        cached = self._player_cache.get(puuid)
        if cached and time.monotonic() - cached[0] < PLAYER_CACHE_TTL_SEC:
            return cached[1]
        ids = await self.riot.get_match_ids(puuid, region, count=GAMES_PER_PLAYER, priority=True)
        games: list[dict[str, Any]] = []
        for mid in ids[:GAMES_PER_PLAYER]:
            try:
                match = await self.riot.get_match(mid, region, priority=True)
            except RiotApiKeyExpiredError:
                raise
            except RiotApiError:
                continue
            row = extract_game(match, puuid, ddragon=self.ddragon)
            if row:
                games.append(row)
        self._player_cache[puuid] = (time.monotonic(), games)
        if len(self._player_cache) > 200:
            oldest = min(self._player_cache, key=lambda k: self._player_cache[k][0])
            self._player_cache.pop(oldest, None)
        return games
