import json
import re
from urllib.parse import quote

import httpx

from . import anibt
from .calendar_feed import Calendar, china_now
from .io import fetch
from .localization import localize
from .model import MediaKind
from .video import service as video
from .video.catalogue.request import metadata_url, remote
from .video.model import KINDS

BGM = "https://api.bgm.tv/"


def feed(bgm):
    return f"https://anibt.net/rss/anime.xml?bgmId={bgm}"


def poster_url(row, entry):
    original = entry.get("image")
    if original and original.startswith("https://r2.anibt.net/"):
        return original
    src = row.get("image", "")
    # Continuing shows may be missing from this quarter's catalogue.
    match = re.fullmatch(
        r"(https://r2\.anibt\.net/anime_covers/[a-zA-Z0-9_-]+/[a-f0-9]{64})/v4/w240\.webp",
        src,
    )
    return match[1] + ".jpg" if match else row.get("poster") or src


def bangumi_subject(uid):
    if metadata_url():
        return remote(
            "work/document",
            dict(
                provider="bangumi",
                movie=False,
                language="zh-CN",
                operation={"work": dict(id=str(uid), basic=True)},
            ),
        )
    return json.loads(fetch(f"{BGM}v0/subjects/{uid}"))


def bangumi_episodes(uid):
    if metadata_url():
        return remote("subscriptions", dict(op="bangumi_episodes", id=uid))
    return json.loads(
        fetch(f"{BGM}v0/episodes?subject_id={uid}&type=0&limit=100", timeout=35)
    )


def bangumi_related(uid):
    if metadata_url():
        return remote("subscriptions", dict(op="bangumi_related", id=uid))
    return json.loads(fetch(f"{BGM}v0/subjects/{uid}/subjects"))


def bangumi(q):
    if metadata_url():
        operation = (
            dict(op="bangumi_search", query=q) if q else dict(op="bangumi_calendar")
        )
        data = remote("subscriptions", operation)
    else:
        data = json.loads(
            fetch(
                BGM
                + (
                    "search/subject/" + quote(q, safe="") + "?type=2"
                    if q
                    else "calendar"
                )
            )
        )
    rows = data.get("list", []) if q else [x for day in data for x in day["items"]]
    return [
        dict(
            kind="anime",
            title=x.get("name_cn") or x["name"],
            originalTitle=x["name"],
            bgm=x["id"],
            day=x.get("air_weekday", 0),
            total=x.get("eps_count") or 0,
            feeds=[dict(url=feed(x["id"]), offset=0)],
            poster=((x.get("images") or {}).get("large") or "").replace(
                "http://lain.bgm.tv/", "https://lain.bgm.tv/", 1
            ),
            image=((x.get("images") or {}).get("common") or "").replace(
                "http://lain.bgm.tv/", "https://lain.bgm.tv/", 1
            ),
            date=x.get("air_date", ""),
            rating=(x.get("rating") or {}).get("score", 0),
        )
        for x in rows
        if x.get("type") == 2
    ]


calendar = Calendar()


def anime_search(q):
    if q:
        if len(q) > 120:
            raise ValueError("搜索关键词不能超过 120 个字符")
        try:
            return localize(anibt.search(q))
        except (httpx.HTTPError, OSError, KeyError, TypeError, ValueError):
            try:
                return localize(bangumi(q))
            except (httpx.HTTPError, OSError, ValueError):
                matches = [
                    r
                    for r in anime_search("")
                    if q.casefold()
                    in (r["title"] + " " + r["originalTitle"]).casefold()
                ]
                if not matches:
                    raise ValueError(
                        "搜索服务暂时不可用，本周日历中没有匹配作品"
                    ) from None
                return matches
    weekly = calendar.load(lambda: bangumi(""), feed)
    try:
        now = china_now()
        catalogue = {
            x["bgm"]: x for x in calendar.season(now.year * 4 + (now.month - 1) // 3)
        }
    except ValueError:
        catalogue = {}
    return localize(
        [
            {
                **catalogue.get(x["bgm"], {}),
                **x,
                "poster": poster_url(x, catalogue.get(x["bgm"], {})),
                "total": catalogue.get(x["bgm"], {}).get("total", 0),
            }
            for x in weekly
        ]
    )


SEARCH = {MediaKind.ANIME: anime_search}


def kinds():
    return [k.value for k in SEARCH] + video.kinds()


def discover(kind, q, season=None):
    if kind in KINDS:
        return video.discover(kind, q, season)
    if kind not in SEARCH:
        raise ValueError("暂不支持该媒体类型")
    if season is not None and not q:
        rows = localize(calendar.season(season))
        # Only the seven-day programme has a specific episode for this week.
        now = china_now()
        if season == now.year * 4 + (now.month - 1) // 3:
            try:
                weekly = {r["bgm"]: r for r in calendar.load(lambda: bangumi(""), feed)}
            except ValueError:
                return rows
            for row in rows:
                slot = weekly.get(row["bgm"], {})
                if slot.get("episode"):
                    row["episode"] = slot["episode"]
        return rows
    return SEARCH[kind](q)
