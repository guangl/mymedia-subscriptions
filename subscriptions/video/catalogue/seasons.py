"""Episode availability is distinct from a confirmed final episode count."""

import re
from datetime import UTC, date, datetime, timedelta, timezone

from .request import get

_CHINA = timezone(timedelta(hours=8))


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


def _episodes(rows, season, closed, expected, now, series_id=None):
    numbers, aired, finales = set(), set(), set()
    for row in rows:
        if series_id is not None:
            if (
                row.get("show_id", series_id) != series_id
                or row.get("season_number") != season
                or row.get("episode_type") == "special"
            ):
                continue
            n = row.get("episode_number")
        else:
            if row.get("season") != season or row.get("type") != "regular":
                continue
            n = row.get("number")
        if type(n) is not int or not 1 <= n <= 5000:
            continue
        numbers.add(n)
        if _aired(row, now):
            aired.add(n)
        if row.get("episode_type") == "finale":
            finales.add(n)
    last = max(numbers, default=0)
    # Today's last listed episode is not evidence that the season has ended.
    complete = (
        (closed or last in finales)
        and last == len(numbers)
        and (not expected or expected == last)
    )
    return (last if complete else 0, sorted(aired))


def _tmdb(series_id, season, now):
    path = f"season/{season}"
    show = get("tmdb", f"/tv/{series_id}", append_to_response=path)
    if show["id"] != series_id:
        raise ValueError("TMDB 剧集编号不匹配")
    seasons = {s["season_number"]: s for s in show["seasons"]}
    if season not in seasons:
        return 0, []
    # Some responses omit the appended object, request just that season then.
    detail = show.get(path) or get("tmdb", f"/tv/{series_id}/{path}")
    if detail["season_number"] != season:
        raise ValueError("TMDB 季号不匹配")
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
    )


def _tvmaze(series_id, season, now):
    show = get("tvmaze", f"/shows/{series_id}", embed="seasons")
    if show["id"] != series_id:
        raise ValueError("TVmaze 剧集编号不匹配")
    seasons = {s["number"]: s for s in show["_embedded"]["seasons"]}
    if season not in seasons:
        return 0, []
    item = seasons[season]
    season_id = item["id"]
    if type(season_id) is not int or season_id <= 0:
        raise ValueError("TVmaze 季编号无效")
    episodes = get("tvmaze", f"/seasons/{season_id}/episodes")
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
    return _episodes(episodes, season, closed, ordered, now)


def season_info(ref: str, season: int) -> tuple[int, list[int]]:
    check_season(season)
    match = isinstance(ref, str) and re.fullmatch(
        "(tmdb|tvmaze):([1-9][0-9]{0,11})", ref
    )
    if not match:
        raise ValueError("无效的剧集编号")
    provider = _tmdb if match[1] == "tmdb" else _tvmaze
    try:
        return provider(int(match[2]), season, datetime.now(UTC))
    except (AttributeError, KeyError, IndexError, TypeError):
        raise ValueError("剧集播出资料格式无效，请稍后再试") from None
