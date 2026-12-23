"""Deterministic role-aware performance scoring for League of Legends match participants."""

from __future__ import annotations

from typing import Any

ROLE_ORDER: dict[str, int] = {
    "TOP": 0,
    "JUNGLE": 1,
    "MIDDLE": 2,
    "BOTTOM": 3,
    "UTILITY": 4,
}

ROLE_LABELS: dict[str, str] = {
    "TOP": "TOP",
    "JUNGLE": "JGL",
    "MIDDLE": "MID",
    "BOTTOM": "ADC",
    "UTILITY": "SUP",
}

TAG_LABELS: dict[str, str] = {
    "mvp": "MVP · Taşıdı",
    "ace": "ACE",
    "feed": "Feed",
    "carry": "İyi Oyun",
    "normal": "",
}


def _clamp(val: float, low: float, high: float) -> float:
    return max(low, min(high, val))


def get_role_label(team_position: str | None) -> str:
    pos = (team_position or "").strip().upper()
    return ROLE_LABELS.get(pos, "")


def get_role_sort_key(team_position: str | None) -> int:
    pos = (team_position or "").strip().upper()
    return ROLE_ORDER.get(pos, 9)


def get_tag_label(tag: str | None) -> str:
    return TAG_LABELS.get((tag or "").strip().lower(), "")


