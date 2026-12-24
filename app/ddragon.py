"""Cached Data Dragon champion metadata and portrait URL resolver."""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

FALLBACK_VERSION = "16.24.1"
DDRAGON_VERSIONS_URL = "https://ddragon.leagueoflegends.com/api/versions.json"
DDRAGON_CHAMPION_URL = "https://ddragon.leagueoflegends.com/cdn/{version}/data/en_US/champion.json"
DDRAGON_ICON_URL = "https://ddragon.leagueoflegends.com/cdn/{version}/img/champion/{champ_id}.png"
DDRAGON_LOADING_URL = "https://ddragon.leagueoflegends.com/cdn/img/champion/loading/{champ_id}_0.jpg"

# Riot Match-v5 occasionally uses legacy casing like "FiddleSticks".
KNOWN_ID_FIXES = {
    "fiddlesticks": "Fiddlesticks",
    "wukong": "MonkeyKing",
}


class DDragonCache:
    """In-memory cache mapping championId and championName to display info and icon URLs."""

    def __init__(self) -> None:
        self.version: str = FALLBACK_VERSION
        self._by_key: dict[int, dict[str, Any]] = {}
        self._by_id_lower: dict[str, dict[str, Any]] = {}
        self._loaded: bool = False

    async def load(self) -> None:
        """Fetch latest Data Dragon version and champion dictionary with graceful fallback."""
        headers = {"User-Agent": "lol-history-tracker/1.0"}
        try:
            async with httpx.AsyncClient(timeout=10.0, headers=headers) as client:
                ver_resp = await client.get(DDRAGON_VERSIONS_URL)
                ver_resp.raise_for_status()
                versions = ver_resp.json()
                if isinstance(versions, list) and versions:
                    self.version = str(versions[0])

                champ_resp = await client.get(DDRAGON_CHAMPION_URL.format(version=self.version))
                champ_resp.raise_for_status()
                data = champ_resp.json().get("data", {})

                by_key: dict[int, dict[str, Any]] = {}
                by_id_lower: dict[str, dict[str, Any]] = {}
                for champ_id, info in data.items():
                    numeric_key = int(info["key"])
                    entry = {
                        "id": champ_id,
                        "key": numeric_key,
                        "name": info.get("name", champ_id),
                        "icon_url": DDRAGON_ICON_URL.format(version=self.version, champ_id=champ_id),
                        "loading_url": DDRAGON_LOADING_URL.format(champ_id=champ_id),
                    }
                    by_key[numeric_key] = entry
                    by_id_lower[champ_id.lower()] = entry
                    by_id_lower[entry["name"].lower()] = entry

                self._by_key = by_key
                self._by_id_lower = by_id_lower
                self._loaded = True
                logger.info("Loaded %d champions from Data Dragon %s", len(by_key), self.version)
        except Exception as exc:
            logger.warning("Failed to load Data Dragon metadata (%s); using fallback %s", exc, self.version)

    def by_id(self, champion_id: int | None, fallback_name: str | None = None) -> dict[str, Any]:
        """Resolve a numeric Spectator-v5/Match-v5 championId to {id, name, icon_url}."""
        if champion_id is not None:
            entry = self._by_key.get(int(champion_id))
            if entry:
                return entry
        if fallback_name:
            return self.by_name(fallback_name, champion_id=champion_id)
        return {
            "id": str(champion_id or "Unknown"),
            "key": int(champion_id or 0),
            "name": f"Champion {champion_id}" if champion_id else "Bilinmiyor",
            "icon_url": "",
            "loading_url": "",
        }

    def by_name(self, champion_name: str | None, champion_id: int | None = None) -> dict[str, Any]:
        """Resolve a Match-v5 championName (e.g. 'JarvanIV', 'FiddleSticks') to display info."""
        raw = (champion_name or "").strip()
        if not raw:
            return self.by_id(champion_id)
        lowered = raw.lower()
        canonical = KNOWN_ID_FIXES.get(lowered, raw)
        entry = self._by_id_lower.get(canonical.lower()) or self._by_id_lower.get(lowered)
        if entry:
            return entry
        if champion_id is not None and int(champion_id) in self._by_key:
            return self._by_key[int(champion_id)]
        return {
            "id": canonical,
            "key": int(champion_id or 0),
            "name": canonical,
            "icon_url": DDRAGON_ICON_URL.format(version=self.version, champ_id=canonical),
            "loading_url": DDRAGON_LOADING_URL.format(champ_id=canonical),
        }

    def icon_url(self, champion_id: int | None = None, champion_name: str | None = None) -> str:
        if champion_id is not None and int(champion_id) in self._by_key:
            return self._by_key[int(champion_id)]["icon_url"]
        if champion_name:
            return self.by_name(champion_name, champion_id=champion_id)["icon_url"]
        return ""

    def item_icon_url(self, item_id: int | None) -> str:
        """Return Data Dragon item icon URL for a non-zero item ID."""
        if not item_id or int(item_id) <= 0:
            return ""
        return f"https://ddragon.leagueoflegends.com/cdn/{self.version}/img/item/{int(item_id)}.png"
