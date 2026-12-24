"""Role normalization, aggregation, and live-lobby 5v5 role inference."""

from __future__ import annotations

import itertools
import re
from collections import Counter
from typing import Any, Iterable

VALID_ROLES: tuple[str, ...] = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")

SUMMONERS_RIFT_QUEUES: set[int] = {0, 400, 420, 430, 440, 480, 490, 700}

ROLE_DISPLAY_TR: dict[str, str] = {
    "TOP": "Top",
    "JUNGLE": "Jungle",
    "MIDDLE": "Mid",
    "BOTTOM": "ADC",
    "UTILITY": "Support",
}

_ROLE_ALIASES: dict[str, str] = {
    "TOP": "TOP",
    "JUNGLE": "JUNGLE",
    "JGL": "JUNGLE",
    "JG": "JUNGLE",
    "MIDDLE": "MIDDLE",
    "MID": "MIDDLE",
    "BOTTOM": "BOTTOM",
    "BOT": "BOTTOM",
    "ADC": "BOTTOM",
    "UTILITY": "UTILITY",
    "SUP": "UTILITY",
    "SUPPORT": "UTILITY",
}

# Curated fallback priors (primary, secondary...) for champions when DB samples are sparse.
CHAMPION_ROLE_HINTS: dict[str, tuple[str, ...]] = {
    # Top laners
    "aatrox": ("TOP", "JUNGLE"),
    "ambessa": ("TOP", "JUNGLE"),
    "camille": ("TOP", "UTILITY"),
    "chogath": ("TOP", "MIDDLE"),
    "darius": ("TOP", "JUNGLE"),
    "drmundo": ("TOP", "JUNGLE"),
    "fiora": ("TOP",),
    "gangplank": ("TOP", "MIDDLE"),
    "garen": ("TOP", "MIDDLE"),
    "gnar": ("TOP",),
    "gwen": ("TOP", "JUNGLE"),
    "hecarim": ("JUNGLE", "TOP"),
    "illaoi": ("TOP",),
    "irelia": ("TOP", "MIDDLE"),
    "jax": ("TOP", "JUNGLE"),
    "jayce": ("TOP", "MIDDLE"),
    "ksante": ("TOP",),
    "kayle": ("TOP", "MIDDLE"),
    "kennen": ("TOP", "MIDDLE"),
    "kled": ("TOP",),
    "malphite": ("TOP", "UTILITY"),
    "mordekaiser": ("TOP", "JUNGLE"),
    "nasus": ("TOP",),
    "olaf": ("TOP", "JUNGLE"),
    "ornn": ("TOP",),
    "poppy": ("TOP", "JUNGLE", "UTILITY"),
    "quinn": ("TOP",),
    "renekton": ("TOP", "MIDDLE"),
    "riven": ("TOP",),
    "rumble": ("TOP", "MIDDLE"),
    "sett": ("TOP", "UTILITY"),
    "shen": ("TOP", "UTILITY"),
    "singed": ("TOP",),
    "sion": ("TOP",),
    "tahmkench": ("TOP", "UTILITY"),
    "teemo": ("TOP",),
    "trundle": ("TOP", "JUNGLE"),
    "tryndamere": ("TOP",),
    "urgot": ("TOP",),
    "vladimir": ("MIDDLE", "TOP"),
    "volibear": ("TOP", "JUNGLE"),
    "warwick": ("JUNGLE", "TOP"),
    "yorick": ("TOP",),
    # Junglers
    "amumu": ("JUNGLE", "UTILITY"),
    "belveth": ("JUNGLE",),
    "briar": ("JUNGLE",),
    "diana": ("JUNGLE", "MIDDLE"),
    "ekko": ("JUNGLE", "MIDDLE"),
    "elise": ("JUNGLE",),
    "evelynn": ("JUNGLE",),
    "fiddlesticks": ("JUNGLE",),
    "gragas": ("JUNGLE", "TOP", "MIDDLE"),
    "graves": ("JUNGLE",),
    "ivern": ("JUNGLE",),
    "jarvaniv": ("JUNGLE",),
    "karthus": ("JUNGLE", "BOTTOM"),
    "kayn": ("JUNGLE",),
    "khazix": ("JUNGLE",),
    "kindred": ("JUNGLE",),
    "leesin": ("JUNGLE",),
    "lillia": ("JUNGLE",),
    "masteryi": ("JUNGLE",),
    "monkeyking": ("JUNGLE", "TOP"),
    "wukong": ("JUNGLE", "TOP"),
    "nidalee": ("JUNGLE",),
    "nocturne": ("JUNGLE",),
    "nunu": ("JUNGLE",),
    "rammus": ("JUNGLE",),
    "reksai": ("JUNGLE",),
    "rengar": ("JUNGLE", "TOP"),
    "sejuani": ("JUNGLE", "TOP"),
    "shaco": ("JUNGLE", "UTILITY"),
    "shyvana": ("JUNGLE",),
    "skarner": ("JUNGLE", "TOP"),
    "taliyah": ("JUNGLE", "MIDDLE"),
    "udyr": ("JUNGLE", "TOP"),
    "vi": ("JUNGLE",),
    "viego": ("JUNGLE",),
    "xinzhao": ("JUNGLE",),
    "zac": ("JUNGLE", "TOP", "UTILITY"),
    # Mid laners
    "ahri": ("MIDDLE",),
    "akali": ("MIDDLE", "TOP"),
    "akshan": ("MIDDLE", "TOP"),
    "anivia": ("MIDDLE",),
    "annie": ("MIDDLE", "UTILITY"),
    "aurelionsol": ("MIDDLE",),
    "aurora": ("MIDDLE", "TOP"),
    "azir": ("MIDDLE",),
    "cassiopeia": ("MIDDLE", "TOP"),
    "fizz": ("MIDDLE",),
    "galio": ("MIDDLE", "UTILITY"),
    "hwei": ("MIDDLE", "UTILITY"),
    "kassadin": ("MIDDLE",),
    "katarina": ("MIDDLE",),
    "leblanc": ("MIDDLE",),
    "lissandra": ("MIDDLE",),
    "lux": ("UTILITY", "MIDDLE"),
    "malzahar": ("MIDDLE",),
    "mel": ("MIDDLE", "UTILITY"),
    "naafiri": ("MIDDLE", "JUNGLE"),
    "neeko": ("MIDDLE", "UTILITY"),
    "orianna": ("MIDDLE",),
    "qiyana": ("MIDDLE",),
    "ryze": ("MIDDLE", "TOP"),
    "sylas": ("MIDDLE", "JUNGLE", "TOP"),
    "syndra": ("MIDDLE",),
    "talon": ("MIDDLE", "JUNGLE"),
    "twistedfate": ("MIDDLE",),
    "veigar": ("MIDDLE", "BOTTOM", "UTILITY"),
    "velkoz": ("UTILITY", "MIDDLE"),
    "vex": ("MIDDLE",),
    "viktor": ("MIDDLE",),
    "xerath": ("UTILITY", "MIDDLE"),
    "yasuo": ("MIDDLE", "TOP"),
    "yone": ("MIDDLE", "TOP"),
    "zed": ("MIDDLE", "JUNGLE"),
    "zoe": ("MIDDLE",),
    # ADC / Bottom
    "aphelios": ("BOTTOM",),
    "ashe": ("BOTTOM", "UTILITY"),
    "caitlyn": ("BOTTOM",),
    "corki": ("BOTTOM", "MIDDLE"),
    "draven": ("BOTTOM",),
    "ezreal": ("BOTTOM",),
    "jhin": ("BOTTOM",),
    "jinx": ("BOTTOM",),
    "kaisa": ("BOTTOM",),
    "kalista": ("BOTTOM",),
    "kogmaw": ("BOTTOM",),
    "lucian": ("BOTTOM", "MIDDLE"),
    "missfortune": ("BOTTOM",),
    "nilah": ("BOTTOM",),
    "samira": ("BOTTOM",),
    "sivir": ("BOTTOM",),
    "smolder": ("BOTTOM", "MIDDLE"),
    "tristana": ("BOTTOM", "MIDDLE"),
    "twitch": ("BOTTOM", "UTILITY"),
    "varus": ("BOTTOM",),
    "vayne": ("BOTTOM", "TOP"),
    "xayah": ("BOTTOM",),
    "yunara": ("BOTTOM",),
    "zeri": ("BOTTOM",),
    "ziggs": ("BOTTOM", "MIDDLE"),
    # Supports
    "alistar": ("UTILITY",),
    "bard": ("UTILITY",),
    "blitzcrank": ("UTILITY",),
    "brand": ("UTILITY", "JUNGLE", "MIDDLE"),
    "braum": ("UTILITY",),
    "janna": ("UTILITY",),
    "karma": ("UTILITY", "MIDDLE"),
    "leona": ("UTILITY",),
    "lulu": ("UTILITY",),
    "maokai": ("UTILITY", "JUNGLE", "TOP"),
    "milio": ("UTILITY",),
    "morgana": ("UTILITY", "JUNGLE", "MIDDLE"),
    "nami": ("UTILITY",),
    "nautilus": ("UTILITY",),
    "pantheon": ("UTILITY", "TOP", "JUNGLE", "MIDDLE"),
    "pyke": ("UTILITY",),
    "rakan": ("UTILITY",),
    "rell": ("UTILITY",),
    "renata": ("UTILITY",),
    "senna": ("UTILITY", "BOTTOM"),
    "seraphine": ("UTILITY", "BOTTOM", "MIDDLE"),
    "sona": ("UTILITY",),
    "soraka": ("UTILITY",),
    "swain": ("UTILITY", "MIDDLE", "BOTTOM"),
    "taric": ("UTILITY",),
    "thresh": ("UTILITY",),
    "yuumi": ("UTILITY",),
    "zilean": ("UTILITY", "MIDDLE"),
    "zyra": ("UTILITY", "JUNGLE"),
}


