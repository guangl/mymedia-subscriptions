"""Search only a selected public video catalogue. Fetch episodes after selection."""

import re

from ...localization import chinese
from ..model import IMAGE, SOURCES
from .request import get, metadata_url, remote, use_tmdb
from .seasons import check_season, episode_names, season_info
from .series import localized, shows
from .wikidata import movies

__all__ = [
    "clean_text",
    "episode_names",
    "label",
    "release_year",
    "search",
    "season_info",
]


def _source(kind: str) -> str:
    if kind not in ("movie", "series"):
        raise ValueError("仅支持电影和电视剧检索")
    if use_tmdb():
        return "tmdb"
    return "wikidata" if kind == "movie" else "tvmaze"


def label(kind: str) -> str:
    return SOURCES[_source(kind)]


def release_year(value) -> int:
    match = isinstance(value, str) and re.match(r"([0-9]{4})(?:-|$)", value)
    return int(match[1]) if match and 1870 <= int(match[1]) <= 2199 else 0


def _tmdb(kind, q):
    movie = kind == "movie"
    path = "/search/movie" if movie else "/search/tv"
    key = "title" if movie else "name"
    for item in get("tmdb", path, query=q, include_adult="false")["results"][:20]:
        if item.get("adult") or type(item.get("id")) is not int:
            continue
        yield dict(
            ref=f"tmdb:{item['id']}",
            title=item.get(key) or item.get("original_" + key),
            originalTitle=item.get("original_" + key),
            image=f"https://image.tmdb.org/t/p/w342{item.get('poster_path') or ''}",
            year=release_year(item.get("release_date" if movie else "first_air_date")),
        )


def _remote_search(kind, q, source):
    data = remote("search", dict(kind=kind, query=q, provider=source, language="zh-CN"))
    rows = data["candidates"]
    if not isinstance(rows, list) or (not rows and data["notes"]):
        raise ValueError(f"{SOURCES[source]} 暂时无法获取影视资料")
    if not rows and source == "tvmaze" and chinese(q):
        yield from _tvmaze(localized(q))
        return
    pattern = r"Q[1-9][0-9]{0,11}" if source == "wikidata" else r"[1-9][0-9]{0,11}"
    for row in rows[:20]:
        if row["provider"] != source or not re.fullmatch(pattern, row["id"]):
            raise ValueError("元数据服务返回的作品来源或编号不匹配")
        year = row.get("year")
        yield dict(
            ref=f"{source}:{row['id']}",
            title=row["title"],
            originalTitle=row.get("original_title"),
            image=row.get("cover_url"),
            year=year if type(year) is int and 1870 <= year <= 2199 else 0,
        )


def _tvmaze(rows):
    for show, title, year in rows:
        if type(show.get("id")) is not int:
            continue
        yield dict(
            ref=f"tvmaze:{show['id']}",
            title=title or show.get("name"),
            originalTitle=show.get("name"),
            image=(show.get("image") or {}).get("medium"),
            year=release_year(show.get("premiered")) or year,
        )


def clean_text(value) -> str:
    return (
        " ".join(value.split())
        if isinstance(value, str) and "\x00" not in value
        else ""
    )


def search(kind: str, q: str, season: int = 1) -> list[dict]:
    source = _source(kind)
    if kind == "series":
        check_season(season)
    if not isinstance(q, str) or len(q) > 120 or "\x00" in q:
        raise ValueError("请输入不超过 120 个字符的片名")
    q = clean_text(q)
    if not q:
        return []
    try:
        if metadata_url():
            candidates = _remote_search(kind, q, source)
        elif source == "tmdb":
            candidates = _tmdb(kind, q)
        elif source == "tvmaze":
            candidates = _tvmaze(shows(q))
        else:
            candidates = movies(q)
        result = {}
        for item in candidates:
            title = clean_text(item.get("title"))
            ref = item["ref"]
            if (
                not title
                or ref in result
                or not re.fullmatch(r"[a-z]+:Q?[1-9][0-9]{0,11}", ref)
            ):
                continue
            image = item.get("image")
            result[ref] = dict(
                kind=kind,
                title=title,
                originalTitle=clean_text(item.get("originalTitle")) or title,
                ref=ref,
                source=SOURCES[source],
                season=season if kind == "series" else 1,
                year=item["year"],
                image=image
                if isinstance(image, str) and IMAGE.fullmatch(image)
                else "",
                total=1 if kind == "movie" else 0,
                bgm=0,
                day=0,
                enabled=True,
            )
        return list(result.values())
    except (AttributeError, KeyError, IndexError, TypeError):
        raise ValueError(f"{SOURCES[source]} 片名资料格式无效，请稍后再试") from None
