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

from app.config import Settings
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
            157: {
                "id": "Yasuo",
                "key": 157,
                "name": "Yasuo",
                "icon_url": "https://cdn/Yasuo.png",
                "loading_url": "https://cdn/loading/Yasuo_0.jpg",
            },
            103: {
                "id": "Ahri",
                "key": 103,
                "name": "Ahri",
                "icon_url": "https://cdn/Ahri.png",
                "loading_url": "https://cdn/loading/Ahri_0.jpg",
            },
            59: {
                "id": "JarvanIV",
                "key": 59,
                "name": "Jarvan IV",
                "icon_url": "https://cdn/JarvanIV.png",
                "loading_url": "https://cdn/loading/JarvanIV_0.jpg",
            },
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

    async def get_account_by_riot_id(self, game_name, tag_line, region, *, priority=True):
        if self._api_key not in self.valid_keys:
            raise RiotApiKeyExpiredError("Forbidden", status_code=403)
        return {"puuid": MY_PUUID, "gameName": game_name, "tagLine": tag_line}

    async def get_account_by_puuid(self, puuid, region, *, priority=True):
        if self._api_key not in self.valid_keys:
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


def test_api_key_endpoints_removed_and_secret_protected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    initial_key = "RGAPI-old-valid-key-0001"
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
    assert initial_key not in repr(settings)

    fake_riot = FakeRiotClient(api_key=initial_key)
    assert not hasattr(fake_riot, "api_key")
    assert not hasattr(fake_riot, "set_api_key")
    assert fake_riot.has_api_key is True

    app = create_app(
        settings_override=settings,
        riot_override=fake_riot,
        ddragon_override=FakeDDragon(),
        auto_start_sync=False,
    )

    with TestClient(app) as client:
        assert client.get("/api/settings").status_code == 404
        assert client.post("/api/settings/api-key", json={"api_key": "RGAPI-new-valid-key-9999"}).status_code == 404

        overview = client.get("/api/overview")
        assert overview.status_code == 200
        overview_text = overview.text
        assert initial_key not in overview_text
        assert "masked_api_key" not in overview_text
        assert "has_api_key" not in overview_text

        health = client.get("/api/health")
        assert health.status_code == 200
        assert initial_key not in health.text
        assert "masked_api_key" not in health.text
        assert "has_api_key" not in health.text

        index_html = client.get("/")
        assert index_html.status_code == 200
        for forbidden in ("apiKeyModal", "openApiKeyBtn", "bannerUpdateKeyBtn", "/api/settings/api-key"):
            assert forbidden not in index_html.text

        assert env_file.read_text(encoding="utf-8") == f"RIOT_API_KEY={initial_key}\nCUSTOM_VAR=keepme\n"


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
        async def get_account_by_puuid(self, puuid, region, *, priority=True):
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
        async def get_account_by_riot_id(self, game_name, tag_line, region, *, priority=True):
            if tag_line.upper() == "TR1" and region == "europe":
                return {"puuid": tr_puuid, "gameName": game_name, "tagLine": "TR1"}
            return {"puuid": MY_PUUID, "gameName": game_name, "tagLine": tag_line}

        async def get_account_by_puuid(self, puuid, region, *, priority=True):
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
        async def get_account_by_riot_id(self, game_name, tag_line, region, *, priority=True):
            if tag_line == "TR1":
                return {"puuid": tr_puuid, "gameName": game_name, "tagLine": "TR1"}
            return {"puuid": MY_PUUID, "gameName": game_name, "tagLine": tag_line}

        async def get_account_by_puuid(self, puuid, region, *, priority=True):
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

        # Clearing live cache resets cooldown cache
        app.state.sync.clear_live_cache()
        r4 = client.get(f"/api/live?puuid={MY_PUUID}&sync=false").json()
        assert r4["cached"] is False
        assert len(live_calls) == 3


def _make_rich_participant(
    puuid: str,
    game_name: str,
    tag_line: str,
    team_id: int,
    win: bool,
    *,
    champ_id: int = 103,
    champ_name: str = "Ahri",
    pos: str = "MIDDLE",
    kills: int = 5,
    deaths: int = 4,
    assists: int = 7,
    cs: int = 180,
    dmg: int = 18000,
    dmg_taken: int = 14000,
    gold: int = 12000,
    vision: int = 24,
    level: int = 15,
    items: list[int] | None = None,
) -> dict[str, Any]:
    item_list = (items or [1055, 3006, 3031, 0, 0, 0, 3340]) + [0] * 7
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
        "teamPosition": pos,
        "totalMinionsKilled": cs,
        "neutralMinionsKilled": 0,
        "totalDamageDealtToChampions": dmg,
        "totalDamageTaken": dmg_taken,
        "goldEarned": gold,
        "visionScore": vision,
        "champLevel": level,
        "item0": item_list[0],
        "item1": item_list[1],
        "item2": item_list[2],
        "item3": item_list[3],
        "item4": item_list[4],
        "item5": item_list[5],
        "item6": item_list[6],
        "doubleKills": 1 if kills >= 8 else 0,
        "tripleKills": 0,
        "quadraKills": 0,
        "pentaKills": 0,
    }