def _champ_lookup_key(name: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def normalize_role(raw: str | None) -> str:
    """Normalize a Riot teamPosition/individualPosition or shorthand label into VALID_ROLES or ''."""
    cleaned = (raw or "").strip().upper()
    if not cleaned:
        return ""
    return _ROLE_ALIASES.get(cleaned, "")


def most_common_role(positions: Iterable[str | None]) -> str:
    """Return the most frequent valid normalized role across positions, or ''."""
    counts = Counter(r for p in positions if (r := normalize_role(p)))
    if not counts:
        return ""
    return counts.most_common(1)[0][0]


def infer_team_roles(
    team_entries: list[dict[str, Any]],
    *,
    queue_id: int,
    game_mode: str = "",
    champ_role_stats: dict[int, dict[str, int]] | None = None,
    player_role_stats: dict[str, dict[str, int]] | None = None,
) -> None:
    """Assign 'role' and 'role_estimated' in-place for a team in Summoner's Rift queues."""
    is_sr = queue_id in SUMMONERS_RIFT_QUEUES and (
        queue_id != 0 or (game_mode or "").upper() in ("", "CLASSIC")
    )
    if not is_sr or not team_entries:
        for e in team_entries:
            e["role"] = ""
            e["role_estimated"] = False
        return

    confirmed_list = [normalize_role(e.get("team_position")) for e in team_entries]
    if all(confirmed_list):
        for e, role in zip(team_entries, confirmed_list):
            e["role"] = role
            e["role_estimated"] = False
        return

    c_stats_map = champ_role_stats or {}
    p_stats_map = player_role_stats or {}

    score_rows: list[dict[str, float]] = []
    for idx, entry in enumerate(team_entries):
        scores: dict[str, float] = {r: 0.0 for r in VALID_ROLES}
        confirmed = confirmed_list[idx]
        if confirmed:
            scores[confirmed] += 200.0

        s1 = int(entry.get("spell1_id") or 0)
        s2 = int(entry.get("spell2_id") or 0)
        spells = {s1, s2}
        if 11 in spells:  # Smite
            scores["JUNGLE"] += 100.0
            for r in VALID_ROLES:
                if r != "JUNGLE":
                    scores[r] -= 50.0
        if 12 in spells:  # Teleport
            scores["TOP"] += 1.6
            scores["MIDDLE"] += 0.9
        if 3 in spells:  # Exhaust
            scores["UTILITY"] += 1.6
            scores["BOTTOM"] += 0.4
        if 7 in spells:  # Heal
            scores["UTILITY"] += 1.0
            scores["BOTTOM"] += 0.9
        if 21 in spells or 1 in spells:  # Barrier / Cleanse
            scores["BOTTOM"] += 1.1
            scores["MIDDLE"] += 0.4
        if 14 in spells:  # Ignite
            scores["MIDDLE"] += 0.5
            scores["UTILITY"] += 0.5
            scores["TOP"] += 0.3

        champ_id = int(entry.get("champion_id") or 0)
        c_hist = c_stats_map.get(champ_id) or {}
        c_total = sum(int(v) for v in c_hist.values())
        if c_total > 0:
            conf = min(1.0, c_total / 3.0)
            for r in VALID_ROLES:
                cnt = int(c_hist.get(r) or 0)
                if cnt > 0:
                    scores[r] += 6.0 * (cnt / c_total) * conf

        hints = CHAMPION_ROLE_HINTS.get(_champ_lookup_key(entry.get("champion_key"))) or CHAMPION_ROLE_HINTS.get(
            _champ_lookup_key(entry.get("champion_name"))
        )
        if hints:
            w_primary, w_secondary = (3.0, 1.5) if c_total < 5 else (1.0, 0.4)
            scores[hints[0]] += w_primary
            for sec in hints[1:]:
                scores[sec] += w_secondary

        puuid = str(entry.get("puuid") or "")
        p_hist = p_stats_map.get(puuid) or {}
        p_total = sum(int(v) for v in p_hist.values())
        if p_total > 0:
            for r in VALID_ROLES:
                cnt = int(p_hist.get(r) or 0)
                if cnt > 0:
                    scores[r] += 3.2 * (cnt / p_total)

        if 0 <= idx < len(VALID_ROLES):
            scores[VALID_ROLES[idx]] += 0.15

        score_rows.append(scores)

    if len(team_entries) == len(VALID_ROLES):
        best_perm: tuple[str, ...] = VALID_ROLES
        best_score = float("-inf")
        for perm in itertools.permutations(VALID_ROLES):
            total = sum(score_rows[i][perm[i]] for i in range(5))
            if total > best_score:
                best_score = total
                best_perm = perm
        for idx, entry in enumerate(team_entries):
            entry["role"] = best_perm[idx]
            entry["role_estimated"] = not bool(confirmed_list[idx])
    else:
        used: set[str] = set()
        for idx, entry in enumerate(team_entries):
            if confirmed_list[idx]:
                entry["role"] = confirmed_list[idx]
                entry["role_estimated"] = False
                used.add(confirmed_list[idx])
        for idx, entry in enumerate(team_entries):
            if confirmed_list[idx]:
                continue
            candidates = [r for r in VALID_ROLES if r not in used] or list(VALID_ROLES)
            chosen = max(candidates, key=lambda r: score_rows[idx][r])
            entry["role"] = chosen
            entry["role_estimated"] = True
            used.add(chosen)
