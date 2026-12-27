"""Resolve Chinese series titles to stable TVmaze identities, not episode IDs."""

import re
from datetime import date
from functools import lru_cache
from time import monotonic
from unicodedata import normalize

from ...localization import chinese, converter
from .request import get
from .wikidata import claim_values, claims, entities, first_year

# Same series classes as the server's metadata collector. Films, individual
# seasons and episodes can have the exact same label as the parent show.
_SERIES = ("Q5398426", "Q1259759", "Q581714", "Q526877", "Q63952888")
_FILTER = "|".join(f"P31={qid}" for qid in _SERIES)
_CHINESE = ("zh-cn", "zh-hans", "zh", "zh-hant", "zh-tw", "zh-hk")


def _text(value):
    if not isinstance(value, str) or "\x00" in value or len(value) > 300:
        return ""
    return " ".join(normalize("NFKC", value).split())


def _local_title(item, query):
    names = [_text(item.get("labels", {}).get(k, {}).get("value")) for k in _CHINESE]
    names.extend(
        _text(alias.get("value"))
        for k in _CHINESE
        for alias in item.get("aliases", {}).get(k, [])
    )
    return next(
        (name for name in names if converter.convert(name).casefold() == query), ""
    )


def _identifier(item, prop, pattern):
    values = [v for v in claim_values(item, prop) if v is not None]
    if not values:
        return ""
    if any(not isinstance(v, str) or not re.fullmatch(pattern, v) for v in values):
        return None
    return values[0] if len(set(values)) == 1 else None


def _by_name(query):
    return [
        hit["show"]
        for hit in get(
            "tvmaze",
            "/search/shows",
            operation=dict(op="maze_shows", query=query),
            q=query,
        )[:20]
    ]


def _lookup(method, value):
    if method == "name":
        return _by_name(value)
    if method == "imdb":
        resolved = get(
            "tvmaze",
            "/lookup/shows",
            optional=True,
            operation=dict(op="maze_lookup", imdb=value),
            imdb=value,
        )
        if not resolved:
            return []
        value = resolved.get("id")
        if type(value) is not int or not 1 <= value < 10**12:
            return []
    show = get(
        "tvmaze",
        f"/shows/{value}",
        optional=True,
        operation=dict(op="maze_show", id=int(value), seasons=False),
    )
    return [show] if show and show.get("id") == int(value) else []


def _matches(show, maze, imdb, english, year):
    if type(show.get("id")) is not int or not (name := _text(show.get("name"))):
        return False
    actual = (show.get("externals") or {}).get("imdb")
    if imdb and actual != imdb and (actual is not None or not maze):
        return False
    premiered = show.get("premiered")
    if year and premiered:
        try:
            if date.fromisoformat(premiered).year != year:
                return False
        except (TypeError, ValueError):
            return False
    if maze or imdb:
        return True
    # With no external identifier, a fuzzy title or missing year is unsafe.
    return bool(premiered) and name.casefold() == english.casefold()


def localized(query):
    text = converter.convert(_text(query))
    looked_up = {}
    for item in entities(text, _FILTER, aliases=True):
        if not any(v.get("id") in _SERIES for v in claims(item, "P31")):
            continue
        if not (title := _local_title(item, text.casefold())):
            continue
        maze = _identifier(item, "P8600", r"[1-9][0-9]{0,11}")
        imdb = _identifier(item, "P345", r"tt[0-9]{7,12}")
        if maze is None or imdb is None:
            continue
        english = _text(item.get("labels", {}).get("en", {}).get("value"))
        year = first_year(item, "P580") or first_year(item, "P577")
        if maze:
            key = "id", maze
        elif imdb:
            key = "imdb", imdb
        elif english and year:
            key = "name", english
        else:
            continue
        # Bound fan-out even for common titles. Reuse the same English result
        # set across remakes; never select the first fuzzy match.
        if key not in looked_up:
            if len(looked_up) >= 2:
                continue
            looked_up[key] = _lookup(*key)
        matches = [
            show for show in looked_up[key] if _matches(show, maze, imdb, english, year)
        ]
        if len(matches) == 1:
            yield matches[0], title, year


@lru_cache(maxsize=64)
def _chinese(query, window):
    direct = _by_name(query)
    if direct:
        return [(show, "", 0) for show in direct]
    matches = list(localized(query))
    if not matches:
        # Some catalogues keep only the decimal part of a bilingual title.
        # Offer exact numeric titles for review, never a fuzzy numeric match.
        prefix = re.match(r"^([0-9]{1,4}[.][0-9]{1,3})(?![0-9.])", _text(query))
        if prefix:
            matches = [
                (show, "", 0)
                for show in _by_name(prefix[1])
                if _text(show.get("name")) == prefix[1]
            ]
    return matches


def shows(query):
    if chinese(query):
        return _chinese(query, int(monotonic() // 300))
    return [(show, "", 0) for show in _by_name(query)]
