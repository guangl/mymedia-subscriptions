"""Public film and series indexes. Keep credentials and tracker links out of jobs."""

import base64
import hashlib
import json
import os
import re
from threading import Lock
from time import monotonic
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx

from ..io import fetch
from .matching import TMDB, match

PUBLIC = "https://torrents-csv.com/service/search"
HASH = re.compile(r"[a-fA-F0-9]{40}")
_CATEGORIES = {"movie": 2000, "series": 5000}
_SENSITIVE = re.compile(
    r"https?://|magnet:|(?:passkey|api[_-]?key|access[_-]?token|token|authkey)\s*[=:]",
    re.I,
)
_indexers_lock = Lock()
_indexers_cache = None


class _Unavailable(ValueError):
    """A short, safe status for the client. Never include raw upstream errors."""


def prowlarr():
    return bool(os.getenv("PROWLARR_URL") or os.getenv("PROWLARR_API_KEY"))


def label():
    return "Prowlarr" if prowlarr() else "Torrents.csv"


def _connection():
    host = os.getenv("PROWLARR_URL", "").strip().rstrip("/")
    token = os.getenv("PROWLARR_API_KEY", "").strip()
    base = urlsplit(host)
    if (
        not re.fullmatch("[a-zA-Z0-9._~=-]{1,512}", token)
        or base.scheme not in ("http", "https")
        or not base.hostname
        or base.username is not None
        or base.query
        or base.fragment
        or base.port == 0
        or "\\" in host
        or any(c.isspace() for c in host)
        or not host.isprintable()
    ):
        raise _Unavailable("请检查 Prowlarr 地址与 API Key")
    return host, token


def _request(host, token, path, **params):
    start = monotonic()
    with httpx.stream(
        "GET",
        host + "/api/v1/" + path,
        params=params,
        headers={"X-Api-Key": token},
        follow_redirects=False,
        trust_env=False,
        timeout=15,
    ) as response:
        if response.status_code != 200:
            raise _Unavailable(f"Prowlarr 索引请求失败（HTTP {response.status_code}）")
        data = bytearray()
        for chunk in response.iter_bytes():
            if len(data) + len(chunk) > 4 * 1024 * 1024 or monotonic() - start > 20:
                raise _Unavailable("Prowlarr 响应超限")
            data.extend(chunk)
    rows = json.loads(data)
    if not isinstance(rows, list):
        raise _Unavailable("Prowlarr 返回的索引格式无效")
    return rows


def _public_indexers(host, token):
    # Prowlarr's -2 means all torrent indexers, including private trackers.
    # Cache only public IDs, never the indexer configuration or credentials.
    global _indexers_cache
    key = (host, hashlib.sha256(token.encode()).digest())
    with _indexers_lock:
        now = monotonic()
        if (
            not _indexers_cache
            or _indexers_cache[0] != key
            or now >= _indexers_cache[1]
        ):
            ids = sorted(
                {
                    item["id"]
                    for item in _request(host, token, "indexer")
                    if isinstance(item, dict)
                    and item.get("enable") is True
                    and item.get("protocol") == "torrent"
                    and item.get("privacy") == "public"
                    and type(item.get("id")) is int
                    and 0 < item["id"] <= 2**31 - 1
                }
            )
            _indexers_cache = (key, now + 60, ids)
        # Never send an empty list, which would search every configured tracker.
        if not _indexers_cache[2]:
            raise _Unavailable("请在 Prowlarr 启用公开 BT 索引站")
        return _indexers_cache[2]


