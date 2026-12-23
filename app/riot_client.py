"""Async Riot Games API client with sliding-window rate limiting and priority lane."""

from __future__ import annotations

import asyncio
import collections
import logging
import time
import urllib.parse
from typing import Any, Callable

import httpx

logger = logging.getLogger(__name__)


class RiotApiError(Exception):
    """Generic Riot API error."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class RiotApiKeyExpiredError(RiotApiError):
    """Raised on HTTP 401/403 (invalid or expired API key)."""


class RiotNotFoundError(RiotApiError):
    """Raised on HTTP 404."""


class RiotApiClient:
    """Rate-limit-safe async client for Riot Account-v1, Match-v5, and Spectator-v5."""

    def __init__(
        self,
        api_key: str,
        rate_delay: float = 1.25,
        per_second_limit: int = 18,
        per_two_min_limit: int = 94,
        on_rate_limit: Callable[[int], None] | None = None,
    ) -> None:
        self._api_key = (api_key or "").strip()
        self.rate_delay = max(0.0, float(rate_delay))
        self.per_second_limit = per_second_limit
        self.per_two_min_limit = per_two_min_limit
        self._on_rate_limit = on_rate_limit

        self._lock = asyncio.Lock()
        self._timestamps: collections.deque[float] = collections.deque()
        self._last_bulk_ts: float = 0.0
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(20.0, connect=10.0),
            headers={"User-Agent": "lol-history-tracker/1.0"},
        )

    @property
    def api_key(self) -> str:
        return self._api_key

    def set_api_key(self, new_key: str) -> None:
        self._api_key = (new_key or "").strip()

    async def close(self) -> None:
        await self._client.aclose()

    async def _acquire_slot(self, priority: bool = False) -> None:
        while True:
            wait_for = 0.0
            async with self._lock:
                now = time.monotonic()
                while self._timestamps and now - self._timestamps[0] >= 120.0:
                    self._timestamps.popleft()

                # Hard 2-minute window safety cap (dev key limit is 100 / 120s).
                if len(self._timestamps) >= self.per_two_min_limit:
                    wait_for = max(wait_for, 120.0 - (now - self._timestamps[0]) + 0.15)

                # Hard 1-second window safety cap (dev key limit is 20 / 1s).
                recent_1s = sum(1 for ts in self._timestamps if now - ts < 1.0)
                if recent_1s >= self.per_second_limit:
                    oldest_in_1s = next(ts for ts in self._timestamps if now - ts < 1.0)
                    wait_for = max(wait_for, 1.0 - (now - oldest_in_1s) + 0.05)

                # Gentle pacing delay only for bulk background requests.
                if not priority and self.rate_delay > 0 and self._last_bulk_ts > 0:
                    elapsed_bulk = now - self._last_bulk_ts
                    if elapsed_bulk < self.rate_delay:
                        wait_for = max(wait_for, self.rate_delay - elapsed_bulk)

                if wait_for <= 0:
                    self._timestamps.append(now)
                    if not priority:
                        self._last_bulk_ts = now
                    return

            await asyncio.sleep(min(wait_for, 30.0))

    async def _request_json(
        self,
        url: str,
        *,
        priority: bool = False,
        allow_404: bool = False,
        api_key_override: str | None = None,
        max_attempts: int = 5,
    ) -> Any:
        token = (api_key_override if api_key_override is not None else self._api_key).strip()
        if not token:
            raise RiotApiKeyExpiredError("Riot API key tanımlı değil.", status_code=401)

        headers = {
            "X-Riot-Token": token,
            "User-Agent": "lol-history-tracker/1.0",
        }

        for attempt in range(1, max_attempts + 1):
            await self._acquire_slot(priority=priority)
            try:
                resp = await self._client.get(url, headers=headers)
            except httpx.RequestError as exc:
                if attempt == max_attempts:
                    raise RiotApiError(f"Riot API bağlantı hatası: {exc}") from exc
                await asyncio.sleep(min(2.0 * attempt, 8.0))
                continue

            if resp.status_code == 200:
                return resp.json()

            if resp.status_code == 404:
                if allow_404:
                    return None
                raise RiotNotFoundError(f"Kayıt bulunamadı (404): {url}", status_code=404)

            if resp.status_code in (401, 403):
                detail = resp.text[:240]
                raise RiotApiKeyExpiredError(
                    f"Riot API anahtarı geçersiz veya süresi dolmuş ({resp.status_code}). {detail}",
                    status_code=resp.status_code,
                )

            if resp.status_code == 429:
                retry_raw = resp.headers.get("Retry-After", "10")
                try:
                    wait_sec = max(1, int(retry_raw))
                except ValueError:
                    wait_sec = 10
                logger.warning("Riot API 429 rate limit hit. Waiting %ss (attempt %d/%d)", wait_sec + 1, attempt, max_attempts)
                if self._on_rate_limit:
                    self._on_rate_limit(wait_sec + 1)
                if attempt == max_attempts:
                    raise RiotApiError(f"Riot API rate limit aşıldı (429).", status_code=429)
                await asyncio.sleep(wait_sec + 1)
                continue

            if 500 <= resp.status_code < 600 and attempt < max_attempts:
                await asyncio.sleep(min(2.0 * attempt, 10.0))
                continue

            raise RiotApiError(
                f"Riot API hatası ({resp.status_code}): {resp.text[:240]}",
                status_code=resp.status_code,
            )

        raise RiotApiError("Riot API isteği başarısız oldu.")

    async def get_account_by_riot_id(
        self,
        game_name: str,
        tag_line: str,
        region: str,
        *,
        priority: bool = True,
        api_key_override: str | None = None,
    ) -> dict[str, Any]:
        gn = urllib.parse.quote(game_name.strip(), safe="")
        tl = urllib.parse.quote(tag_line.strip(), safe="")
        url = f"https://{region}.api.riotgames.com/riot/account/v1/accounts/by-riot-id/{gn}/{tl}"
        return await self._request_json(url, priority=priority, api_key_override=api_key_override)

    async def get_account_by_puuid(
        self,
        puuid: str,
        region: str,
        *,
        priority: bool = True,
        api_key_override: str | None = None,
    ) -> dict[str, Any]:
        enc = urllib.parse.quote(puuid.strip(), safe="")
        url = f"https://{region}.api.riotgames.com/riot/account/v1/accounts/by-puuid/{enc}"
        return await self._request_json(url, priority=priority, api_key_override=api_key_override)

    async def get_match_ids(
        self,
        puuid: str,
        region: str,
        *,
        start: int = 0,
        count: int = 100,
        end_time: int | None = None,
        start_time: int | None = None,
        priority: bool = False,
    ) -> list[str]:
        enc = urllib.parse.quote(puuid.strip(), safe="")
        params: dict[str, Any] = {"start": start, "count": min(100, max(1, count))}
        if end_time is not None:
            params["endTime"] = int(end_time)
        if start_time is not None:
            params["startTime"] = int(start_time)
        qs = urllib.parse.urlencode(params)
        url = f"https://{region}.api.riotgames.com/lol/match/v5/matches/by-puuid/{enc}/ids?{qs}"
        data = await self._request_json(url, priority=priority)
        return list(data) if isinstance(data, list) else []

    async def get_match(self, match_id: str, region: str, *, priority: bool = False) -> dict[str, Any]:
        enc = urllib.parse.quote(match_id.strip(), safe="")
        url = f"https://{region}.api.riotgames.com/lol/match/v5/matches/{enc}"
        return await self._request_json(url, priority=priority)

    async def get_active_game(
        self,
        puuid: str,
        platform: str,
        *,
        priority: bool = True,
    ) -> dict[str, Any] | None:
        # Riot Spectator-v5 accepts encrypted PUUID via the /by-summoner/{puuid} path.
        enc = urllib.parse.quote(puuid.strip(), safe="")
        url = f"https://{platform}.api.riotgames.com/lol/spectator/v5/active-games/by-summoner/{enc}"
        return await self._request_json(url, priority=priority, allow_404=True)
