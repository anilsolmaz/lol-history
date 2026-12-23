"""One-off PUUID migration after switching to a Riot API key from a different application.

Riot PUUIDs are encrypted per API key, so every stored PUUID changes. Match-v5 returns the
new PUUIDs for every participant, so each stored match is re-fetched and old -> new PUUIDs
are mapped by (team_id, champion_id). Mapping is cached in <db>.puuid_map.json (resumable).

Usage:  set -a; . ./.env; set +a; python -m scripts.migrate_puuids data/lol_history.db [--apply]
Stop the service before --apply and back up the DB first.
"""
import asyncio, json, os, sqlite3, sys
from collections import defaultdict
from app.riot_client import RiotApiClient, RiotApiError
from app.constants import get_region_for_platform

TABLES = [("players", "puuid"), ("player_aliases", "puuid"), ("matches", "my_puuid"),
          ("match_participants", "puuid"), ("tracked_accounts", "puuid")]


async def main(db_path: str, apply: bool) -> None:
    map_path = db_path + ".puuid_map.json"
    mapping: dict[str, str] = json.load(open(map_path)) if os.path.exists(map_path) else {}
    done: set[str] = set(mapping.get("__done__", [])) if False else set()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    state_path = db_path + ".puuid_done.json"
    done = set(json.load(open(state_path))) if os.path.exists(state_path) else set()
    match_ids = [r[0] for r in conn.execute("SELECT match_id FROM matches ORDER BY game_creation DESC")]
    client = RiotApiClient(os.environ["RIOT_API_KEY"])
    conflicts = missing = 0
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
                    continue
                raise
            new_by_key = {(p["teamId"], p["championId"]): p["puuid"] for p in data["info"]["participants"]}
            rows = conn.execute(
                "SELECT puuid, team_id, champion_id FROM match_participants WHERE match_id=? AND is_bot=0", (mid,)
            ).fetchall()
            for r in rows:
                new = new_by_key.get((r["team_id"], r["champion_id"]))
                if not new or new == "BOT":
                    continue
                if mapping.setdefault(r["puuid"], new) != new:
                    conflicts += 1
            done.add(mid)
            if i % 25 == 0:
                json.dump(mapping, open(map_path, "w"))
                json.dump(sorted(done), open(state_path, "w"))
                print(f"{i}/{len(todo)} mapped={len(mapping)} missing={missing} conflicts={conflicts}", flush=True)
    finally:
        json.dump(mapping, open(map_path, "w"))
        json.dump(sorted(done), open(state_path, "w"))
        await client.close()
    print(f"fetch done: mapped={len(mapping)} missing={missing} conflicts={conflicts}")
    all_old = {r[0] for r in conn.execute("SELECT puuid FROM players")}
    print("players without mapping:", len(all_old - set(mapping)))
    if not apply:
        return
    assert conflicts == 0, "conflicting mappings; aborting"
    conn.execute("CREATE TEMP TABLE pmap(old TEXT PRIMARY KEY, new TEXT NOT NULL)")
    conn.executemany("INSERT INTO pmap VALUES (?,?)", mapping.items())
    with conn:
        for table, col in TABLES:
            cur = conn.execute(
                f"UPDATE {table} SET {col}=(SELECT new FROM pmap WHERE old={col}) "
                f"WHERE {col} IN (SELECT old FROM pmap)"
            )
            print(table, "updated", cur.rowcount)
    print("applied")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], "--apply" in sys.argv))
