"""Find film items and fetch the original title and dates in one batch."""

import re
from functools import lru_cache
from time import monotonic

from .request import get

__all__ = ["FILM_FILTER", "LANGUAGES", "claims", "film_metadata", "movies"]

# Keep the film classes in sync with MyMedia's metadata collector.
_FILMS = (
    "Q11424",
    "Q20650540",
    "Q202866",
    "Q93204",
    "Q506240",
    "Q24862",
    "Q24869",
    "Q17517379",  # Animated short film
    "Q917641",  # Open-source film
)
FILM_FILTER = "|".join(f"P31={value}" for value in _FILMS)
LANGUAGES = ("zh-cn", "zh-hans", "zh", "en", "ja")


def claims(item: dict, prop: str):
    for claim in item["claims"].get(prop, []):
        if claim.get("rank") != "deprecated":
            value = claim["mainsnak"].get("datavalue", {}).get("value")
            if isinstance(value, dict):
                yield value


def film_metadata(item: dict) -> dict | None:
    if not any(kind.get("id") in _FILMS for kind in claims(item, "P31")):
        return None
    labels = item.get("labels", {})
    names = (labels.get(lang, {}).get("value") for lang in LANGUAGES)
    original = next(
        (v["text"] for v in claims(item, "P1476") if v.get("text")),
        labels.get("en", {}).get("value"),
    )
    title = next((name for name in names if name), original)
    # Ignore imprecise decades and later home-video releases.
    years = (
        int(match[1])
        for v in claims(item, "P577")
        if v.get("precision", 0) >= 9
        and (match := re.match(r"\+([0-9]{4})-", v.get("time", "")))
        and 1870 <= int(match[1]) <= 2199
    )
    return dict(
        title=title, originalTitle=original or title, year=min(years, default=0)
    )


@lru_cache(maxsize=64)
def _search(query: str, window: int):
    # The window bounds freshness while keeping repeat lookups within API limits.
    hits = get(
        "wikidata",
        "/w/api.php",
        format="json",
        action="query",
        list="search",
        srsearch=f'"{query}" haswbstatement:{FILM_FILTER}',
        srnamespace=0,
        srprop="",
        srlimit=8,
    )["query"]["search"]
    ids = [
        h["title"] for h in hits[:8] if re.fullmatch(r"Q[1-9][0-9]{0,11}", h["title"])
    ]
    if not ids:
        return []
    entries = get(
        "wikidata",
        "/w/api.php",
        format="json",
        action="wbgetentities",
        ids="|".join(ids),
        props="labels|claims",
        languages="|".join(LANGUAGES),
    )["entities"]
    rows = []
    for qid in ids:
        item = entries.get(qid, {})
        if item.get("id") == qid and "claims" in item and (row := film_metadata(item)):
            rows.append(dict(ref=f"wikidata:{qid}", **row))
    return rows


def movies(query: str) -> list[dict]:
    text = query.replace('"', " ").replace("\\", " ").strip()
    return _search(text, int(monotonic() // 300)) if text else []
