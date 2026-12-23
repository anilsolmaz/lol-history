"""Constants for Riot Games platform routing and queue definitions."""

PLATFORM_TO_REGION: dict[str, str] = {
    "na1": "americas",
    "br1": "americas",
    "la1": "americas",
    "la2": "americas",
    "euw1": "europe",
    "eun1": "europe",
    "tr1": "europe",
    "ru": "europe",
    "me1": "europe",
    "kr": "asia",
    "jp1": "asia",
    "oc1": "sea",
    "ph2": "sea",
    "sg2": "sea",
    "th2": "sea",
    "tw2": "sea",
    "vn2": "sea",
}

QUEUE_NAMES: dict[int, str] = {
    0: "Özel Oyun",
    400: "Normal Draft",
    420: "Ranked Solo/Duo",
    430: "Normal Blind",
    440: "Ranked Flex",
    450: "ARAM",
    480: "Swiftplay",
    490: "Quickplay",
    700: "Clash",
    720: "ARAM Clash",
    830: "Co-op vs AI (Intro)",
    840: "Co-op vs AI (Beginner)",
    850: "Co-op vs AI (Intermediate)",
    870: "Co-op vs AI (Intro)",
    880: "Co-op vs AI (Beginner)",
    890: "Co-op vs AI (Intermediate)",
    900: "ARURF",
    1020: "One for All",
    1300: "Nexus Blitz",
    1400: "Ultimate Spellbook",
    1700: "Arena",
    1710: "Arena",
    1900: "URF",
    2000: "Tutorial 1",
    2010: "Tutorial 2",
    2020: "Tutorial 3",
    2400: "ARAM: Mayhem",
}

QUEUE_GROUPS: dict[str, set[int]] = {
    "ranked": {420, 440},
    "ranked_solo": {420},
    "ranked_flex": {440},
    "normal": {400, 430, 480, 490},
    "aram": {450, 720, 2400},
}


def get_region_for_platform(platform: str) -> str:
    """Return the regional routing host for a platform code."""
    return PLATFORM_TO_REGION.get(platform.lower(), "americas")


def get_queue_label(queue_id: int | None) -> str:
    """Return a clean human-readable label for a Riot queueId."""
    if queue_id is None:
        return "Bilinmeyen Mod"
    return QUEUE_NAMES.get(int(queue_id), f"Queue {queue_id}")


def get_queue_ids_for_group(group: str) -> set[int] | None:
    """Return the set of queue IDs matching a logical filter group, or None for all."""
    g = (group or "all").strip().lower()
    if g == "all":
        return None
    if g in QUEUE_GROUPS:
        return QUEUE_GROUPS[g]
    if g == "other":
        known = set().union(*QUEUE_GROUPS.values())
        return known  # Caller treats "other" specially as NOT IN known
    return None
