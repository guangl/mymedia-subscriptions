"""Episode availability is distinct from a confirmed final episode count."""

import re
from collections import Counter
from datetime import UTC, date, datetime, timedelta, timezone
from threading import Lock
from time import monotonic
from unicodedata import normalize

from ...localization import converter
from .request import get

_CHINA = timezone(timedelta(hours=8))
_recent: dict[tuple[str, int], tuple[float, dict[int, str]]] = {}
_lock = Lock()


def check_season(season: int):
    if type(season) is not int or not 1 <= season <= 999:
        raise ValueError("请输入 1 至 999 的季号")


def _aired(row: dict, now: datetime) -> bool:
    try:
        # Prefer the time-zone-aware instant when supplied by TVmaze.
        if stamp := row.get("airstamp"):
            at = datetime.fromisoformat(stamp)
            return at.tzinfo is not None and at <= now
        day = row.get("air_date") or row.get("airdate")
        return bool(day) and date.fromisoformat(day) <= now.astimezone(_CHINA).date()
    except (TypeError, ValueError):
        return False


def _seasons(items, field):
    seasons = {}
    identifiers = set()
    for item in items:
        n, uid = item[field], item.get("id")
        if type(n) is not int or n in seasons:
            raise ValueError("季号无效或重复")
        if uid is not None:
            if type(uid) is not int or uid <= 0 or uid in identifiers:
                raise ValueError("季编号无效或重复")
            identifiers.add(uid)
        seasons[n] = item
    return seasons


def _episode_number(row, season, series_id, tmdb):
    if tmdb:
        if row.get("episode_type") not in (
            None,
            "standard",
            "finale",
            "mid_season",
            "premiere",
            "regular",
        ):
            return None
        part, n = row.get("season_number"), row.get("episode_number")
    else:
        if row.get("type") != "regular":
            return None
        href = row.get("_links", {}).get("show", {}).get("href")
        if href is not None and href != f"https://api.tvmaze.com/shows/{series_id}":
            return None
        part, n = row.get("season"), row.get("number")
    owner = row.get("show_id", series_id)
    if (
        type(owner) is not int
        or owner != series_id
        or type(part) is not int
        or part != season
    ):
        return None
    return n if type(n) is int and 1 <= n <= 5000 else None


def _title_key(name):
    if not isinstance(name, str) or len(name) > 300 or not name.isprintable():
        return ""
    text = converter.convert(normalize("NFKC", name)).casefold()
    key = "".join(c for c in text if c.isalnum())
    if re.fullmatch(
        r"(?:(?:episode|ep|e)?\d+|第?[零一二三四五六七八九十百千\d]+[集话]|tba|tbd)",
        key,
    ):
        return ""
    return key


def _episode_id(row, series_id, tmdb):
    uid = row.get("id")
    if type(uid) is not int or uid <= 0:
        return None
    if tmdb:
        return uid if row.get("show_id") == series_id else None
    links = row.get("_links", {})
    if links.get("show", {}).get("href") != f"https://api.tvmaze.com/shows/{series_id}":
        return None
    own_url = links.get("self", {}).get("href")
    if own_url and own_url != f"https://api.tvmaze.com/episodes/{uid}":
        return None
    return uid


def _episodes(rows, season, closed, expected, now, series_id, *, tmdb=False):
    numbers, ids, keys = Counter(), Counter(), Counter()
    aired, finales, titles = set(), set(), {}
    for row in rows:
        n = _episode_number(row, season, series_id, tmdb)
        if n is None:
            continue
        numbers[n] += 1
        if _aired(row, now):
            aired.add(n)
        if row.get("episode_type") == "finale":
            finales.add(n)
        # Disc titles must identify just one episode, even before filtering out
        # unaired rows. Do not let a duplicate overwrite an earlier identity.
        uid = _episode_id(row, series_id, tmdb)
        if uid:
            ids[uid] += 1
        if key := _title_key(row.get("name")):
            keys[key] += 1
            if uid:
                titles[n] = uid, key, row["name"].strip()
    last = max(numbers, default=0)
    # Today's last listed episode is not evidence that the season has ended.
    complete = (
        (closed or last in finales)
        and last == len(numbers)
        and (not expected or expected == last)
    )
    names = {
        n: name
        for n, (uid, key, name) in sorted(titles.items())
        if n in aired and numbers[n] == ids[uid] == keys[key] == 1
    }
    return (last if complete else 0, sorted(aired), names)