def test_scoring_mvp_ace_and_feed_detection() -> None:
    from app.scoring import compute_match_scores

    participants = [
        _make_rich_participant("blue-top", "BlueTop", "NA1", 100, True, pos="TOP", kills=4, deaths=3, assists=6, cs=200, dmg=19000, gold=12500, vision=22),
        _make_rich_participant("blue-jg", "BlueJg", "NA1", 100, True, pos="JUNGLE", kills=5, deaths=4, assists=9, cs=170, dmg=16000, gold=12000, vision=28),
        _make_rich_participant("blue-carry", "BlueCarry", "NA1", 100, True, pos="MIDDLE", kills=14, deaths=2, assists=10, cs=240, dmg=38000, gold=16500, vision=26),
        _make_rich_participant("blue-adc", "BlueAdc", "NA1", 100, True, pos="BOTTOM", kills=6, deaths=4, assists=7, cs=215, dmg=23000, gold=13200, vision=18),
        _make_rich_participant("blue-sup", "BlueSup", "NA1", 100, True, pos="UTILITY", kills=1, deaths=3, assists=18, cs=32, dmg=9000, gold=8800, vision=65),
        _make_rich_participant("red-top", "RedTop", "NA1", 200, False, pos="TOP", kills=2, deaths=6, assists=3, cs=165, dmg=15000, gold=10100, vision=18),
        _make_rich_participant("red-jg", "RedJg", "NA1", 200, False, pos="JUNGLE", kills=3, deaths=5, assists=4, cs=155, dmg=14000, gold=10500, vision=24),
        _make_rich_participant("red-ace", "RedAce", "NA1", 200, False, pos="MIDDLE", kills=11, deaths=3, assists=8, cs=230, dmg=34000, gold=14800, vision=24),
        _make_rich_participant("red-feed", "RedFeed", "NA1", 200, False, pos="BOTTOM", kills=0, deaths=11, assists=2, cs=90, dmg=5000, gold=7200, vision=8),
        _make_rich_participant("red-sup", "RedSup", "NA1", 200, False, pos="UTILITY", kills=0, deaths=5, assists=10, cs=25, dmg=6500, gold=7000, vision=48),
    ]
    scores = compute_match_scores(participants, game_duration=1800, is_remake=False, stats_enriched=True)
    assert len(scores) == 10
    assert scores["blue-carry"]["perf_tag"] == "mvp"
    assert scores["red-ace"]["perf_tag"] == "ace"
    assert scores["red-feed"]["perf_tag"] == "feed"
    assert sorted(v["perf_rank"] for v in scores.values()) == list(range(1, 11))
    assert all(1.0 <= v["perf_score"] <= 10.0 for v in scores.values())