def compute_match_scores(
    participants: list[dict[str, Any]],
    game_duration: int,
    is_remake: bool,
    stats_enriched: bool,
) -> dict[str, dict[str, Any]]:
    """Compute per-participant KDA, KP%, shares, 1.0–10.0 perf_score, rank, and MVP/ACE/Feed tag."""
    if not participants:
        return {}

    duration_min = max(1.0, float(game_duration or 0) / 60.0)
    team_kills: dict[int, int] = {}
    team_damage: dict[int, int] = {}
    team_gold: dict[int, int] = {}
    max_damage = 0

    for p in participants:
        tid = int(p.get("team_id") or p.get("teamId") or 100)
        kills = int(p.get("kills") or 0)
        dmg = int(p.get("total_damage_dealt_to_champions") or p.get("totalDamageDealtToChampions") or 0)
        gold = int(p.get("gold_earned") or p.get("goldEarned") or 0)
        team_kills[tid] = team_kills.get(tid, 0) + kills
        team_damage[tid] = team_damage.get(tid, 0) + dmg
        team_gold[tid] = team_gold.get(tid, 0) + gold
        if dmg > max_damage:
            max_damage = dmg

    results: dict[str, dict[str, Any]] = {}
    rank_candidates: list[tuple[str, int, bool, float, int]] = []

    for p in participants:
        puuid = str(p.get("puuid") or "")
        if not puuid:
            continue
        is_bot = bool(p.get("is_bot") or p.get("bot")) or puuid == "BOT" or puuid.startswith("BOT_")
        tid = int(p.get("team_id") or p.get("teamId") or 100)
        win = bool(p.get("win"))
        pos = str(p.get("team_position") or p.get("teamPosition") or p.get("individualPosition") or "").upper()
        kills = int(p.get("kills") or 0)
        deaths = int(p.get("deaths") or 0)
        assists = int(p.get("assists") or 0)
        cs = int(p.get("cs") if p.get("cs") is not None else (int(p.get("totalMinionsKilled") or 0) + int(p.get("neutralMinionsKilled") or 0)))
        dmg = int(p.get("total_damage_dealt_to_champions") or p.get("totalDamageDealtToChampions") or 0)
        gold = int(p.get("gold_earned") or p.get("goldEarned") or 0)
        vision = int(p.get("vision_score") or p.get("visionScore") or 0)

        is_perfect_kda = deaths == 0 and (kills + assists) > 0
        kda_ratio = round((kills + assists) / max(1, deaths), 2)
        kp_pct = round(((kills + assists) / max(1, team_kills.get(tid, 0))) * 100.0, 1) if team_kills.get(tid, 0) > 0 else 0.0
        cs_per_min = round(cs / duration_min, 1)
        vision_per_min = vision / duration_min
        deaths_per_min = deaths / duration_min

        if stats_enriched:
            dmg_share = round((dmg / max(1, team_damage.get(tid, 0))) * 100.0, 1) if team_damage.get(tid, 0) > 0 else 0.0
            gold_share = round((gold / max(1, team_gold.get(tid, 0))) * 100.0, 1) if team_gold.get(tid, 0) > 0 else 0.0
            dmg_pct_of_max = round((dmg / max(1, max_damage)) * 100.0, 1) if max_damage > 0 else 0.0
        else:
            dmg_share = 0.0
            gold_share = 0.0
            dmg_pct_of_max = 0.0

        # Smooth KDA curve: 0.0 -> 0, 1.0 -> 1.15, 3.0 -> 2.65, 5.0 -> 3.35, 8.0+ -> 3.7
        effective_kda = min(kda_ratio, 10.0)
        if effective_kda <= 1.0:
            kda_pts = effective_kda * 1.15
        elif effective_kda <= 3.0:
            kda_pts = 1.15 + (effective_kda - 1.0) * 0.75
        elif effective_kda <= 5.0:
            kda_pts = 2.65 + (effective_kda - 3.0) * 0.35
        else:
            kda_pts = 3.35 + min(0.45, (effective_kda - 5.0) * 0.09)

        kp_pts = _clamp(kp_pct / 68.0, 0.0, 1.2) * 1.45  # 0..1.74
        death_pen = _clamp((deaths_per_min - 0.16) * 4.0, 0.0, 2.2)

        if pos == "UTILITY":
            # Supports are judged primarily on vision and KP rather than CS/damage share.
            if stats_enriched:
                vis_pts = _clamp(vision_per_min / 2.2, 0.0, 1.3) * 1.65
                dmg_pts = _clamp(dmg_share / 15.0, 0.0, 1.2) * 0.55
                farm_pts = 0.0
            else:
                vis_pts = 0.85
                dmg_pts = 0.4
                farm_pts = 0.0
        else:
            target_cs = 6.5 if pos == "JUNGLE" else 7.8
            farm_pts = _clamp(cs_per_min / target_cs, 0.0, 1.25) * 0.95
            if stats_enriched:
                dmg_pts = _clamp(dmg_share / 24.0, 0.0, 1.35) * 1.55
                vis_pts = _clamp(vision_per_min / 1.3, 0.0, 1.0) * 0.35
            else:
                # Baseline score before rich damage/vision data is downloaded
                dmg_pts = 0.95
                vis_pts = 0.25

        outcome_adj = 0.35 if win else -0.15
        raw_score = 2.2 + kda_pts + kp_pts + dmg_pts + farm_pts + vis_pts - death_pen + outcome_adj
        if is_remake:
            perf_score = 5.0
        else:
            perf_score = round(_clamp(raw_score, 1.0, 10.0), 1)

        results[puuid] = {
            "kda_ratio": kda_ratio,
            "is_perfect_kda": is_perfect_kda,
            "kp_pct": kp_pct,
            "cs_per_min": cs_per_min,
            "damage_share_pct": dmg_share,
            "gold_share_pct": gold_share,
            "damage_pct_of_max": dmg_pct_of_max,
            "perf_score": perf_score,
            "perf_rank": 0,
            "perf_tag": "normal",
            "perf_label": "",
            "role_label": get_role_label(pos),
        }

        if not is_bot:
            rank_candidates.append((puuid, tid, win, perf_score, dmg))

    # Rank non-bot players 1..N
    rank_candidates.sort(key=lambda x: (x[3], x[4]), reverse=True)
    for rank, (puuid, _tid, _win, _score, _dmg) in enumerate(rank_candidates, start=1):
        results[puuid]["perf_rank"] = rank

    if not is_remake and rank_candidates:
        winning_top = next((c for c in rank_candidates if c[2]), None)
        losing_top = next((c for c in rank_candidates if not c[2]), None)

        for puuid, _tid, _win, perf_score, _dmg in rank_candidates:
            p = next((row for row in participants if str(row.get("puuid") or "") == puuid), {})
            deaths = int(p.get("deaths") or 0)
            kda_ratio = results[puuid]["kda_ratio"]

            if winning_top and puuid == winning_top[0]:
                tag = "mvp"
            elif losing_top and puuid == losing_top[0]:
                tag = "ace"
            elif (
                (deaths >= 8 and kda_ratio < 1.25)
                or (deaths >= 6 and kda_ratio < 0.85)
                or (perf_score <= 3.3 and deaths >= 5)
            ):
                tag = "feed"
            elif perf_score >= 7.2:
                tag = "carry"
            else:
                tag = "normal"

            results[puuid]["perf_tag"] = tag
            results[puuid]["perf_label"] = get_tag_label(tag)

    return results
