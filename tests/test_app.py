"""Unit and integration tests for LoL History Tracker."""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings, mask_api_key
from app.database import Database
from app.ddragon import DDragonCache
from app.main import create_app
from app.riot_client import RiotApiClient, RiotApiKeyExpiredError

MY_PUUID = "puuid-me-jitanx"


def _make_match(
    match_id: str,
    game_creation: int,
    *,
    my_team: int = 100,
    my_win: bool = True,
    queue_id: int = 420,
    game_duration: int = 1800,
    extra_participants: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    participants: list[dict[str, Any]] = [
        {
            "puuid": MY_PUUID,
            "riotIdGameName": "JitanX",
            "riotIdTagline": "SFO",
            "teamId": my_team,
            "championId": 157,
            "championName": "Yasuo",
            "kills": 8,
            "deaths": 3,
            "assists": 6,
            "win": my_win,
            "teamPosition": "MIDDLE",
            "totalMinionsKilled": 180,
            "neutralMinionsKilled": 12,
        }
    ]
    if extra_participants:
        participants.extend(extra_participants)
    return {
        "metadata": {"matchId": match_id},
        "info": {
            "gameCreation": game_creation,
            "gameDuration": game_duration,
            "gameEndTimestamp": game_creation + game_duration * 1000,
            "queueId": queue_id,
            "gameMode": "CLASSIC",
            "participants": participants,
        },
    }


def _make_player(
    puuid: str,
    game_name: str,
    tag_line: str,
    team_id: int,
    win: bool,
    *,
    champ_id: int = 103,
    champ_name: str = "Ahri",
    kills: int = 5,
    deaths: int = 4,
    assists: int = 7,
) -> dict[str, Any]:
    return {
        "puuid": puuid,
        "riotIdGameName": game_name,
        "riotIdTagline": tag_line,
        "teamId": team_id,
        "championId": champ_id,
        "championName": champ_name,
        "kills": kills,
        "deaths": deaths,
        "assists": assists,
        "win": win,
        "teamPosition": "BOTTOM",
        "totalMinionsKilled": 150,
        "neutralMinionsKilled": 0,
    }


class FakeDDragon(DDragonCache):
    def __init__(self) -> None:
        super().__init__()
        self.version = "16.24.1"
        self._by_key = {
            157: {"id": "Yasuo", "key": 157, "name": "Yasuo", "icon_url": "https://cdn/Yasuo.png"},
            103: {"id": "Ahri", "key": 103, "name": "Ahri", "icon_url": "https://cdn/Ahri.png"},
            59: {"id": "JarvanIV", "key": 59, "name": "Jarvan IV", "icon_url": "https://cdn/JarvanIV.png"},
        }
        self._by_id_lower = {
            "yasuo": self._by_key[157],
            "ahri": self._by_key[103],
            "jarvaniv": self._by_key[59],
            "jarvan iv": self._by_key[59],
        }
        self._loaded = True

    async def load(self) -> None:
        return None


class FakeRiotClient(RiotApiClient):
    def __init__(self, api_key: str = "RGAPI-valid-test-key-1234", active_game: dict[str, Any] | None = None) -> None:
        super().__init__(api_key=api_key, rate_delay=0.0)
        self.active_game = active_game
        self.valid_keys = {api_key}

    async def get_account_by_riot_id(self, game_name, tag_line, region, *, priority=True, api_key_override=None):
        token = api_key_override if api_key_override is not None else self._api_key
        if token not in self.valid_keys:
            raise RiotApiKeyExpiredError("Forbidden", status_code=403)
        return {"puuid": MY_PUUID, "gameName": game_name, "tagLine": tag_line}

    async def get_account_by_puuid(self, puuid, region, *, priority=True, api_key_override=None):
        token = api_key_override if api_key_override is not None else self._api_key
        if token not in self.valid_keys:
            raise RiotApiKeyExpiredError("Forbidden", status_code=403)
        return {"puuid": MY_PUUID, "gameName": "JitanX", "tagLine": "SFO"}

    async def get_match_ids(self, puuid, region, *, start=0, count=100, end_time=None, start_time=None, priority=False):
        return []

    async def get_active_game(self, puuid, platform, *, priority=True):
        return self.active_game


def test_wal_mode_and_reverse_chronological_alias_preservation(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    try:
        assert db.get_journal_mode() == "wal"

        # Ingest NEWER match first (as happens during backfill)
        newer = _make_match(
            "NA1_200",
            game_creation=2000_000,
            my_team=100,
            my_win=True,
            extra_participants=[
                _make_player("puuid-cnc", "cncbunni", "NA1", team_id=100, win=True, champ_id=103, champ_name="Ahri")
            ],
        )
        # Ingest OLDER match second with old Riot ID
        older = _make_match(
            "NA1_100",
            game_creation=1000_000,
            my_team=100,
            my_win=False,
            extra_participants=[
                _make_player("puuid-cnc", "A24medaqu", "NA1", team_id=200, win=True, champ_id=59, champ_name="JarvanIV")
            ],
        )

        assert db.save_match(newer, MY_PUUID) is True
        # Duplicate insert must be idempotent
        assert db.save_match(newer, MY_PUUID) is False
        assert db.save_match(older, MY_PUUID) is True

        # Searching by OLD nick must return current nick with old nick in previous_names
        res = db.get_all_time_encounters(MY_PUUID, search="A24medaqu", min_games=2)
        assert res["total"] == 1
        item = res["items"][0]
        assert item["current_riot_id"] == "cncbunni#NA1"
        assert item["previous_names"] == ["A24medaqu#NA1"]
        assert item["total_games"] == 2
        assert item["my_wins"] == 1
        assert item["my_losses"] == 1
        assert item["same_team_games"] == 1
        assert item["enemy_team_games"] == 1

        # Relation filter checks
        assert db.get_all_time_encounters(MY_PUUID, relation="only_teammate", min_games=2)["total"] == 0
        assert db.get_all_time_encounters(MY_PUUID, relation="teammate", min_games=2)["total"] == 1
        assert db.get_all_time_encounters(MY_PUUID, nick_changed_only=True, min_games=2)["total"] == 1
    finally:
        db.close()


def test_unicode_diacritic_search_and_bot_exclusion(tmp_path: Path) -> None:
    db = Database(tmp_path / "unicode.db")
    try:
        m1 = _make_match(
            "NA1_1",
            1000_000,
            extra_participants=[
                _make_player("puuid-q", "Quetzälcoatl", "NA1", team_id=100, win=True),
                {"puuid": "BOT", "riotIdGameName": "Bot Yasuo", "teamId": 200, "championId": 1, "championName": "Annie", "win": False},
            ],
        )
        m2 = _make_match(
            "NA1_2",
            2000_000,
            extra_participants=[
                _make_player("puuid-q", "Quetzälcoatl", "NA1", team_id=200, win=False),
                {"puuid": "BOT", "riotIdGameName": "Bot Yasuo", "teamId": 200, "championId": 1, "championName": "Annie", "win": False},
            ],
        )
        db.save_match(m1, MY_PUUID)
        db.save_match(m2, MY_PUUID)

        res = db.get_all_time_encounters(MY_PUUID, search="quetzal", min_games=2)
        assert res["total"] == 1
        assert res["items"][0]["current_riot_id"] == "Quetzälcoatl#NA1"

        # BOT entries must never appear as repeat players
        all_res = db.get_all_time_encounters(MY_PUUID, min_games=1)
        assert all_res["total"] == 1
    finally:
        db.close()


def test_live_lobby_enrichment_and_preview_exclusion(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("RIOT_API_KEY=RGAPI-valid-test-key-1234\n", encoding="utf-8")
    settings = Settings(
        riot_api_key="RGAPI-valid-test-key-1234",
        riot_game_name="JitanX",
        riot_tag_line="SFO",
        riot_puuid=MY_PUUID,
        riot_platform="na1",
        riot_region="americas",
        db_path=tmp_path / "live.db",
        riot_rate_delay=0.0,
        host="127.0.0.1",
        port=8000,
        auto_backfill_on_startup=False,
        env_path=env_file,
    )

    active_game = {
        "gameId": 999888,
        "gameQueueConfigId": 420,
        "gameMode": "CLASSIC",
        "gameStartTime": 3000_000,
        "gameLength": 420,
        "participants": [
            {"puuid": MY_PUUID, "riotId": "JitanX#SFO", "teamId": 100, "championId": 157, "bot": False},
            {"puuid": "puuid-known", "riotId": "cncbunni#NA1", "teamId": 200, "championId": 103, "bot": False},
            {"puuid": "puuid-stranger", "riotId": "BrandNew#NA1", "teamId": 200, "championId": 59, "bot": False},
            {"puuid": "BOT", "riotId": "Practice Bot", "teamId": 100, "championId": 1, "bot": True},
        ],
    }

    fake_riot = FakeRiotClient(active_game=active_game)
    app = create_app(
        settings_override=settings,
        riot_override=fake_riot,
        ddragon_override=FakeDDragon(),
        auto_start_sync=False,
    )
    db: Database = app.state.db
    db.save_match(
        _make_match(
            "NA1_10",
            1000_000,
            my_team=100,
            my_win=False,
            extra_participants=[_make_player("puuid-known", "A24medaqu", "NA1", team_id=200, win=True, champ_id=59, champ_name="JarvanIV")],
        ),
        MY_PUUID,
    )
    db.save_match(
        _make_match(
            "NA1_20",
            2000_000,
            my_team=100,
            my_win=True,
            extra_participants=[_make_player("puuid-known", "cncbunni", "NA1", team_id=100, win=True, champ_id=103, champ_name="Ahri")],
        ),
        MY_PUUID,
    )

    with TestClient(app) as client:
        resp = client.get("/api/live?sync=false")
        assert resp.status_code == 200
        body = resp.json()
        assert body["in_game"] is True
        assert body["recognized_count"] == 1
        assert len(body["blue_team"]) == 2
        assert len(body["red_team"]) == 2

        rec = body["recognized_players"][0]
        assert rec["riot_id"] == "cncbunni#NA1"
        assert rec["encounter"]["next_encounter_number"] == 3
        assert rec["encounter"]["my_wins"] == 1
        assert rec["encounter"]["my_losses"] == 1
        assert rec["encounter"]["previous_names"] == ["A24medaqu#NA1"]
        assert len(rec["encounter"]["matches"]) == 2

        # Previewing NA1_20 must exclude NA1_20 itself and show only NA1_10 as prior history
        prev_resp = client.get("/api/live/preview?match_id=NA1_20")
        assert prev_resp.status_code == 200
        prev = prev_resp.json()
        assert prev["is_preview"] is True
        assert prev["recognized_count"] == 1
        assert prev["recognized_players"][0]["encounter"]["encounter_count"] == 1
        assert prev["recognized_players"][0]["encounter"]["matches"][0]["match_id"] == "NA1_10"


def test_api_key_update_validation_and_masking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    initial_key = "RGAPI-old-valid-key-0001"
    new_key = "RGAPI-new-valid-key-9999"
    env_file.write_text(f"RIOT_API_KEY={initial_key}\nCUSTOM_VAR=keepme\n", encoding="utf-8")
    monkeypatch.setenv("RIOT_API_KEY", initial_key)

    settings = Settings(
        riot_api_key=initial_key,
        riot_game_name="JitanX",
        riot_tag_line="SFO",
        riot_puuid=MY_PUUID,
        riot_platform="na1",
        riot_region="americas",
        db_path=tmp_path / "settings.db",
        riot_rate_delay=0.0,
        host="127.0.0.1",
        port=8000,
        auto_backfill_on_startup=False,
        env_path=env_file,
    )
    fake_riot = FakeRiotClient(api_key=initial_key)
    fake_riot.valid_keys.add(new_key)

    app = create_app(
        settings_override=settings,
        riot_override=fake_riot,
        ddragon_override=FakeDDragon(),
        auto_start_sync=False,
    )

    with TestClient(app) as client:
        # Masking check
        s_resp = client.get("/api/settings")
        assert s_resp.status_code == 200
        masked = s_resp.json()["masked_api_key"]
        assert initial_key not in masked
        assert masked == mask_api_key(initial_key)

        # Invalid key must return 400 and leave .env untouched
        bad = client.post("/api/settings/api-key", json={"api_key": "RGAPI-invalid-key-bad"})
        assert bad.status_code == 400
        assert initial_key in env_file.read_text(encoding="utf-8")

        # Valid key updates .env atomically with 0600 permissions and preserves other lines
        good = client.post("/api/settings/api-key", json={"api_key": new_key})
        assert good.status_code == 200
        assert good.json()["ok"] is True
        content = env_file.read_text(encoding="utf-8")
        assert f"RIOT_API_KEY={new_key}" in content
        assert "CUSTOM_VAR=keepme" in content
        mode = stat.S_IMODE(os.stat(env_file).st_mode)
        assert mode == 0o600


def test_riot_client_429_retry_after() -> None:
    calls = {"count": 0}
    notices: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(429, headers={"Retry-After": "1"}, text="rate limited")
        return httpx.Response(200, json={"puuid": MY_PUUID, "gameName": "JitanX", "tagLine": "SFO"})

    async def run() -> dict[str, Any]:
        client = RiotApiClient(api_key="RGAPI-test-1234", rate_delay=0.0, on_rate_limit=notices.append)
        await client._client.aclose()
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            return await client.get_account_by_riot_id("JitanX", "SFO", "americas")
        finally:
            await client.close()

    res = asyncio.run(run())
    assert res["puuid"] == MY_PUUID
    assert calls["count"] == 2
    assert notices == [2]


def test_refresh_repeat_player_identities_updates_renamed_player(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("RIOT_API_KEY=RGAPI-valid-test-key-1234\n", encoding="utf-8")
    settings = Settings(
        riot_api_key="RGAPI-valid-test-key-1234",
        riot_game_name="JitanX",
        riot_tag_line="SFO",
        riot_puuid=MY_PUUID,
        riot_platform="na1",
        riot_region="americas",
        db_path=tmp_path / "rename.db",
        riot_rate_delay=0.0,
        host="127.0.0.1",
        port=8000,
        auto_backfill_on_startup=False,
        env_path=env_file,
    )

    class RenameRiotClient(FakeRiotClient):
        async def get_account_by_puuid(self, puuid, region, *, priority=True, api_key_override=None):
            if puuid == "puuid-renamed":
                return {"puuid": puuid, "gameName": "cncbunni", "tagLine": "ono"}
            return {"puuid": puuid, "gameName": "JitanX", "tagLine": "SFO"}

    app = create_app(
        settings_override=settings,
        riot_override=RenameRiotClient(),
        ddragon_override=FakeDDragon(),
        auto_start_sync=False,
    )
    db: Database = app.state.db
    db.save_match(
        _make_match(
            "NA1_R1",
            1000_000,
            extra_participants=[_make_player("puuid-renamed", "A24medaqu", "1400", 100, True)],
        ),
        MY_PUUID,
    )
    db.save_match(
        _make_match(
            "NA1_R2",
            2000_000,
            extra_participants=[_make_player("puuid-renamed", "A24medaqu", "1400", 200, False)],
        ),
        MY_PUUID,
    )

    renamed = asyncio.run(app.state.sync.refresh_repeat_player_identities())
    assert renamed == 1

    with TestClient(app) as client:
        for query in ("cncbunni", "A24medaqu"):
            resp = client.get(f"/api/encounters?search={query}")
            assert resp.status_code == 200
            data = resp.json()
            assert data["total"] == 1
            item = data["items"][0]
            assert item["current_riot_id"] == "cncbunni#ono"
            assert item["previous_names"] == ["A24medaqu#1400"]

        detail = client.get("/api/encounters/puuid-renamed").json()
        alias_counts = {a["riot_id"]: a["match_count"] for a in detail["aliases"]}
        assert alias_counts["cncbunni#ono"] == 0
        assert alias_counts["A24medaqu#1400"] == 2


def test_multi_account_shared_match_perspectives_and_scoping(tmp_path: Path) -> None:
    db = Database(tmp_path / "multi.db")
    try:
        puuid_a = MY_PUUID
        puuid_b = "puuid-alt-tr1"
        puuid_renamed = "puuid-renamed-only-a"

        # Account A plays an extra match with a renamed player (Account B is NOT in this match)
        db.save_match(
            _make_match(
                "NA1_ONLY_A_1",
                1000_000,
                my_team=100,
                my_win=True,
                extra_participants=[_make_player(puuid_renamed, "OldNick", "NA1", 100, True)],
            ),
            puuid_a,
        )
        db.save_match(
            _make_match(
                "NA1_ONLY_A_2",
                2000_000,
                my_team=100,
                my_win=False,
                extra_participants=[_make_player(puuid_renamed, "NewNick", "NA1", 200, True)],
            ),
            puuid_a,
        )

        # Shared match: Account A (team 100, WIN) vs Account B (team 200, LOSS)
        shared = _make_match(
            "NA1_SHARED",
            3000_000,
            my_team=100,
            my_win=True,
            extra_participants=[_make_player(puuid_b, "JitanX", "TR1", 200, False, champ_id=103, champ_name="Ahri")],
        )
        assert db.save_match(shared, puuid_a) is True
        # Saving the same match again for Account B must be diff-only (no duplicate)
        assert db.save_match(shared, puuid_b) is False

        stats_a = db.get_overview_stats(puuid_a)
        stats_b = db.get_overview_stats(puuid_b)
        assert stats_a["total_matches"] == 3
        assert stats_a["wins"] == 2 and stats_a["losses"] == 1
        assert stats_a["nick_changed_players"] == 1

        # Account B perspective: 1 match, 0W-1L, and MUST NOT see Account A's nick-changed player
        assert stats_b["total_matches"] == 1
        assert stats_b["wins"] == 0 and stats_b["losses"] == 1
        assert stats_b["nick_changed_players"] == 0

        # Each sees the other as enemy with opposite win/loss
        enc_a = db.get_all_time_encounters(puuid_a, search="JitanX#TR1", min_games=1)
        assert enc_a["total"] == 1
        assert enc_a["items"][0]["my_wins"] == 1 and enc_a["items"][0]["enemy_team_games"] == 1

        enc_b = db.get_all_time_encounters(puuid_b, search="JitanX#SFO", min_games=1)
        assert enc_b["total"] == 1
        assert enc_b["items"][0]["my_losses"] == 1 and enc_b["items"][0]["enemy_team_games"] == 1

        # Match preview from Account B's perspective reports LOSS
        bundle_b = db.get_match_with_participants("NA1_SHARED", puuid_b)
        assert bundle_b is not None
        assert bundle_b["match"]["my_win"] == 0
    finally:
        db.close()


def test_account_crud_and_diff_only_readd(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("RIOT_API_KEY=RGAPI-valid-test-key-1234\n", encoding="utf-8")
    settings = Settings(
        riot_api_key="RGAPI-valid-test-key-1234",
        riot_game_name="JitanX",
        riot_tag_line="SFO",
        riot_puuid=MY_PUUID,
        riot_platform="na1",
        riot_region="americas",
        db_path=tmp_path / "crud.db",
        riot_rate_delay=0.0,
        host="127.0.0.1",
        port=8000,
        auto_backfill_on_startup=False,
        env_path=env_file,
    )

    tr_puuid = "puuid-jitanx-tr1"
    fetched_matches: list[str] = []

    class MultiRiotClient(FakeRiotClient):
        async def get_account_by_riot_id(self, game_name, tag_line, region, *, priority=True, api_key_override=None):
            if tag_line.upper() == "TR1" and region == "europe":
                return {"puuid": tr_puuid, "gameName": game_name, "tagLine": "TR1"}
            return {"puuid": MY_PUUID, "gameName": game_name, "tagLine": tag_line}

        async def get_account_by_puuid(self, puuid, region, *, priority=True, api_key_override=None):
            if puuid == tr_puuid:
                return {"puuid": tr_puuid, "gameName": "JitanX", "tagLine": "TR1"}
            return {"puuid": MY_PUUID, "gameName": "JitanX", "tagLine": "SFO"}

        async def get_match_ids(self, puuid, region, *, start=0, count=100, end_time=None, start_time=None, priority=False):
            if puuid == tr_puuid and start == 0:
                return ["TR1_100"]
            return []

        async def get_match(self, match_id, region, *, priority=False):
            fetched_matches.append(match_id)
            return {
                "metadata": {"matchId": match_id},
                "info": {
                    "gameCreation": 5000_000,
                    "gameDuration": 1500,
                    "gameEndTimestamp": 6500_000,
                    "queueId": 420,
                    "gameMode": "CLASSIC",
                    "participants": [
                        _make_player(tr_puuid, "JitanX", "TR1", 100, True),
                    ],
                },
            }

    app = create_app(
        settings_override=settings,
        riot_override=MultiRiotClient(),
        ddragon_override=FakeDDragon(),
        auto_start_sync=False,
    )

    with TestClient(app) as client:
        # Cannot delete the last remaining account
        last_del = client.delete(f"/api/accounts/{MY_PUUID}")
        assert last_del.status_code == 400

        # Add TR1 account using smart riot_id format
        add_res = client.post("/api/accounts", json={"riot_id": "JitanX#TR1", "platform": "tr1"})
        assert add_res.status_code == 200
        added = add_res.json()["account"]
        assert added["puuid"] == tr_puuid
        assert added["region"] == "europe"
        assert len(add_res.json()["accounts"]) == 2

        # Wait for background backfill triggered by POST /api/accounts to finish
        import time

        def wait_sync(puuid: str) -> dict[str, Any]:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                st = client.get(f"/api/sync/status?puuid={puuid}").json()
                if not st["is_running"] and st["state"] in ("completed", "error", "api_key_expired"):
                    return st
                time.sleep(0.05)
            raise AssertionError(f"Backfill did not complete for {puuid}")

        st1 = wait_sync(tr_puuid)
        assert st1["state"] == "completed"
        assert st1["total_in_db"] == 1
        assert fetched_matches == ["TR1_100"]

        # Remove TR1 tab (matches MUST stay archived in SQLite!)
        del_res = client.delete(f"/api/accounts/{tr_puuid}")
        assert del_res.status_code == 200
        assert len(del_res.json()["accounts"]) == 1

        # Re-add TR1 -> backfill is diff-only so TR1_100 is NOT re-fetched!
        readd = client.post("/api/accounts", json={"game_name": "JitanX", "tag_line": "TR1", "platform": "tr1"})
        assert readd.status_code == 200
        assert readd.json()["account"]["match_count"] == 1
        st2 = wait_sync(tr_puuid)
        assert st2["state"] == "completed"
        assert st2["fetched_this_run"] == 0
        assert fetched_matches == ["TR1_100"]


def test_live_game_cooldown_per_account(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("RIOT_API_KEY=RGAPI-valid-test-key-1234\n", encoding="utf-8")
    settings = Settings(
        riot_api_key="RGAPI-valid-test-key-1234",
        riot_game_name="JitanX",
        riot_tag_line="SFO",
        riot_puuid=MY_PUUID,
        riot_platform="na1",
        riot_region="americas",
        db_path=tmp_path / "cd.db",
        riot_rate_delay=0.0,
        host="127.0.0.1",
        port=8000,
        auto_backfill_on_startup=False,
        env_path=env_file,
        live_check_cooldown_sec=8,
    )

    tr_puuid = "puuid-tr-cd"
    live_calls: list[tuple[str, str]] = []

    class CountingLiveRiot(FakeRiotClient):
        async def get_account_by_riot_id(self, game_name, tag_line, region, *, priority=True, api_key_override=None):
            if tag_line == "TR1":
                return {"puuid": tr_puuid, "gameName": game_name, "tagLine": "TR1"}
            return {"puuid": MY_PUUID, "gameName": game_name, "tagLine": tag_line}

        async def get_account_by_puuid(self, puuid, region, *, priority=True, api_key_override=None):
            if puuid == tr_puuid:
                return {"puuid": tr_puuid, "gameName": "JitanX", "tagLine": "TR1"}
            return {"puuid": MY_PUUID, "gameName": "JitanX", "tagLine": "SFO"}

        async def get_active_game(self, puuid, platform, *, priority=True):
            live_calls.append((puuid, platform))
            return None

    app = create_app(
        settings_override=settings,
        riot_override=CountingLiveRiot(),
        ddragon_override=FakeDDragon(),
        auto_start_sync=False,
    )
    app.state.db.upsert_tracked_account(tr_puuid, "JitanX", "TR1", "tr1", "europe")

    with TestClient(app) as client:
        r1 = client.get(f"/api/live?puuid={MY_PUUID}&sync=false").json()
        assert r1["cached"] is False
        assert r1["cooldown_seconds"] == 8
        assert len(live_calls) == 1

        # Second call immediately hits cooldown cache (ZERO extra Riot API calls)
        r2 = client.get(f"/api/live?puuid={MY_PUUID}&sync=false").json()
        assert r2["cached"] is True
        assert 1 <= r2["cooldown_remaining_sec"] <= 8
        assert len(live_calls) == 1

        # Different account has independent cooldown
        r3 = client.get(f"/api/live?puuid={tr_puuid}&sync=false").json()
        assert r3["cached"] is False
        assert len(live_calls) == 2
        assert live_calls[1] == (tr_puuid, "tr1")

        # Updating API key clears cooldown cache
        upd = client.post("/api/settings/api-key", json={"api_key": "RGAPI-valid-test-key-1234"})
        assert upd.status_code == 200
        r4 = client.get(f"/api/live?puuid={MY_PUUID}&sync=false").json()
        assert r4["cached"] is False
        assert len(live_calls) == 3