def _tmdb_series(series_id, season):
    path = f"season/{season}"
    show = get(
        "tmdb",
        f"/tv/{series_id}",
        operation=dict(op="tmdb_season", id=series_id, season=season, detail=False),
        append_to_response=path,
    )
    if type(show["id"]) is not int or show["id"] != series_id:
        raise ValueError("TMDB 剧集编号不匹配")
    seasons = _seasons(show["seasons"], "season_number")
    return show, seasons


def _tmdb(series_id, season, now):
    show, seasons = _tmdb_series(series_id, season)
    path = f"season/{season}"
    if season not in seasons:
        return 0, [], {}
    # Some responses omit the appended object, request just that season then.
    detail = show.get(path) or get(
        "tmdb",
        f"/tv/{series_id}/{path}",
        operation=dict(op="tmdb_season", id=series_id, season=season, detail=True),
    )
    if type(detail["season_number"]) is not int or detail["season_number"] != season:
        raise ValueError("TMDB 季号不匹配")
    if "id" in seasons[season] and (
        type(detail.get("id")) is not int or detail["id"] != seasons[season]["id"]
    ):
        raise ValueError("TMDB 季编号不匹配")
    closed = show.get("status") in {"Ended", "Canceled"} or any(
        n > season and _aired(item, now) for n, item in seasons.items()
    )
    return _episodes(
        detail["episodes"],
        season,
        closed,
        seasons[season].get("episode_count"),
        now,
        series_id,
        tmdb=True,
    )


def _maze_series(series_id):
    show = get(
        "tvmaze",
        f"/shows/{series_id}",
        operation=dict(op="maze_show", id=series_id, seasons=True),
        embed="seasons",
    )
    if type(show["id"]) is not int or show["id"] != series_id:
        raise ValueError("TVmaze 剧集编号不匹配")
    return show, _seasons(show["_embedded"]["seasons"], "number")


def season_numbers(ref):
    match = isinstance(ref, str) and re.fullmatch(
        "(tmdb|tvmaze):([1-9][0-9]{0,11})", ref
    )
    if not match:
        raise ValueError("无效的剧集编号")
    uid = int(match[2])
    try:
        _, seasons = _tmdb_series(uid, 1) if match[1] == "tmdb" else _maze_series(uid)
    except (AttributeError, KeyError, IndexError, TypeError):
        raise ValueError("剧集资料格式无效，请稍后重试") from None
    numbers = sorted(n for n in seasons if n != 0)
    for number in numbers:
        check_season(number)
    return numbers


def _tvmaze(series_id, season, now):
    show, seasons = _maze_series(series_id)
    if season not in seasons:
        return 0, [], {}
    item = seasons[season]
    season_id = item["id"]
    if type(season_id) is not int or season_id <= 0:
        raise ValueError("TVmaze 季编号无效")
    episodes = get(
        "tvmaze",
        f"/seasons/{season_id}/episodes",
        operation=dict(op="maze_episodes", id=season_id),
    )
    # A renewed show can have a completed season long before its successor airs.
    # TVmaze's endDate alone can be just the latest episode currently listed.
    ordered = item.get("episodeOrder")
    closed = (
        show.get("status") == "Ended"
        or (ordered and _aired({"airdate": item.get("endDate")}, now))
        or any(
            n > season and _aired({"airdate": s.get("premiereDate")}, now)
            for n, s in seasons.items()
        )
    )
    return _episodes(episodes, season, closed, ordered, now, series_id)


def _load(ref, season):
    check_season(season)
    match = isinstance(ref, str) and re.fullmatch(
        "(tmdb|tvmaze):([1-9][0-9]{0,11})", ref
    )
    if not match:
        raise ValueError("无效的剧集编号")
    provider = _tmdb if match[1] == "tmdb" else _tvmaze
    key = ref, season
    with _lock:
        _recent.pop(key, None)
    try:
        total, aired, names = provider(int(match[2]), season, datetime.now(UTC))
    except (AttributeError, KeyError, IndexError, TypeError):
        raise ValueError("剧集播出资料格式无效，请稍后再试") from None
    with _lock:
        _recent[key] = monotonic() + 300, names
        if len(_recent) > 32:
            del _recent[next(iter(_recent))]
    return total, aired, names


def season_info(ref: str, season: int) -> tuple[int, list[int]]:
    total, aired, _ = _load(ref, season)
    return total, aired


def episode_names(ref: str, season: int) -> dict[int, str]:
    """Reuse a recent season check. Always return a private copy of the map."""
    check_season(season)
    if isinstance(ref, str):
        with _lock:
            row = _recent.get((ref, season))
        if row and row[0] > monotonic():
            return row[1].copy()
    return _load(ref, season)[2].copy()
