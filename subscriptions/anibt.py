"""Anonymous AniBT Open API. Only query fixed endpoints, never account feeds."""

import json
import re
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from threading import Lock
from time import monotonic
from urllib.parse import urlencode, urljoin, urlsplit

import httpx

from .io import UA

BASE = "https://anibt.net"
CHINA = timezone(timedelta(hours=8))
SEASONS = ("WINTER", "SPRING", "SUMMER", "FALL")


class Public:
    def __init__(self, limit):
        self.limit = limit
        self.lock = Lock()
        self.cache = OrderedDict()
        self.calls = deque()
        self.retry = 0

    def get(self, path, ttl=300):
        with self.lock:
            now = monotonic()
            at, tag, old = self.cache.get(path, (-1e9, None, None))
            if old is not None and now - at < ttl:
                return old
            while self.calls and now - self.calls[0] >= 60:
                self.calls.popleft()
            try:
                if (
                    now < self.retry
                    or len(self.calls) >= self.limit
                    or (self.limit > 30 and sum(now - t < 1 for t in self.calls) >= 8)
                ):
                    raise ValueError("AniBT 请求限流，请稍后重试")
                headers = dict(UA)
                if tag:
                    headers["If-None-Match"] = tag
                url = BASE + path
                for _ in range(3):
                    self.calls.append(monotonic())
                    with httpx.stream(
                        "GET", url, headers=headers, timeout=8, follow_redirects=False
                    ) as r:
                        if r.status_code == 304 and old is not None:
                            self.cache[path] = (now, tag, old)
                            return old
                        if r.status_code == 308:
                            target = urljoin(url, r.headers.get("location", ""))
                            parts = urlsplit(target)
                            if (
                                parts.scheme != "https"
                                or parts.netloc != "anibt.net"
                                or parts.path != urlsplit(url).path
                                or target == url
                            ):
                                raise ValueError("AniBT 跳转地址异常")
                            url = target
                            headers.pop("If-None-Match", None)
                            continue
                        if r.status_code in (429, 503):
                            retry = r.headers.get("retry-after", "")
                            self.retry = monotonic() + (
                                min(3600, max(1, int(retry))) if retry.isdigit() else 30
                            )
                        r.raise_for_status()
                        buf = bytearray()
                        for chunk in r.iter_bytes(65536):
                            buf.extend(chunk)
                            if len(buf) > 8 * 1024 * 1024:
                                raise ValueError("AniBT 响应过大")
                        data = bytes(buf)
                        if path.startswith("/api/"):
                            result = json.loads(data)
                            if result.get("ok") is not True or not isinstance(
                                result.get("data"), dict
                            ):
                                raise ValueError("AniBT 响应无效")
                            data = result["data"]
                        if "no-store" not in r.headers.get("cache-control", ""):
                            self.cache[path] = (now, r.headers.get("etag"), data)
                            self.cache.move_to_end(path)
                            if len(self.cache) > 128:
                                self.cache.popitem(last=False)
                        return data
                raise ValueError("AniBT 重定向次数过多")
            except (ValueError, OSError, httpx.HTTPError):
                if old is not None and now - at < 900 and not path.startswith("/rss/"):
                    return old
                raise


api = Public(30)
rss = Public(120)


def catalogue(**params):
    data = api.get("/api/seasons/anime?" + urlencode(params))
    rows = []
    for group in data["byWeekday"]:
        for item in group["animes"]:
            if item["kind"] == "MOVIE" or ("season" in params and item["kind"] != "TV"):
                continue
            titles = item["title"]
            title = (
                titles.get("chinese") or titles.get("primary") or titles.get("japanese")
            )
            if not title or not item.get("bgmId"):
                continue
            day = item.get("weekday")
            count = item.get("rssReleaseCount")
            row = dict(
                kind="anime",
                bgm=item["bgmId"],
                title=title,
                originalTitle=titles.get("japanese") or titles.get("primary") or title,
                day=0 if day is None else day or 7,
                total=item.get("episodes") or 0,
                rating=item.get("rating"),
                image=item.get("cover") or "",
                date=item.get("premiereDate") or "",
            )
            if count is not None:
                row["resourceStatus"] = f"{count} 条资源" if count else "暂无资源"
            if item.get("scheduleStatus") == "scheduled" and item.get("airingAt"):
                row["airTime"] = datetime.fromtimestamp(
                    item["airingAt"], CHINA
                ).strftime("%H:%M")
            rows.append(row)
    return rows


def search(q):
    if len(q) > 120:
        raise ValueError("搜索关键词不能超过 120 个字符")
    m = re.fullmatch(
        r"(?:https://(?:bgm.tv/subject|anibt.net/anime)/|bgm:)([1-9][0-9]{0,7})/?", q
    )
    return catalogue(bgmId=int(m[1])) if m else catalogue(query=q)


def groups(bgm):
    return api.get("/api/anime/groups?bgmId=" + str(int(bgm)), ttl=900)


def mapped(rows, ranges):
    for r in rows:
        for span in ranges:
            if span["seriesFrom"] <= r["ep"] <= span["seriesTo"]:
                r = {**r, "ep": span["episodeFrom"] + r["ep"] - span["seriesFrom"]}
                break
        yield r
