"""Public film and series indexes. Keep credentials and tracker links out of jobs."""

import base64
import hashlib
import json
import os
import re
from dataclasses import dataclass
from socket import gaierror
from threading import Lock
from time import monotonic
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx

from ..io import fetch
from . import archive
from .catalogue.wikidata import english_film_title
from .matching import TMDB, canonical, match

PUBLIC = "https://torrents-csv.com/service/search"
HASH = re.compile(r"[a-fA-F0-9]{40}")
_CATEGORIES = {"movie": 2000, "series": 5000}
_SENSITIVE = re.compile(
    r"https?://|magnet:|(?:passkey|api[_-]?key|access[_-]?token|token|authkey)\s*[=:]",
    re.I,
)
_indexers_lock = Lock()
_indexers_cache = None

_FAILURES = (
    OSError,
    httpx.HTTPError,
    httpx.InvalidURL,
    TypeError,
    KeyError,
    ValueError,
    RecursionError,
)
_RETRY_SECONDS = 15
_MAX_PROBES = 4
_PROBE_SECONDS = 8


class _Unavailable(ValueError):
    """A short, safe status for the client. Never include raw upstream errors."""


class _BatchFailure(_Unavailable):
    """A rejected group can be retried as smaller public groups."""


class _Stop(_Unavailable):
    """A different title cannot fix authorization or rate limits."""


@dataclass
class _Result:
    rows: list
    error: str = ""
    retry_at: float = 0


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


def _stop_status(response):
    return response.is_redirect or response.status_code in (401, 403, 407, 429)


def _request(host, token, path, *, deadline=None, **params):
    start = monotonic()
    end = min(deadline, start + 20) if deadline is not None else start + 20
    if end <= start:
        raise _Unavailable("Prowlarr 索引请求超时")
    with httpx.stream(
        "GET",
        host + "/api/v1/" + path,
        params=params,
        headers={"X-Api-Key": token},
        follow_redirects=False,
        trust_env=False,
        timeout=min(15, end - start),
    ) as response:
        if response.status_code != 200:
            if response.status_code in (500, 502, 503, 504):
                error = _BatchFailure
            elif _stop_status(response):
                error = _Stop
            else:
                error = _Unavailable
            raise error(f"Prowlarr 索引请求失败（HTTP {response.status_code}）")
        data = bytearray()
        for chunk in response.iter_bytes():
            if len(data) + len(chunk) > 4 * 1024 * 1024 or monotonic() > end:
                raise _Unavailable("Prowlarr 响应超限")
            data.extend(chunk)
    try:
        rows = json.loads(data)
    except (ValueError, RecursionError):
        raise _BatchFailure("Prowlarr 返回的索引格式无效") from None
    if not isinstance(rows, list):
        raise _BatchFailure("Prowlarr 返回的索引格式无效")
    return rows


def _source_key(*connection):
    return hashlib.sha256("\0".join(connection).encode()).digest()


def _public_indexers(host, token, blocked=""):
    # Prowlarr's -2 means all torrent indexers, including private trackers.
    # Cache only public IDs, never the indexer configuration or credentials.
    global _indexers_cache
    key = _source_key(host, token)
    with _indexers_lock:
        now = monotonic()
        if (
            not _indexers_cache
            or _indexers_cache[0] != key
            or now >= _indexers_cache[1]
        ):
            if blocked:
                raise _Stop(blocked)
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


