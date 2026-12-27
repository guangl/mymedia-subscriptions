"""Find film and TV entities and fetch titles, dates and identifiers in a batch."""

import re
from functools import lru_cache
from time import monotonic

from .request import get

__all__ = [
    "FILM_FILTER",
    "LANGUAGES",
    "claim_values",
    "claims",
    "entities",
    "english_film_title",
    "film_metadata",
    "first_year",
    "movies",
]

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


def claim_values(item: dict, prop: str):
    for claim in item["claims"].get(prop, []):
        if claim.get("rank") != "deprecated":
            yield claim["mainsnak"].get("datavalue", {}).get("value")


def claims(item: dict, prop: str):
    return (v for v in claim_values(item, prop) if isinstance(v, dict))


def first_year(item: dict, prop: str) -> int:
    # Ignore imprecise decades and later home-video releases.
    return min(
        (
            int(match[1])
            for v in claims(item, prop)
            if v.get("precision", 0) >= 9
            and (match := re.match(r"\+([0-9]{4})-", v.get("time", "")))
            and 1870 <= int(match[1]) <= 2199
        ),
        default=0,
    )


def film_metadata(item: dict) -> dict | None:
    if not any(kind.get("id") in _FILMS for kind in claims(item, "P31")):
        return None
    labels = item.get("labels", {})
    names = (labels.get(lang, {}).get("value") for lang in LANGUAGES)
    original = next(
        (v["text"] for v in claims(item, "P1476") if v.get("text")),
        None,
    )
    title = next((name for name in names if name), original)
    # The subscription stores two titles. Preserve a distinct original
    # title, but use the English label when both slots would be identical.
    english = labels.get("en", {}).get("value")
    if (
        (not original or original == title)
        and isinstance(english, str)
        and "\x00" not in english
        and 0 < len(english.strip()) <= 300
        and english.strip() != title
    ):
        original = english.strip()
    return dict(
        title=title, originalTitle=original or title, year=first_year(item, "P577")
    )


@lru_cache(maxsize=128)
def _film_labels(qid, window):
    item = get(
        "wikidata",
        "/w/api.php",
        format="json",
        operation=dict(op="wiki_entities", ids=[qid], aliases=False),
        action="wbgetentities",
        ids=qid,
        props="labels|claims",
        languages="|".join(LANGUAGES),
    )["entities"][qid]
    if item.get("id") != qid:
        return None, ""
    return film_metadata(item), item["labels"]["en"]["value"]


def english_film_title(show):
    """An extra lookup must never turn a namesake into a trusted alias."""
    if show.kind != "movie" or not show.year or not show.ref.startswith("wikidata:Q"):
        return ""
    try:
        info, label = _film_labels(show.ref.split(":")[1], int(monotonic() // 3600))
        if (
            info
            and show.year == info["year"]
            and (
                show.title == info["title"]
                or show.originalTitle == info["originalTitle"]
            )
            and isinstance(label, str)
            and label.isprintable()
            and 0 < len(label.strip()) <= 300
        ):
            return label.strip()
    except (AttributeError, KeyError, TypeError, ValueError, OSError):
        pass
    return ""


def entities(query: str, classes: str, *, aliases=False):
    text = query.replace('"', " ").replace("\\", " ").strip()
    if not text:
        return
    hits = get(
        "wikidata",
        "/w/api.php",
        format="json",
        operation=dict(op="wiki_series", query=text),
        action="query",
        list="search",
        srsearch=f'"{text}" haswbstatement:{classes}',
        srnamespace=0,
        srprop="",
        srlimit=8,
    )["query"]["search"]
    ids = dict.fromkeys(
        h["title"] for h in hits[:8] if re.fullmatch(r"Q[1-9][0-9]{0,11}", h["title"])
    )
    if not ids:
        return
    languages = LANGUAGES + ("zh-hant", "zh-tw", "zh-hk") if aliases else LANGUAGES
    entries = get(
        "wikidata",
        "/w/api.php",
        format="json",
        operation=dict(op="wiki_entities", ids=list(ids), aliases=aliases),
        action="wbgetentities",
        ids="|".join(ids),
        props="labels|claims|aliases" if aliases else "labels|claims",
        languages="|".join(languages),
    )["entities"]
    for qid in ids:
        item = entries.get(qid, {})
        if item.get("id") == qid and isinstance(item.get("claims"), dict):
            yield item


@lru_cache(maxsize=64)
def _search(query: str, window: int):
    # The window bounds freshness while keeping repeat lookups within API limits.
    return [
        dict(ref=f"wikidata:{item['id']}", **row)
        for item in entities(query, FILM_FILTER)
        if (row := film_metadata(item))
    ]


def movies(query: str) -> list[dict]:
    return _search(query, int(monotonic() // 300))
