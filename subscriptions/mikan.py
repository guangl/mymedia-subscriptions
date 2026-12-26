"""Use an exact Bangumi subject match before reading a Mikan release feed."""

import re
from functools import lru_cache
from html import unescape
from time import time
from urllib.parse import quote

from .io import fetch
from .model import parse

BASE = "https://mikanani.me"


def page(path):
    return unescape(fetch(BASE + path).decode("utf-8"))


@lru_cache(maxsize=2)
def current(day):
    return re.findall(r'href="/Home/Bangumi/(\d+)"[^>]+title="([^"]+)"', page("/"))


@lru_cache(maxsize=1024)
def subject(mid, day):
    text = page("/Home/Bangumi/" + mid)
    match = re.search(
        r'href="https?://(?:bgm\.tv|bangumi\.tv|chii\.in)/subject/(\d+)[/"]', text
    )
    return int(match[1]) if match else None


@lru_cache(maxsize=512)
def lookup(bgm, title, day):
    candidates = [mid for mid, name in current(day) if name == title]
    if not candidates:
        result = page("/Home/Search?searchstr=" + quote(title, safe=""))
        candidates = re.findall(r'href="/Home/Bangumi/(\d+)"', result)
    for mid in list(dict.fromkeys(candidates))[:5]:
        if subject(mid, day) == bgm:
            return mid
    return None


def releases(show):
    mid = lookup(show.bgm, show.name, int(time() // 86400))
    if not mid:
        return []
    result = []
    for row in parse(fetch(BASE + "/RSS/Bangumi?bangumiId=" + mid)):
        if not re.fullmatch(
            r"https://mikanani\.me/Download/[0-9]+/[a-fA-F0-9]{40}\.torrent", row["url"]
        ):
            continue
        if match := re.match(r"^\[([^\]]+)\]", row["title"]):
            row["group"] = match[1]
        result.append(row)
    return result