def _category_matches(categories, kind):
    if categories is None or categories == []:
        return True
    if not isinstance(categories, list):
        return False
    # Indexer-specific category IDs can accompany the standard Torznab ID.
    standard = set()
    for item in categories:
        if not isinstance(item, dict) or type(item.get("id")) is not int:
            return False
        if item["id"] < 100000:
            standard.add(item["id"] // 1000)
    return standard == {_CATEGORIES[kind] // 1000}


def _prowlarr(query, kind):
    _validate_query(query, kind)
    host, token = _connection()
    indexers = _public_indexers(host, token)
    rows = _request(
        host,
        token,
        "search",
        query=query,
        indexerIds=indexers,
        categories=_CATEGORIES[kind],
        type="search",
        limit=100,
    )
    return [
        item
        for item in rows
        if isinstance(item, dict)
        and type(item.get("indexerId")) is int
        and item["indexerId"] in indexers
        and item.get("protocol") == "torrent"
        and _category_matches(item.get("categories"), kind)
    ]


def _digest(value):
    if not isinstance(value, str):
        return None
    if re.fullmatch("[a-zA-Z2-7]{32}", value):
        value = base64.b32decode(value.upper()).hex()
    if HASH.fullmatch(value) and int(value, 16):
        return value.lower()


def _hash(item):
    # InfoHash and magnet identity must agree. Ignore proxy / download URLs.
    digests = {
        _digest(item[k])
        for k in ("infohash", "infoHash")
        if item.get(k) not in (None, "")
    }
    link = item.get("magnetUrl")
    if isinstance(link, str) and link.lower().startswith("magnet:"):
        if not link.lower().startswith("magnet:?") or len(link) > 16384:
            return None
        try:
            fields = parse_qsl(link[8:], keep_blank_values=True, max_num_fields=80)
            xt = [value for key, value in fields if key.lower() == "xt"]
        except ValueError:
            return None
        if len(xt) != 1 or not xt[0].lower().startswith("urn:btih:"):
            return None
        digests.add(_digest(xt[0][9:]))
    return digests.pop() if len(digests) == 1 else None


def _validate_query(query, kind):
    if kind not in _CATEGORIES:
        raise ValueError("不支持的资源类型")
    token = os.getenv("PROWLARR_API_KEY", "").strip()
    if (
        not isinstance(query, str)
        or not query.strip()
        or len(query) > 300
        or not query.isprintable()
        or _SENSITIVE.search(query)
        or (token and token in query)
    ):
        raise ValueError("无效的资源关键词")


def _count(value, maximum=2**63 - 1):
    if isinstance(value, str) and re.fullmatch("[0-9]{1,19}", value):
        value = int(value)
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("无效的资源数量")
    return value


def _search(title, kind):
    _validate_query(title, kind)
    token = os.getenv("PROWLARR_API_KEY", "").strip()
    if prowlarr():
        rows = _prowlarr(title, kind)
    else:
        url = PUBLIC + "?" + urlencode({"q": title, "size": 100})
        rows = json.loads(fetch(url))["torrents"]
    if not isinstance(rows, list):
        raise ValueError("无效的索引响应")
    for item in rows[:400]:
        if (
            not isinstance(item, dict)
            or item.get("private")
            or item.get("privacy", "public") != "public"
            or item.get("protocol", "torrent") != "torrent"
        ):
            continue
        name = item.get("name") or item.get("title")
        if (
            not isinstance(name, str)
            or not name.strip()
            or not name.isprintable()
            or len(name) > 512
            or _SENSITIVE.search(name)
            or (token and token in name)
        ):
            continue
        digest = _hash(item)
        if not digest:
            continue
        try:
            row = dict(
                title=name,
                url="magnet:?xt=urn:btih:" + digest,
                size=_count(item.get("size_bytes", item.get("size", 0))),
            )
            if item.get("seeders") is not None:
                row["seeders"] = _count(item["seeders"], 2**31 - 1)
            for tag in ("tmdbId", "tvMazeId"):
                if item.get(tag) is not None:
                    row[tag] = _count(item[tag], 10**12 - 1)
        except ValueError:
            continue
        yield row


def _verified(show, rows):
    chosen, episodes = {}, {}
    for row in rows:
        if any(
            row.get(tag)
            and show.ref.startswith(provider + ":")
            and show.ref != f"{provider}:{row[tag]}"
            for tag, provider in (("tmdbId", "tmdb"), ("tvMazeId", "tvmaze"))
        ):
            continue
        if row.get("tmdbId") and any(
            int(t) != row["tmdbId"] for t in TMDB.findall(row["title"])
        ):
            continue
        n = match(show, row["title"])
        if not n:
            continue
        url = row["url"]
        # One hash claimed by different episodes is not a safe single-file task.
        if episodes.setdefault(url, n) != n:
            chosen.pop(url, None)
            episodes[url] = None
        elif url not in chosen or row.get("seeders", 0) > chosen[url].get("seeders", 0):
            chosen[url] = row
    return list(chosen.values())


def releases(show, cache):
    if show.kind not in _CATEGORIES:
        raise ValueError("不支持的资源类型")
    aliases = dict.fromkeys(
        t.strip() for t in (show.originalTitle, show.title) if t.strip()
    )
    inactive = []
    for alias in aliases:
        key = (label(), show.kind, alias)
        try:
            if key not in cache:
                cache[key] = list(_search(alias, show.kind))
            rows = _verified(show, cache[key])
            if any(row.get("seeders") != 0 for row in rows):
                return rows, []
            if rows:
                inactive = rows
        except _Unavailable as e:
            return [], [str(e)]
        except (
            OSError,
            httpx.HTTPError,
            httpx.InvalidURL,
            TypeError,
            KeyError,
            ValueError,
            RecursionError,
        ):
            return [], [label() + " 无法读取资源，请检查来源配置或稍后重试"]
    return inactive, []