def _prowlarr(query, kind, connection=None, indexers=None, deadline=None):
    _validate_query(query, kind)
    host, token = connection or _connection()
    if indexers is None:
        indexers = _public_indexers(host, token)
    if not indexers:
        raise _Stop("请在 Prowlarr 启用公开 BT 索引站")
    rows = _request(
        host,
        token,
        "search",
        deadline=deadline,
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


def _search(title, kind, connection=None, indexers=None, deadline=None):
    _validate_query(title, kind)
    if connection is None:
        connection = _connection() if prowlarr() else ()
    token = connection[1] if connection else ""
    if connection:
        rows = _prowlarr(title, kind, connection, indexers, deadline)
    else:
        # A trailing ! can be parsed as an incomplete NOT by the public index.
        # Keep both original names intact for release and file verification.
        query = title.rstrip("!！").rstrip()
        if not query:
            raise _Unavailable("Torrents.csv 缺少有效的检索词")
        url = PUBLIC + "?" + urlencode({"q": query, "size": 100})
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


def _verified(show, rows, number=None):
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
        elif url not in chosen or _availability(row) > _availability(chosen[url]):
            chosen[url] = row
    # Check hash conflicts across all episodes before narrowing a replacement.
    return [
        row for url, row in chosen.items() if number is None or episodes[url] == number
    ]


def _availability(row):
    # Unknown availability is usable, but prefer a measured positive count.
    return row.get("seeders") != 0, row.get("seeders", 0)


def _message(error, source):
    if isinstance(error, _Unavailable):
        return str(error)
    if isinstance(error, httpx.HTTPStatusError):
        return f"{source} 索引请求失败（HTTP {error.response.status_code}）"
    if isinstance(error, httpx.TimeoutException):
        return source + " 索引请求超时"
    if isinstance(error, (gaierror, httpx.ConnectError)):
        return source + " 无法连接索引服务"
    return source + " 无法读取资源，请检查来源配置或稍后重试"


def _probe_deadline(cache, scope):
    # Share a small recovery budget across all aliases and titles in this scan.
    now = monotonic()
    key = ("probes", scope)
    started, count = cache.get(key, (now, 0))
    if count >= _MAX_PROBES or now - started >= _PROBE_SECONDS:
        return None
    cache[key] = started, count + 1
    # A slow first half must leave time for its sibling.
    return min(started + _PROBE_SECONDS, now + _PROBE_SECONDS / 2)


def _blocked(cache, scope):
    until, failure = cache.get(("offline", scope), (0, ""))
    return failure if until > monotonic() else ""


def _lookup(alias, kind, connection, ids, cache, scope):
    source = scope[0]
    rows, failure = [], ""
    # Keep healthy searches to one request. Split a failed batch breadth first
    # and filter each reply against exactly the IDs sent in that request.
    groups = [ids]
    for index, group in enumerate(groups):
        deadline = None
        if index:
            deadline = _probe_deadline(cache, scope)
            if deadline is None:
                break
        try:
            rows.extend(_search(alias, kind, connection, group, deadline))
        except _FAILURES as error:
            failure = _message(error, source)
            if isinstance(
                error, (_Stop, gaierror, httpx.ConnectError, httpx.ConnectTimeout)
            ) or (
                isinstance(error, httpx.HTTPStatusError)
                and _stop_status(error.response)
            ):
                cache["offline", scope] = monotonic() + _RETRY_SECONDS, failure
                break
            if isinstance(error, (_BatchFailure, httpx.ReadTimeout)) and len(group) > 1:
                pivot = len(group) // 2
                groups.extend([group[:pivot], group[pivot:]])
    return _Result(rows, failure, monotonic() + _RETRY_SECONDS if failure else 0)


def recovery_cache(number):
    """During a handoff the primary title can return only the stalled hash."""
    if type(number) is not int or not 1 <= number <= 5000:
        raise ValueError("无效的换源集数")
    return {"replacement": number}


def _indexed(show, cache):
    if show.kind not in _CATEGORIES:
        raise ValueError("不支持的资源类型")
    aliases, errors = [], []
    for title in (show.originalTitle, show.title):
        alias = title.strip() if isinstance(title, str) else ""
        if not alias or alias in aliases:
            continue
        try:
            _validate_query(alias, show.kind)
        except ValueError:
            errors.append("无效的资源关键词")
        else:
            aliases.append(alias)
    if not aliases:
        return [], ["无效的资源关键词"]
    if errors:
        # Normalization strips URL punctuation. An excluded name must not
        # accidentally authorize a release returned by the valid alias.
        show = show.model_copy(update={"title": aliases[0], "originalTitle": ""})

    source = label()
    try:
        connection = _connection() if prowlarr() else ()
    except _FAILURES as error:
        return [], [_message(error, source)]
    # Neither old results nor a failure on a previous connection should survive
    # a host, credential or enabled-indexer change. Do not put secrets in keys.
    scope = (source, _source_key(*connection))
    blocked = _blocked(cache, scope)
    try:
        ids = (
            tuple(_public_indexers(*connection, blocked=blocked)) if connection else ()
        )
    except _FAILURES as error:
        failure = _message(error, source)
        if not blocked:
            cache["offline", scope] = monotonic() + _RETRY_SECONDS, failure
        return [], [failure]

    number = cache.get("replacement")
    scanned = []

    def lookup(alias):
        key = (scope, ids, show.kind, alias)
        result = cache.get(key)
        if result is None or (result.error and monotonic() >= result.retry_at):
            # A sibling query may have hit a rate limit. Reuse already verified
            # results while starting no further network requests in this scan.
            if blocked := _blocked(cache, scope):
                errors.append(blocked)
                return
            result = cache[key] = _lookup(
                alias, show.kind, connection, ids, cache, scope
            )
        scanned.extend(result.rows)
        if result.error:
            errors.append(result.error)

    for alias in aliases:
        lookup(alias)
        rows = _verified(show, scanned, number)
        if number is None and any(row.get("seeders") != 0 for row in rows):
            return rows, []

    # Recovery also needs alternatives to a stalled but apparently seeded hash.
    if not errors and show.kind == "movie":
        english = english_film_title(show)
        if canonical(english) not in {"", *(canonical(name) for name in aliases)}:
            try:
                _validate_query(english, show.kind)
            except ValueError:
                return rows, []
            show._english = english
            lookup(english)
            rows = _verified(show, scanned, number)
    if any(row.get("seeders") != 0 for row in rows):
        return rows, []
    return rows, list(dict.fromkeys(errors))


def _series_target(show, rows, missing, number):
    # The disc resolver takes the first non-skipped episode as an OCR target.
    # A handoff must inspect that exact episode even if the stalled row is seeded.
    skipped = set(show.skip)
    if number is None:
        covered = {match(show, r["title"]) for r in rows if r.get("seeders") != 0}
        skipped.update(n for n in covered if n)
        if missing is not None:
            number = min(missing - skipped, default=0)
    if number is not None:
        if (
            not 1 <= number <= (show.total or 5000)
            or number in skipped
            or (missing is not None and number not in missing)
        ):
            return None
        skipped.update(range(1, number))
    return show.model_copy(update={"skip": sorted(skipped)})


def releases(show, cache, *, missing=None):
    rows, errors = _indexed(show, cache)
    if not archive.enabled() or show.kind not in _CATEGORIES:
        return rows, errors
    number = cache.get("replacement")
    if not number and show.kind == "movie" and any(r.get("seeders") != 0 for r in rows):
        return rows, errors
    # Never pass an invalid alias, a credential or a private index query
    # through the public fallback. Operators choose this provider globally.
    try:
        for name in (show.title, show.originalTitle):
            if name:
                _validate_query(name, show.kind)
    except ValueError:
        return rows, errors
    target = show
    if show.kind == "series":
        target = _series_target(show, rows, missing, number)
        if target is None:
            return rows, errors
    extra, problems = archive.releases(target)
    rows = _verified(show, [*rows, *extra], number)
    if any(r.get("seeders") != 0 for r in rows):
        return rows, []
    return rows, list(dict.fromkeys([*errors, *problems]))