def test_rich_stats_migration_and_on_demand_match_enrichment(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("RIOT_API_KEY=RGAPI-valid-test-key-1234\n", encoding="utf-8")
    settings = Settings(
        riot_api_key="RGAPI-valid-test-key-1234",
        riot_game_name="JitanX",
        riot_tag_line="SFO",
        riot_puuid=MY_PUUID,
        riot_platform="na1",
        riot_region="americas",
        db_path=tmp_path / "enrich.db",
        riot_rate_delay=0.0,
        host="127.0.0.1",
        port=8000,
        auto_backfill_on_startup=False,
        env_path=env_file,
    )

    match_id = "NA1_9001"
    full_match = {
        "metadata": {"matchId": match_id},
        "info": {
            "gameCreation": 4000_000,
            "gameDuration": 1800,
            "gameEndTimestamp": 5800_000,
            "queueId": 420,
            "gameMode": "CLASSIC",
            "participants": [
                _make_rich_participant(MY_PUUID, "JitanX", "SFO", 100, True, champ_id=157, champ_name="Yasuo", pos="MIDDLE", kills=9, deaths=3, assists=7, cs=220, dmg=29500, gold=14200, vision=25, level=16, items=[3006, 3031, 6673, 0, 0, 0, 3340]),
                _make_rich_participant("puuid-target", "TargetGuy", "NA1", 200, False, champ_id=103, champ_name="Ahri", pos="MIDDLE", kills=1, deaths=9, assists=2, cs=120, dmg=9200, gold=8600, vision=11, level=12, items=[1056, 3020, 0, 0, 0, 0, 3340]),
            ],
        },
    }

    fetch_count = {"n": 0}

    class EnrichRiotClient(FakeRiotClient):
        async def get_match(self, mid, region, *, priority=False):
            fetch_count["n"] += 1
            assert mid == match_id
            return full_match

    app = create_app(
        settings_override=settings,
        riot_override=EnrichRiotClient(),
        ddragon_override=FakeDDragon(),
        auto_start_sync=False,
    )
    db: Database = app.state.db
    db.save_match(full_match, MY_PUUID)

    # Simulate legacy unenriched row
    with db._lock:
        db._conn.execute("UPDATE matches SET stats_enriched = 0 WHERE match_id = ?", (match_id,))
        db._conn.execute(
            """
            UPDATE match_participants
            SET total_damage_dealt_to_champions = 0, gold_earned = 0,
                vision_score = 0, champ_level = 0, items_json = '[]'
            WHERE match_id = ?
            """,
            (match_id,),
        )
        db._conn.commit()

    with TestClient(app) as client:
        r1 = client.get(f"/api/matches/{match_id}?account_puuid={MY_PUUID}&focus_puuid=puuid-target")
        assert r1.status_code == 200
        body = r1.json()
        assert body["stats_enriched"] is True
        assert body["blue_team"]["team_label"] == "Blue Team"
        assert body["red_team"]["team_label"] == "Red Team"
        assert fetch_count["n"] == 1

        all_players = body["blue_team"]["players"] + body["red_team"]["players"]
        me = next(p for p in all_players if p["puuid"] == MY_PUUID)
        tgt = next(p for p in all_players if p["puuid"] == "puuid-target")
        assert me["is_me"] is True
        assert tgt["is_focused"] is True
        assert me["total_damage_dealt_to_champions"] == 29500
        assert me["gold_earned"] == 14200
        assert me["vision_score"] == 25
        assert me["champ_level"] == 16
        assert len(me["item_icons"]) == 7
        assert me["item_icons"][0]["id"] == 3006 and me["item_icons"][0]["icon_url"].endswith("/3006.png")
        assert 1.0 <= me["perf_score"] <= 10.0
        assert 1.0 <= tgt["perf_score"] <= 10.0

        # Second call must read strictly from SQLite without hitting Riot API again
        r2 = client.get(f"/api/matches/{match_id}?account_puuid={MY_PUUID}")
        assert r2.status_code == 200
        assert r2.json()["stats_enriched"] is True
        assert fetch_count["n"] == 1


def test_encounters_include_player_scores_and_sorting(tmp_path: Path) -> None:
    db = Database(tmp_path / "scores_sort.db")
    try:
        for idx, ts in enumerate((1000_000, 2000_000), start=1):
            match_json = {
                "metadata": {"matchId": f"NA1_S{idx}"},
                "info": {
                    "gameCreation": ts,
                    "gameDuration": 1800,
                    "gameEndTimestamp": ts + 1800_000,
                    "queueId": 420,
                    "gameMode": "CLASSIC",
                    "participants": [
                        _make_rich_participant(MY_PUUID, "JitanX", "SFO", 100, True, champ_id=157, champ_name="Yasuo", pos="TOP", kills=5, deaths=3, assists=5, cs=180, dmg=18000, gold=12000, vision=20),
                        _make_rich_participant("puuid-carry", "CarryGod", "NA1", 100, True, champ_id=103, champ_name="Ahri", pos="MIDDLE", kills=13, deaths=1, assists=9, cs=245, dmg=36000, gold=16000, vision=28),
                        _make_rich_participant("puuid-red-ace", "RedAce", "NA1", 200, False, champ_id=103, champ_name="Ahri", pos="MIDDLE", kills=8, deaths=3, assists=4, cs=215, dmg=29000, gold=13500, vision=22),
                        _make_rich_participant("puuid-feeder", "FeederGuy", "NA1", 200, False, champ_id=59, champ_name="JarvanIV", pos="JUNGLE", kills=0, deaths=10, assists=1, cs=95, dmg=6000, gold=7400, vision=10),
                    ],
                },
            }
            db.save_match(match_json, MY_PUUID)

        desc = db.get_all_time_encounters(MY_PUUID, sort="player_score_desc", min_games=2)
        assert desc["total"] == 3
        carry, feeder = desc["items"][0], desc["items"][-1]
        assert carry["puuid"] == "puuid-carry"
        assert carry["avg_kills"] == 13.0 and carry["avg_deaths"] == 1.0 and carry["avg_assists"] == 9.0
        assert carry["kda_ratio"] == 22.0
        assert carry["avg_perf_score"] > feeder["avg_perf_score"]
        assert carry["mvp_ace_count"] >= 1
        assert carry["feed_count"] == 0

        asc = db.get_all_time_encounters(MY_PUUID, sort="player_score_asc", min_games=2)
        assert asc["items"][0]["puuid"] == "puuid-feeder"
        assert asc["items"][0]["feed_count"] >= 1

        detail = db.get_player_detail("puuid-feeder", MY_PUUID)
        assert detail is not None
        assert detail["avg_perf_score"] == feeder["avg_perf_score"]
        assert detail["avg_cs_per_min"] > 0
        assert detail["feed_count"] >= 1
        assert detail["matches"][0]["their_perf_tag"] == "feed"
        assert 1.0 <= detail["matches"][0]["their_perf_score"] <= 10.0
    finally:
        db.close()


def test_overview_falls_back_on_stale_puuid(tmp_path: Path) -> None:
    settings = Settings(
        riot_api_key="RGAPI-test-key",
        riot_game_name="JitanX",
        riot_tag_line="SFO",
        riot_puuid=MY_PUUID,
        riot_platform="na1",
        riot_region="americas",
        db_path=tmp_path / "overview_fallback.db",
        riot_rate_delay=0.0,
        host="127.0.0.1",
        port=8000,
        auto_backfill_on_startup=False,
        env_path=tmp_path / ".env",
    )
    app = create_app(
        settings_override=settings,
        riot_override=FakeRiotClient(api_key="RGAPI-test-key"),
        ddragon_override=FakeDDragon(),
        auto_start_sync=False,
    )
    with TestClient(app) as client:
        resp = client.get("/api/overview?puuid=stale-unknown-puuid")
        assert resp.status_code == 200
        body = resp.json()
        assert body["account"]["puuid"] == MY_PUUID
        assert body["account"]["riot_id"] == "JitanX#SFO"


def test_migrate_match_participants_disambiguates_arena_duplicates() -> None:
    from scripts.migrate_puuids import match_participants

    db_rows = [
        {
            "puuid": "old-quiyra",
            "team_id": 200,
            "champion_id": 254,
            "kills": 10,
            "deaths": 6,
            "assists": 3,
            "cs": 0,
            "win": 0,
            "riot_id": "Quiyra#TR1",
        },
        {
            "puuid": "old-jitanx",
            "team_id": 200,
            "champion_id": 254,
            "kills": 3,
            "deaths": 7,
            "assists": 7,
            "cs": 0,
            "win": 0,
            "riot_id": "JitanX#TR1",
        },
    ]
    riot_participants = [
        {
            "puuid": "new-jitanx",
            "teamId": 200,
            "championId": 254,
            "kills": 3,
            "deaths": 7,
            "assists": 7,
            "totalMinionsKilled": 0,
            "neutralMinionsKilled": 0,
            "win": False,
            "riotIdGameName": "JitanX",
            "riotIdTagline": "TR1",
        },
        {
            "puuid": "new-quiyra",
            "teamId": 200,
            "championId": 254,
            "kills": 10,
            "deaths": 6,
            "assists": 3,
            "totalMinionsKilled": 0,
            "neutralMinionsKilled": 0,
            "win": False,
            "riotIdGameName": "Quiyra",
            "riotIdTagline": "TR1",
        },
    ]

    pairs, unmatched = match_participants(db_rows, riot_participants, match_id="TR1_1601066423")
    assert unmatched == 0
    assert dict(pairs) == {
        "old-quiyra": "new-quiyra",
        "old-jitanx": "new-jitanx",
    }



def test_lobby_analysis_summary_and_endpoint_guard(tmp_path: Path) -> None:
    import time
    from app.lobby_analysis import extract_game, summarize_games

    ddragon = FakeDDragon()

    def match(i: int, win: bool, deaths: int, *, puuid: str = "P", champ_id: int = 59, champ_name: str = "JarvanIV") -> dict[str, Any]:
        me = {"puuid": puuid, "teamId": 100, "win": win, "kills": 10, "deaths": deaths, "assists": 5,
              "championId": champ_id, "championName": champ_name, "teamPosition": "JUNGLE",
              "totalMinionsKilled": 180, "neutralMinionsKilled": 20, "visionScore": 25,
              "totalDamageDealtToChampions": 30000, "goldEarned": 12000}
        mate = {"puuid": "Q", "teamId": 100, "kills": 2, "deaths": 2, "assists": 2,
                "totalDamageDealtToChampions": 10000}
        return {"metadata": {"matchId": f"NA1_{i}"},
                "info": {"gameDuration": 1800, "queueId": 420, "gameMode": "CLASSIC",
                         "gameCreation": 1000 + i, "participants": [me, mate]}}

    games = [extract_game(match(i, True, 2), "P", ddragon=ddragon) for i in range(6)]
    assert all(games)
    assert games[0]["champion_name"] == "Jarvan IV"
    assert games[0]["perf_score"] >= 7.0
    sm = summarize_games(games, "Jarvan IV", 59)
    assert sm["valid_games"] == 6 and sm["winrate"] == 100 and sm["streak"] == 6
    assert sm["avg_score"] >= 7.0
    assert sm["mvp_count"] == 6
    assert sm["main_role"] == "Jungle"
    labels = {t["label"] for t in sm["traits"]}
    assert "6W Streak" in labels
    assert "Main 6/6" in labels
    assert "6× MVP" in labels
    assert not any(k.startswith("OTP:") for k in labels)
    assert all(t.get("detail") for t in sm["traits"])
    assert extract_game(match(1, True, 1), "nobody") is None

    # API endpoint guard (409 when idle) + live lobby analysis + stale-PUUID fallback + encounter metadata
    repeat_puuid = "puuid-repeat-enemy"

    class AnalysisRiotClient(FakeRiotClient):
        async def get_match_ids(self, puuid, region, *, start=0, count=100, end_time=None, start_time=None, priority=False):
            return [f"NA1_HIST_{puuid}_1", f"NA1_HIST_{puuid}_2"] if puuid in (MY_PUUID, repeat_puuid) else []

        async def get_match(self, match_id: str, region: str, *, priority: bool = False):
            puuid = repeat_puuid if repeat_puuid in match_id else MY_PUUID
            return match(1, True, 3, puuid=puuid, champ_id=59, champ_name="JarvanIV")

    settings = Settings(
        riot_api_key="RGAPI-test-key",
        riot_game_name="JitanX",
        riot_tag_line="SFO",
        riot_puuid=MY_PUUID,
        riot_platform="na1",
        riot_region="americas",
        db_path=tmp_path / "analysis_api.db",
        riot_rate_delay=0.0,
        host="127.0.0.1",
        port=8000,
        auto_backfill_on_startup=False,
        env_path=tmp_path / ".env",
    )
    active_game = {
        "gameId": 999111222,
        "gameQueueConfigId": 420,
        "gameStartTime": 1_700_000_500_000,
        "gameLength": 120,
        "gameMode": "CLASSIC",
        "participants": [
            {"puuid": MY_PUUID, "riotId": "JitanX#SFO", "teamId": 100, "championId": 157, "bot": False},
            {"puuid": repeat_puuid, "riotId": "Nemesis#NA1", "teamId": 200, "championId": 59, "bot": False},
        ],
    }
    fake_riot = AnalysisRiotClient(api_key="RGAPI-test-key", active_game=active_game)
    app = create_app(
        settings_override=settings,
        riot_override=fake_riot,
        ddragon_override=ddragon,
        auto_start_sync=False,
    )
    with TestClient(app) as client:
        # Seed a prior match so Nemesis#NA1 is recognized in the live lobby.
        app.state.db.save_match(
            _make_match(
                "NA1_PAST_1",
                1_700_000_000_000,
                my_win=True,
                extra_participants=[_make_player(repeat_puuid, "OldNemesis", "NA1", 200, False, champ_id=103, champ_name="Ahri")],
            ),
            MY_PUUID,
        )
        # 409 before any live lobby is cached.
        assert client.post("/api/live/analysis").status_code == 409

        # Populate live cache via /api/live.
        live_resp = client.get("/api/live?sync=false")
        assert live_resp.status_code == 200
        assert live_resp.json()["in_game"] is True
        assert live_resp.json()["recognized_count"] == 1

        # Start analysis using a stale/unknown puuid (must fall back to primary account).
        start_resp = client.post("/api/live/analysis?puuid=stale-unknown-puuid")
        assert start_resp.status_code == 200
        job = start_resp.json()
        assert job["platform"] == "na1"
        assert job["recognized_count"] == 1
        job_id = job["job_id"]

        for _ in range(40):
            poll = client.get(f"/api/live/analysis/{job_id}")
            assert poll.status_code == 200
            data = poll.json()
            if data["status"] == "done":
                break
            time.sleep(0.05)

        assert data["status"] == "done"
        by_puuid = {p["puuid"]: p for p in data["players"]}
        enemy = by_puuid[repeat_puuid]
        assert enemy["is_recognized"] is True
        assert enemy["champion_loading"] == "https://cdn/loading/JarvanIV_0.jpg"
        assert enemy["games_fetched"] == 2
        assert enemy["games_total"] == 2
        assert enemy["encounter"] is not None
        assert enemy["encounter"]["next_encounter_number"] == 2
        assert enemy["summary"]["valid_games"] == 2
        assert enemy["summary"]["avg_score"] > 0
        assert enemy["summary"]["recent"][0]["perf_score"] > 0
        assert enemy["summary"]["top_champions"][0]["name"] == "Jarvan IV"


def test_recent_matches_repeat_count(tmp_path: Path) -> None:
    db = Database(tmp_path / "repeat_recent.db")
    try:
        repeat_a = "puuid-repeat-a"
        repeat_b = "puuid-repeat-b"
        unique_c = "puuid-unique-c"
        db.save_match(
            _make_match(
                "NA1_R1",
                1_700_000_100_000,
                extra_participants=[
                    _make_player(repeat_a, "RepA", "NA1", 200, False),
                    _make_player(repeat_b, "RepB", "NA1", 100, True),
                    _make_player("BOT_1", "BotOne", "BOT", 200, False),
                ],
            ),
            MY_PUUID,
        )
        db.save_match(
            _make_match(
                "NA1_R2",
                1_700_000_200_000,
                extra_participants=[
                    _make_player(repeat_a, "RepA", "NA1", 200, False),
                    _make_player(repeat_b, "RepB", "NA1", 100, True),
                    _make_player("BOT_1", "BotOne", "BOT", 200, False),
                ],
            ),
            MY_PUUID,
        )
        db.save_match(
            _make_match(
                "NA1_R3",
                1_700_000_300_000,
                extra_participants=[
                    _make_player(unique_c, "OnlyOnce", "NA1", 200, False),
                    _make_player("BOT_1", "BotOne", "BOT", 200, False),
                ],
            ),
            MY_PUUID,
        )
        recent = db.get_recent_matches(MY_PUUID, limit=5)
        counts = {r["match_id"]: r["repeat_count"] for r in recent}
        assert counts == {
            "NA1_R3": 0,  # Only BOT_1 repeats, which must be ignored
            "NA1_R2": 2,  # repeat_a + repeat_b
            "NA1_R1": 2,  # repeat_a + repeat_b
        }
    finally:
        db.close()


def test_infer_team_roles_and_aram_exclusion() -> None:
    from app.roles import infer_team_roles

    team = [
        {"puuid": "p_sup", "champion_id": 412, "champion_name": "Thresh", "champion_key": "Thresh", "spell1_id": 4, "spell2_id": 3, "team_position": ""},
        {"puuid": "p_adc", "champion_id": 222, "champion_name": "Jinx", "champion_key": "Jinx", "spell1_id": 4, "spell2_id": 21, "team_position": ""},
        {"puuid": "p_jg", "champion_id": 59, "champion_name": "Jarvan IV", "champion_key": "JarvanIV", "spell1_id": 4, "spell2_id": 11, "team_position": ""},
        {"puuid": "p_top", "champion_id": 122, "champion_name": "Darius", "champion_key": "Darius", "spell1_id": 4, "spell2_id": 12, "team_position": ""},
        {"puuid": "p_mid", "champion_id": 103, "champion_name": "Ahri", "champion_key": "Ahri", "spell1_id": 4, "spell2_id": 14, "team_position": ""},
    ]
    infer_team_roles(
        team,
        queue_id=420,
        game_mode="CLASSIC",
        champ_role_stats={412: {"UTILITY": 10}, 222: {"BOTTOM": 10}, 122: {"TOP": 10}, 103: {"MIDDLE": 10}},
    )
    by_p = {e["puuid"]: (e["role"], e["role_estimated"]) for e in team}
    assert by_p == {
        "p_top": ("TOP", True),
        "p_jg": ("JUNGLE", True),
        "p_mid": ("MIDDLE", True),
        "p_adc": ("BOTTOM", True),
        "p_sup": ("UTILITY", True),
    }

    aram_team = [dict(e) for e in team]
    infer_team_roles(aram_team, queue_id=450, game_mode="ARAM")
    assert all(e["role"] == "" and e["role_estimated"] is False for e in aram_team)


def test_db_exposes_normalized_roles_and_main_role(tmp_path: Path) -> None:
    db = Database(tmp_path / "roles_db.db")
    try:
        peer = "puuid-role-peer"
        for i, (their_pos, my_pos) in enumerate([("TOP", "MIDDLE"), ("TOP", "MIDDLE"), ("Invalid", "Invalid")]):
            p_other = _make_player(peer, "LanePeer", "NA1", 100, True, champ_id=122, champ_name="Darius")
            p_other["teamPosition"] = their_pos
            m = _make_match(f"NA1_ROLE_{i}", 1_700_000_000_000 + i * 1000, extra_participants=[p_other])
            m["info"]["participants"][0]["teamPosition"] = my_pos
            db.save_match(m, MY_PUUID)

        hist = db.get_player_history_for_puuids([peer], my_puuid=MY_PUUID)[peer]
        assert hist["main_role"] == "TOP"
        assert [x["their_position"] for x in hist["matches"]] == ["", "TOP", "TOP"]
        assert [x["my_position"] for x in hist["matches"]] == ["", "MIDDLE", "MIDDLE"]

        enc = db.get_all_time_encounters(MY_PUUID, min_games=2)["items"][0]
        assert enc["main_role"] == "TOP"

        recent = db.get_recent_matches(MY_PUUID, limit=3)
        assert [r["my_position"] for r in recent] == ["", "MIDDLE", "MIDDLE"]
    finally:
        db.close()


def test_live_api_infers_and_aligns_roles(tmp_path: Path) -> None:
    ddragon = FakeDDragon()
    settings = Settings(
        riot_api_key="RGAPI-test-key",
        riot_game_name="JitanX",
        riot_tag_line="SFO",
        riot_puuid=MY_PUUID,
        riot_platform="na1",
        riot_region="americas",
        db_path=tmp_path / "live_roles.db",
        riot_rate_delay=0.0,
        host="127.0.0.1",
        port=8000,
        auto_backfill_on_startup=False,
        env_path=tmp_path / ".env",
    )
    # Deliberately scrambled order in Spectator-v5 payload
    active_game = {
        "gameId": 888777666,
        "gameQueueConfigId": 420,
        "gameStartTime": 1_700_000_500_000,
        "gameLength": 90,
        "gameMode": "CLASSIC",
        "participants": [
            {"puuid": "b_sup", "riotId": "Sup#NA1", "teamId": 100, "championId": 412, "championName": "Thresh", "spell1Id": 4, "spell2Id": 3, "bot": False},
            {"puuid": "b_adc", "riotId": "Adc#NA1", "teamId": 100, "championId": 222, "championName": "Jinx", "spell1Id": 4, "spell2Id": 21, "bot": False},
            {"puuid": "b_jg", "riotId": "Jgl#NA1", "teamId": 100, "championId": 59, "championName": "JarvanIV", "spell1Id": 4, "spell2Id": 11, "bot": False},
            {"puuid": MY_PUUID, "riotId": "JitanX#SFO", "teamId": 100, "championId": 157, "championName": "Yasuo", "spell1Id": 4, "spell2Id": 14, "bot": False},
            {"puuid": "b_top", "riotId": "Top#NA1", "teamId": 100, "championId": 122, "championName": "Darius", "spell1Id": 4, "spell2Id": 12, "bot": False},
        ],
    }
    app = create_app(
        settings_override=settings,
        riot_override=FakeRiotClient(api_key="RGAPI-test-key", active_game=active_game),
        ddragon_override=ddragon,
        auto_start_sync=False,
    )
    with TestClient(app) as client:
        resp = client.get("/api/live?sync=false")
        assert resp.status_code == 200
        blue = resp.json()["blue_team"]
        assert [p["role"] for p in blue] == ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
        assert all(p["role_estimated"] is True for p in blue)


def test_live_lobby_prioritizes_previous_same_team_players(tmp_path: Path) -> None:
    settings = Settings(
        riot_api_key="RGAPI-test-key",
        riot_game_name="JitanX",
        riot_tag_line="SFO",
        riot_puuid=MY_PUUID,
        riot_platform="na1",
        riot_region="americas",
        db_path=tmp_path / "same_team_prio.db",
        riot_rate_delay=0.0,
        host="127.0.0.1",
        port=8000,
        auto_backfill_on_startup=False,
        env_path=tmp_path / ".env",
    )
    same_team_puuid = "puuid-prev-ally"
    enemy_only_puuid = "puuid-prev-enemy"

    active_game = {
        "gameId": 777666555,
        "gameQueueConfigId": 420,
        "gameStartTime": 1_700_005_000_000,
        "gameLength": 150,
        "gameMode": "CLASSIC",
        "participants": [
            {"puuid": MY_PUUID, "riotId": "JitanX#SFO", "teamId": 200, "championId": 157, "bot": False},
            {"puuid": same_team_puuid, "riotId": "OldAlly#NA1", "teamId": 100, "championId": 59, "bot": False},
            {"puuid": enemy_only_puuid, "riotId": "OldRival#NA1", "teamId": 200, "championId": 103, "bot": False},
        ],
    }

    app = create_app(
        settings_override=settings,
        riot_override=FakeRiotClient(api_key="RGAPI-test-key", active_game=active_game),
        ddragon_override=FakeDDragon(),
        auto_start_sync=False,
    )
    db: Database = app.state.db
    # 1 prior same-team game with OldAlly (even though now on opposite team).
    db.save_match(
        _make_match(
            "NA1_ALLY_1",
            1_700_000_100_000,
            my_team=100,
            my_win=True,
            extra_participants=[_make_player(same_team_puuid, "OldAlly", "NA1", team_id=100, win=True, champ_id=59, champ_name="JarvanIV")],
        ),
        MY_PUUID,
    )
    # 3 prior enemy-only games with OldRival (more total games, but 0 same-team).
    for i in range(3):
        db.save_match(
            _make_match(
                f"NA1_ENEMY_{i}",
                1_700_000_200_000 + i * 1000,
                my_team=100,
                my_win=True,
                extra_participants=[_make_player(enemy_only_puuid, "OldRival", "NA1", team_id=200, win=False, champ_id=103, champ_name="Ahri")],
            ),
            MY_PUUID,
        )

    with TestClient(app) as client:
        resp = client.get("/api/live?sync=false")
        assert resp.status_code == 200
        body = resp.json()
        assert body["my_team_id"] == 200
        assert body["recognized_count"] == 2
        assert body["same_team_recognized_count"] == 1

        all_p = {p["puuid"]: p for p in body["blue_team"] + body["red_team"]}
        assert all_p[MY_PUUID]["is_my_team"] is True
        assert all_p[enemy_only_puuid]["is_my_team"] is True
        assert all_p[enemy_only_puuid]["met_same_team_before"] is False
        assert all_p[same_team_puuid]["is_my_team"] is False
        assert all_p[same_team_puuid]["met_same_team_before"] is True

        rec = body["recognized_players"]
        assert [p["puuid"] for p in rec] == [same_team_puuid, enemy_only_puuid]


def test_lobby_analysis_breadth_first_waves_live_updates_and_dedup(tmp_path: Path) -> None:
    from app.lobby_analysis import LobbyAnalyzer

    ddragon = FakeDDragon()
    db = Database(tmp_path / "bfs_analysis.db")
    try:
        mate_puuid = "puuid-same-team-mate"
        enemy_puuid = "puuid-enemy-stranger"
        sqlite_match_id = "NA1_SQLITE_STORED"
        shared_match_id = "NA1_SHARED_W0"

        def make_full(mid: str, participants: list[dict[str, Any]], creation: int) -> dict[str, Any]:
            return {
                "metadata": {"matchId": mid},
                "info": {
                    "gameCreation": creation,
                    "gameDuration": 1800,
                    "gameEndTimestamp": creation + 1_800_000,
                    "queueId": 420,
                    "gameMode": "CLASSIC",
                    "participants": participants,
                },
            }

        # Pre-store an enriched match in SQLite for MY_PUUID so Stage 2 skips Riot API.
        stored_match = make_full(
            sqlite_match_id,
            [
                _make_rich_participant(MY_PUUID, "JitanX", "SFO", 100, True, champ_id=157, champ_name="Yasuo", pos="MIDDLE", kills=9, deaths=2, assists=7),
                _make_rich_participant("other-1", "Other1", "NA1", 200, False, champ_id=103, champ_name="Ahri", pos="MIDDLE", kills=2, deaths=7, assists=3),
            ],
            1_700_000_900_000,
        )
        db.save_match(stored_match, MY_PUUID)

        id_order: list[str] = []
        fetch_log: list[str] = []
        match_lists = {
            mate_puuid: [shared_match_id, "NA1_MATE_W1", "NA1_MATE_W2"],
            enemy_puuid: [shared_match_id, "NA1_ENEMY_W1", "NA1_ENEMY_W2"],
            MY_PUUID: [sqlite_match_id, "NA1_ME_W1", "NA1_ME_W2"],
        }

        shared_payload = make_full(
            shared_match_id,
            [
                _make_rich_participant(mate_puuid, "AllyMate", "NA1", 100, True, champ_id=59, champ_name="JarvanIV", pos="JUNGLE", kills=7, deaths=2, assists=11),
                _make_rich_participant(enemy_puuid, "EnemyGuy", "NA1", 200, False, champ_id=103, champ_name="Ahri", pos="MIDDLE", kills=3, deaths=6, assists=4),
            ],
            1_700_000_800_000,
        )

        async def run() -> None:
            w1_reached = asyncio.Event()
            allow_w1 = asyncio.Event()

            class BfsRiotClient(FakeRiotClient):
                async def get_match_ids(self, puuid, region, *, start=0, count=100, end_time=None, start_time=None, priority=False):
                    id_order.append(puuid)
                    return list(match_lists[puuid])

                async def get_match(self, match_id: str, region: str, *, priority: bool = False):
                    if match_id.endswith("_W1") and not allow_w1.is_set():
                        w1_reached.set()
                        await allow_w1.wait()
                    fetch_log.append(match_id)
                    if match_id == shared_match_id:
                        await asyncio.sleep(0.02)
                        return shared_payload
                    owner = (
                        mate_puuid if "MATE" in match_id
                        else enemy_puuid if "ENEMY" in match_id
                        else MY_PUUID
                    )
                    return make_full(
                        match_id,
                        [
                            _make_rich_participant(owner, "Owner", "NA1", 100, True, champ_id=157, champ_name="Yasuo", pos="MIDDLE", kills=6, deaths=3, assists=5),
                            _make_rich_participant("opp-x", "Opp", "NA1", 200, False, champ_id=103, champ_name="Ahri", pos="MIDDLE", kills=3, deaths=6, assists=2),
                        ],
                        1_700_000_700_000,
                    )

            analyzer = LobbyAnalyzer(BfsRiotClient(), ddragon, db=db)
            lobby = {
                "game_id": "BFS_GAME_1",
                "queue_label": "Ranked Solo",
                "my_team_id": 100,
                "recognized_count": 1,
                "same_team_recognized_count": 1,
                "blue_team": [
                    {
                        "puuid": MY_PUUID,
                        "riot_id": "JitanX#SFO",
                        "team_id": 100,
                        "is_my_team": True,
                        "champion_id": 157,
                        "champion_name": "Yasuo",
                        "is_me": True,
                        "is_bot": False,
                        "is_recognized": False,
                        "met_same_team_before": False,
                    },
                    {
                        "puuid": mate_puuid,
                        "riot_id": "AllyMate#NA1",
                        "team_id": 100,
                        "is_my_team": True,
                        "champion_id": 59,
                        "champion_name": "Jarvan IV",
                        "is_me": False,
                        "is_bot": False,
                        "is_recognized": True,
                        "met_same_team_before": True,
                        "encounter": {"same_team_count": 2, "encounter_count": 2},
                    },
                ],
                "red_team": [
                    {
                        "puuid": enemy_puuid,
                        "riot_id": "EnemyGuy#NA1",
                        "team_id": 200,
                        "is_my_team": False,
                        "champion_id": 103,
                        "champion_name": "Ahri",
                        "is_me": False,
                        "is_bot": False,
                        "is_recognized": False,
                        "met_same_team_before": False,
                    },
                ],
            }

            started = analyzer.start(lobby, "na1")
            job_id = started["job_id"]
            await asyncio.wait_for(w1_reached.wait(), timeout=3.0)

            mid_job = analyzer.get_job(job_id)
            assert mid_job is not None
            assert mid_job["status"] == "running"
            mid_by_p = {p["puuid"]: p for p in mid_job["players"]}
            for puuid in (mate_puuid, enemy_puuid, MY_PUUID):
                assert mid_by_p[puuid]["status"] == "loading"
                assert mid_by_p[puuid]["games_fetched"] == 1
                assert mid_by_p[puuid]["summary"] is not None
                assert mid_by_p[puuid]["summary"]["valid_games"] == 1

            # Wave 1 shared match must have been fetched only once before Wave 2 starts.
            assert fetch_log == [shared_match_id]

            allow_w1.set()
            for _ in range(60):
                final_job = analyzer.get_job(job_id)
                if final_job and final_job["status"] == "done":
                    break
                await asyncio.sleep(0.02)

            assert final_job is not None and final_job["status"] == "done"
            assert final_job["total_games_fetched"] == 9
            assert id_order[0] == mate_puuid
            assert id_order[-1] == MY_PUUID
            assert sqlite_match_id not in fetch_log
            assert fetch_log.count(shared_match_id) == 1

            # Strict wave ordering: W0 (shared) -> all W1 -> all W2.
            w1_indices = [i for i, mid in enumerate(fetch_log) if mid.endswith("_W1")]
            w2_indices = [i for i, mid in enumerate(fetch_log) if mid.endswith("_W2")]
            assert fetch_log[0] == shared_match_id
            assert max(w1_indices) < min(w2_indices)
            assert fetch_log[1] == "NA1_MATE_W1"
            assert fetch_log[w2_indices[0]] == "NA1_MATE_W2"

        asyncio.run(run())
    finally:
        db.close()


def test_riot_client_rate_limit_wait_sec() -> None:
    import time

    async def run() -> None:
        client = RiotApiClient(api_key="RGAPI-test-wait", rate_delay=0.0, per_two_min_limit=2)
        try:
            assert client.get_rate_limit_wait_sec() == 0

            # Sliding 120s window saturated -> positive wait returned.
            now = time.monotonic()
            client._timestamps.extend([now - 10.0, now - 5.0])
            window_wait = client.get_rate_limit_wait_sec()
            assert 105 <= window_wait <= 112

            # Clear window, set server Retry-After gate in future -> positive wait returned.
            client._timestamps.clear()
            client._retry_after_until = time.monotonic() + 7.5
            retry_wait = client.get_rate_limit_wait_sec()
            assert 7 <= retry_wait <= 9

            # Clear both -> 0.
            client._retry_after_until = 0.0
            assert client.get_rate_limit_wait_sec() == 0
        finally:
            await client.close()

    asyncio.run(run())


def test_index_no_cache_headers_and_asset_version_sync(tmp_path: Path) -> None:
    from app.main import ASSET_VERSION

    settings = Settings(
        riot_api_key="RGAPI-test-key",
        riot_game_name="JitanX",
        riot_tag_line="SFO",
        riot_puuid=MY_PUUID,
        riot_platform="na1",
        riot_region="americas",
        db_path=tmp_path / "cache_headers.db",
        riot_rate_delay=0.0,
        host="127.0.0.1",
        port=8000,
        auto_backfill_on_startup=False,
        env_path=tmp_path / ".env",
    )
    app = create_app(
        settings_override=settings,
        riot_override=FakeRiotClient(api_key="RGAPI-test-key"),
        ddragon_override=FakeDDragon(),
        auto_start_sync=False,
    )
    with TestClient(app) as client:
        index_resp = client.get("/")
        assert index_resp.status_code == 200
        cc = index_resp.headers.get("cache-control", "").lower()
        assert "no-store" in cc
        assert "no-cache" in cc
        assert "cookie" in index_resp.headers.get("vary", "").lower()

        health = client.get("/api/health").json()
        overview = client.get("/api/overview").json()
        assert health["asset_version"] == ASSET_VERSION
        assert overview["asset_version"] == ASSET_VERSION

        html = index_resp.text
        assert f'<meta name="app-asset-version" content="{ASSET_VERSION}" />' in html
        assert f"/static/styles.css?v={ASSET_VERSION}" in html
        assert f"/static/app.js?v={ASSET_VERSION}" in html



