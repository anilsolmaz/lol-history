"""One-off PUUID migration after switching to a Riot API key from a different application.

Riot PUUIDs are encrypted per API key, so every stored PUUID changes. Match-v5 returns the
new PUUIDs for every participant, so each stored match is re-fetched and old -> new PUUIDs
are mapped by disambiguating participants (handling Arena/CHERRY duplicate champions on the
same team via K/D/A, riot_id, CS, and win status). Mapping is cached in
<db>.puuid_map.json and <db>.puuid_done.json (resumable).

Usage:  set -a; . ./.env; set +a; python -m scripts.migrate_puuids data/lol_history.db [--apply]
Stop the service before --apply and back up the DB first.
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from collections import defaultdict
from typing import Any

from app.constants import get_region_for_platform
from app.riot_client import RiotApiClient, RiotApiError

TABLES = [
    ("players", "puuid"),
    ("player_aliases", "puuid"),
    ("matches", "my_puuid"),
    ("match_participants", "puuid"),
    ("tracked_accounts", "puuid"),
]


def _riot_participant_id(p: dict[str, Any]) -> str:
    gn = (p.get("riotIdGameName") or "").strip()
    tl = (p.get("riotIdTagline") or "").strip()
    if gn and tl:
        return f"{gn}#{tl}"
    if gn:
        return gn
    return (p.get("summonerName") or "").strip()


def _riot_participant_cs(p: dict[str, Any]) -> int:
    return int(p.get("totalMinionsKilled") or 0) + int(p.get("neutralMinionsKilled") or 0)


def match_participants(
    db_rows: list[Any],
    riot_participants: list[dict[str, Any]],
    match_id: str = "",
) -> tuple[list[tuple[str, str]], int]:
    """Match DB non-bot participant rows to Riot Match-v5 participants uniquely.

    Returns ([(old_puuid, new_puuid), ...], unmatched_count).
    """
    candidates_pool: list[dict[str, Any]] = [
        p for p in riot_participants
        if p.get("puuid") and p.get("puuid") != "BOT"
    ]
    used_indices: set[int] = set()
    matched: list[tuple[str, str]] = []
    unmatched = 0

    def _row_val(row: Any, key: str, default: Any = None) -> Any:
        if isinstance(row, dict):
            return row.get(key, default)
        try:
            return row[key]
        except (KeyError, IndexError):
            return default

    # Match rows with decreasing key specificity so Arena duplicate champions resolve cleanly.
    # Run pass-by-pass across all rows so a uniquely identified row claims its Riot slot before
    # less-specific passes run.
    pending = list(db_rows)

    def _keys_for_level(level: int, is_db: bool, obj: Any) -> tuple[Any, ...]:
        if is_db:
            team_id = int(_row_val(obj, "team_id", 0) or 0)
            champ_id = int(_row_val(obj, "champion_id", 0) or 0)
            kills = int(_row_val(obj, "kills", 0) or 0)
            deaths = int(_row_val(obj, "deaths", 0) or 0)
            assists = int(_row_val(obj, "assists", 0) or 0)
            cs = int(_row_val(obj, "cs", 0) or 0)
            win = bool(_row_val(obj, "win", 0))
            riot_id = str(_row_val(obj, "riot_id", "") or "").strip().lower()
        else:
            team_id = int(obj.get("teamId") or 0)
            champ_id = int(obj.get("championId") or 0)
            kills = int(obj.get("kills") or 0)
            deaths = int(obj.get("deaths") or 0)
            assists = int(obj.get("assists") or 0)
            cs = _riot_participant_cs(obj)
            win = bool(obj.get("win"))
            riot_id = _riot_participant_id(obj).lower()

        if level == 0:
            return (team_id, champ_id, kills, deaths, assists, riot_id)
        if level == 1:
            return (team_id, champ_id, kills, deaths, assists, cs, win)
        if level == 2:
            return (team_id, champ_id, kills, deaths, assists)
        return (team_id, champ_id)

    for level in range(4):
        still_pending = []
        for row in pending:
            row_key = _keys_for_level(level, True, row)
            hits = [
                idx for idx, p in enumerate(candidates_pool)
                if idx not in used_indices and _keys_for_level(level, False, p) == row_key
            ]
            if len(hits) == 1:
                idx = hits[0]
                used_indices.add(idx)
                matched.append((str(_row_val(row, "puuid")), str(candidates_pool[idx]["puuid"])))
            else:
                still_pending.append(row)
        pending = still_pending
        if not pending:
            break

    for row in pending:
        unmatched += 1
        print(
            f"UNMATCHED match={match_id} puuid={str(_row_val(row, 'puuid'))[:16]} "
            f"riot_id={_row_val(row, 'riot_id')} team={_row_val(row, 'team_id')} "
            f"champ={_row_val(row, 'champion_id')} kda={_row_val(row, 'kills')}/"
            f"{_row_val(row, 'deaths')}/{_row_val(row, 'assists')}",
            flush=True,
        )

    return matched, unmatched


def repair_ambiguous_cache(
    conn: sqlite3.Connection,
    mapping: dict[str, str],
    done: set[str],
) -> tuple[int, int]:
    """Remove duplicate target mappings from cache and schedule affected matches for re-fetch."""
    inv: dict[str, list[str]] = defaultdict(list)
    for old_p, new_p in mapping.items():
        inv[new_p].append(old_p)

    dup_olds: set[str] = set()
    for olds in inv.values():
        if len(olds) > 1:
            dup_olds.update(olds)

    if not dup_olds:
        return 0, 0

    for old_p in dup_olds:
        mapping.pop(old_p, None)

    refetch_mids: set[str] = {
        str(r[0])
        for r in conn.execute(
            """
            SELECT match_id
            FROM match_participants
            WHERE is_bot = 0
            GROUP BY match_id, team_id, champion_id
            HAVING COUNT(*) > 1
            """
        ).fetchall()
    }

    placeholders = ",".join("?" for _ in dup_olds)
    dup_old_list = sorted(dup_olds)
    affected_by_old: dict[str, list[str]] = defaultdict(list)
    for r in conn.execute(
        f"SELECT puuid, match_id FROM match_participants WHERE puuid IN ({placeholders})",
        dup_old_list,
    ).fetchall():
        affected_by_old[str(r["puuid"])].append(str(r["match_id"]))

    for old_p in dup_old_list:
        mids = affected_by_old.get(old_p, [])
        if mids and all(mid in done and mid not in refetch_mids for mid in mids):
            refetch_mids.update(mids)

    before_done = len(done)
    done.difference_update(refetch_mids)
    removed_done = before_done - len(done)
    print(
        f"repair_cache: cleared {len(dup_olds)} duplicate old keys, "
        f"re-queued {removed_done} matches for re-fetch: {sorted(refetch_mids)}",
        flush=True,
    )
    return len(dup_olds), removed_done


async def main(db_path: str, apply: bool) -> None:
    map_path = db_path + ".puuid_map.json"
    state_path = db_path + ".puuid_done.json"

    mapping: dict[str, str] = json.load(open(map_path)) if os.path.exists(map_path) else {}
    done: set[str] = set(json.load(open(state_path))) if os.path.exists(state_path) else set()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    repair_ambiguous_cache(conn, mapping, done)

    match_ids = [str(r[0]) for r in conn.execute("SELECT match_id FROM matches ORDER BY game_creation DESC")]
    client = RiotApiClient(os.environ["RIOT_API_KEY"])
    conflicts = missing = unmatched_total = 0
    todo = [m for m in match_ids if m not in done]
    print(f"matches total={len(match_ids)} todo={len(todo)} mapped={len(mapping)}", flush=True)
    try:
        for i, mid in enumerate(todo, 1):
            platform = mid.split("_")[0]
            try:
                data = await client.get_match(mid, get_region_for_platform(platform))
            except RiotApiError as exc:
                if exc.status_code == 404:
                    missing += 1
                    done.add(mid)
                    print(f"MISSING 404 match={mid}", flush=True)
                    continue
                raise

            rows = conn.execute(
                """
                SELECT puuid, team_id, champion_id, kills, deaths, assists, cs, win, riot_id
                FROM match_participants
                WHERE match_id = ? AND is_bot = 0
                """,
                (mid,),
            ).fetchall()
            pairs, unmatched = match_participants(rows, data["info"]["participants"], match_id=mid)
            unmatched_total += unmatched
            for old_p, new_p in pairs:
                existing = mapping.get(old_p)
                if existing is None:
                    mapping[old_p] = new_p
                elif existing != new_p:
                    conflicts += 1
                    print(
                        f"CONFLICT match={mid} old={old_p[:16]} prev={existing[:16]} new={new_p[:16]}",
                        flush=True,
                    )
            done.add(mid)
            if i % 25 == 0:
                json.dump(mapping, open(map_path, "w"))
                json.dump(sorted(done), open(state_path, "w"))
                print(
                    f"{i}/{len(todo)} mapped={len(mapping)} missing={missing} "
                    f"conflicts={conflicts} unmatched={unmatched_total}",
                    flush=True,
                )

        # Cross-check all tracked_accounts against Account-v1
        tracked_rows = conn.execute(
            "SELECT puuid, game_name, tag_line, region FROM tracked_accounts ORDER BY sort_order ASC"
        ).fetchall()
        for ta in tracked_rows:
            old_p = str(ta["puuid"])
            acct = await client.get_account_by_riot_id(
                str(ta["game_name"]), str(ta["tag_line"]), str(ta["region"])
            )
            api_puuid = str(acct["puuid"])
            mapped_puuid = mapping.get(old_p)
            if mapped_puuid is None:
                mapping[old_p] = api_puuid
                print(
                    f"tracked_account {ta['game_name']}#{ta['tag_line']}: populated from Account-v1 -> {api_puuid[:16]}",
                    flush=True,
                )
            elif mapped_puuid != api_puuid:
                raise RuntimeError(
                    f"Account-v1 mismatch for {ta['game_name']}#{ta['tag_line']}: "
                    f"mapped={mapped_puuid[:16]} api={api_puuid[:16]}"
                )
            else:
                print(
                    f"tracked_account {ta['game_name']}#{ta['tag_line']}: verified OK -> {api_puuid[:16]}",
                    flush=True,
                )
    finally:
        json.dump(mapping, open(map_path, "w"))
        json.dump(sorted(done), open(state_path, "w"))
        await client.close()

    print(
        f"fetch done: mapped={len(mapping)} unique_new={len(set(mapping.values()))} "
        f"missing={missing} conflicts={conflicts} unmatched={unmatched_total}",
        flush=True,
    )

    all_players = {str(r[0]) for r in conn.execute("SELECT puuid FROM players")}
    all_tracked = {str(r[0]) for r in conn.execute("SELECT puuid FROM tracked_accounts")}
    all_aliases = {str(r[0]) for r in conn.execute("SELECT DISTINCT puuid FROM player_aliases")}
    all_my_puuids = {str(r[0]) for r in conn.execute("SELECT DISTINCT my_puuid FROM matches")}
    all_mp_nonbot = {
        str(r[0]) for r in conn.execute("SELECT DISTINCT puuid FROM match_participants WHERE is_bot = 0")
    }
    setting_row = conn.execute("SELECT value FROM app_settings WHERE key = 'my_puuid'").fetchone()
    setting_puuid = str(setting_row[0]) if setting_row else ""

    missing_players = all_players - set(mapping)
    missing_tracked = all_tracked - set(mapping)
    missing_aliases = all_aliases - set(mapping)
    missing_my_puuids = all_my_puuids - set(mapping)
    missing_mp_nonbot = all_mp_nonbot - set(mapping)
    missing_setting = bool(setting_puuid and setting_puuid not in mapping)

    print(
        f"coverage missing: players={len(missing_players)} tracked={len(missing_tracked)} "
        f"aliases={len(missing_aliases)} matches.my_puuid={len(missing_my_puuids)} "
        f"mp_nonbot={len(missing_mp_nonbot)} app_settings.my_puuid={missing_setting}",
        flush=True,
    )

    if not apply:
        return

    assert conflicts == 0, f"conflicting mappings ({conflicts}); aborting"
    assert unmatched_total == 0, f"unmatched participants ({unmatched_total}); aborting"
    assert len(mapping) == len(set(mapping.values())), (
        f"non-bijective mapping: keys={len(mapping)} unique_values={len(set(mapping.values()))}"
    )
    assert not missing_players, f"players without mapping: {len(missing_players)}"
    assert not missing_tracked, f"tracked_accounts without mapping: {len(missing_tracked)}"
    assert not missing_aliases, f"player_aliases without mapping: {len(missing_aliases)}"
    assert not missing_my_puuids, f"matches.my_puuid without mapping: {len(missing_my_puuids)}"
    assert not missing_mp_nonbot, f"non-bot match_participants without mapping: {len(missing_mp_nonbot)}"
    assert not missing_setting, "app_settings.my_puuid without mapping"

    collisions = [new_p for old_p, new_p in mapping.items() if new_p != old_p and new_p in missing_players]
    assert not collisions, f"target PUUID collides with unmapped player row: {len(collisions)}"

    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("CREATE TEMP TABLE pmap(old TEXT PRIMARY KEY, new TEXT NOT NULL UNIQUE)")
    conn.executemany("INSERT INTO pmap VALUES (?, ?)", mapping.items())
    prefix = "__MIG__"
    with conn:
        for table, col in TABLES:
            p1 = conn.execute(
                f"UPDATE {table} SET {col} = ? || (SELECT new FROM pmap WHERE old = {col}) "
                f"WHERE {col} IN (SELECT old FROM pmap)",
                (prefix,),
            )
            p2 = conn.execute(
                f"UPDATE {table} SET {col} = substr({col}, ?) "
                f"WHERE {col} LIKE ?",
                (len(prefix) + 1, f"{prefix}%"),
            )
            print(f"{table}.{col} updated={p1.rowcount} finalized={p2.rowcount}", flush=True)

        cur_s = conn.execute(
            "UPDATE app_settings SET value = (SELECT new FROM pmap WHERE old = value) "
            "WHERE key = 'my_puuid' AND value IN (SELECT old FROM pmap)"
        )
        print(f"app_settings.my_puuid updated={cur_s.rowcount}", flush=True)

    conn.execute("PRAGMA foreign_keys = ON")
    fk_errs = conn.execute("PRAGMA foreign_key_check").fetchall()
    assert len(fk_errs) == 0, f"foreign_key_check failed: {fk_errs[:5]}"
    print("foreign_key_check: 0 errors", flush=True)
    if setting_puuid and setting_puuid in mapping:
        print(f"new app_settings.my_puuid prefix: {mapping[setting_puuid][:16]}", flush=True)
    print("applied", flush=True)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], "--apply" in sys.argv))
