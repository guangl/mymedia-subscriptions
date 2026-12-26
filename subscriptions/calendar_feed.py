import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from threading import Lock
from time import monotonic

import httpx

from . import anibt
from .io import fetch


class Weekly(HTMLParser):
    def __init__(self):
        super().__init__()
        self.day = 0
        self.heading = False
        self.card = None
        self.rows = []
        self.last = None

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        classes = attr.get("class", "").split()
        if tag == "h2":
            self.last = None
            self.heading = True
            self.card = None
        if "anibt-weekly-slot" in classes and self.day:
            self.card = {"day": self.day}
            self.last = None
        if self.last is not None and "anibt-poster-rating" in classes:
            if rating := re.fullmatch(r"评分 (\d+(?:\.\d+)?)", attr.get("title", "")):
                self.last["rating"] = float(rating[1])
        if self.card is None:
            return
        if tag == "img":
            src = attr.get("src", "")
            if src.startswith("https://r2.anibt.net/"):
                self.card["image"] = src
        if tag == "a" and (
            match := re.fullmatch(r"/anime/(\d+)", attr.get("href", ""))
        ):
            self.card["bgm"] = int(match[1])
        if tag == "h3" and attr.get("title") and self.card.get("bgm"):
            self.last = {**self.card, "title": attr["title"]}
            parts = re.split(r"\s+[/／]\s+", attr["title"])
            if len(parts) > 1:
                self.last["originalTitle"] = parts[-1].strip()
            self.rows.append(self.last)
            self.card = None

    def handle_data(self, text):
        if self.card is not None and re.fullmatch(
            r"(?:[01]\d|2[0-3]):[0-5]\d", text.strip()
        ):
            self.card["airTime"] = text.strip()
        if self.last is not None and (ep := re.fullmatch(r"第(\d+)集", text.strip())):
            self.last["episode"] = int(ep[1])
        if self.last is not None and (
            status := re.fullmatch(
                r"(?:[\d,]+ 条资源|待播出|暂无种子|播出中)", text.strip()
            )
        ):
            self.last["resourceStatus"] = status[0]
        if self.heading and (m := re.match("周([一二三四五六日])", text.strip())):
            self.day = "一二三四五六日".index(m[1]) + 1

    def handle_endtag(self, tag):
        if tag == "h2":
            self.heading = False


class Calendar:
    def __init__(self):
        self.rows = []
        self.until = 0
        self.lock = Lock()
        self.date = None

    def load(self, primary, feed):
        today = china_now().date()
        with self.lock:
            if self.rows and self.date == today and monotonic() < self.until:
                return self.rows
            try:
                parser = Weekly()
                parser.feed(fetch("https://anibt.net/").decode())
                rows = [
                    dict(
                        **r,
                        kind="anime",
                        total=0,
                        feeds=[{"url": feed(r["bgm"]), "offset": 0}],
                    )
                    for r in parser.rows
                ]
                if not rows:
                    raise ValueError("日历为空")
                ttl = 300
            except (httpx.HTTPError, OSError, ValueError):
                try:
                    rows = primary()
                    if not rows:
                        raise ValueError("日历为空")
                    ttl = 120
                except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
                    if self.rows and self.date == today:
                        return self.rows
                    raise ValueError("新番日历暂时不可用，请稍后重试") from None
            self.rows = rows
            self.date = today
            self.until = monotonic() + ttl
            return rows

    def season(self, key):
        now = china_now()
        current = now.year * 4 + (now.month - 1) // 3
        if type(key) is not int or abs(current - key) > 1:
            raise ValueError("仅支持上一季、当季和下一季")
        year, index = divmod(key, 4)
        try:
            return anibt.catalogue(season=f"{year}-{anibt.SEASONS[index]}")
        except (httpx.HTTPError, OSError, KeyError, TypeError, ValueError):
            raise ValueError("该季度新番暂时不可用，请稍后重试") from None


def china_now():
    return datetime.now(timezone(timedelta(hours=8)))
