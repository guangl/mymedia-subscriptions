"""Bounded, credential-scoped requests to the three public metadata APIs."""

import json
import os
import re
from contextlib import closing
from email.utils import parsedate_to_datetime
from threading import BoundedSemaphore
from time import monotonic, time

import httpx

from ..model import SOURCES

_BASE = {
    "tmdb": "https://api.themoviedb.org/3",
    "tvmaze": "https://api.tvmaze.com",
    "wikidata": "https://www.wikidata.org",
}
_LIMIT = 8 * 1024 * 1024
_slots = BoundedSemaphore(3)
_retry_at: dict[str, float] = {}
# The transport pools TLS connections but never follows redirects, stores cookies,
# or logs request URLs. A TMDB v3 key has to travel in the query string.
_transport = httpx.HTTPTransport(trust_env=False)


def tmdb_key() -> str:
    return os.getenv("TMDB_API_KEY", "").strip()


def _authenticate(headers: dict, params: dict):
    key = tmdb_key()
    if not key:
        raise ValueError("请先配置 TMDB API Key 或读取令牌")
    if re.fullmatch("[a-fA-F0-9]{32}", key):
        params["api_key"] = key
    elif token := re.fullmatch(r"(?i:Bearer )?([a-zA-Z0-9_.~-]{1,4096})", key):
        headers["Authorization"] = f"Bearer {token[1]}"
    else:
        raise ValueError("请检查 TMDB API Key 或读取令牌格式")
    params["language"] = "zh-CN"


def _backoff(value: str) -> float:
    if re.fullmatch("[0-9]{1,6}", value):
        return max(1, int(value))
    try:
        return max(1, parsedate_to_datetime(value).timestamp() - time())
    except (ValueError, TypeError, OSError, OverflowError):
        return 60


def _read(source: str, response: httpx.Response, start: float):
    label = SOURCES[source]
    if response.status_code == 429:
        retry = response.headers.get("Retry-After", "")
        _retry_at[source] = monotonic() + _backoff(retry)
        raise ValueError(f"{label} 请求过于频繁，请稍后再试")
    if source == "tmdb" and response.status_code in (401, 403):
        raise ValueError("请检查 TMDB API Key 或读取令牌")
    if response.status_code != 200:
        raise ValueError(f"{label} 暂时不可用（HTTP {response.status_code}）")
    length = response.headers.get("Content-Length", "")
    if length.isdecimal() and (len(length) > 12 or int(length) > _LIMIT):
        raise ValueError(f"{label} 响应过大")
    data = bytearray()
    for chunk in response.iter_bytes():
        if len(data) + len(chunk) > _LIMIT:
            raise ValueError(f"{label} 响应过大")
        if monotonic() - start > 12:
            raise ValueError(f"{label} 响应超时")
        data.extend(chunk)
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise ValueError(f"{label} 返回的资料格式无效") from None


def get(source: str, path: str, *, optional=False, **params):
    if source not in _BASE or not re.fullmatch(r"/[a-z0-9]+(?:[./][a-z0-9]+)*", path):
        raise ValueError("无效的影视资料来源")
    headers = {
        "User-Agent": "MediaSubscriptions/0.1 (https://github.com/guangl/my-media)",
        "Accept": "application/json",
    }
    if source == "tmdb":
        _authenticate(headers, params)
    if not _slots.acquire(timeout=3):
        raise ValueError("影视资料来源繁忙，请稍后再试")
    try:
        start = monotonic()
        if start < _retry_at.get(source, 0):
            raise ValueError(f"{SOURCES[source]} 请求过于频繁，请稍后再试")
        request = httpx.Request(
            "GET",
            _BASE[source] + path,
            params=params,
            headers=headers,
            extensions={"timeout": httpx.Timeout(8, connect=4).as_dict()},
        )
        with closing(_transport.handle_request(request)) as response:
            if optional and response.status_code == 404:
                return None
            if source == "tvmaze" and path == "/lookup/shows":
                # TVmaze resolves IMDb IDs with a 301. Only read the numeric ID,
                # never request a provider-supplied URL or pass on its headers.
                if response.status_code == 301:
                    match = re.fullmatch(
                        r"https://api\.tvmaze\.com/shows/([1-9][0-9]{0,11})",
                        response.headers.get("location", ""),
                    )
                    if not match:
                        raise ValueError("TVmaze 剧集编号不匹配")
                    return {"id": int(match[1])}
            return _read(source, response, start)
    except (httpx.HTTPError, OSError, UnicodeError):
        raise ValueError(f"{SOURCES[source]} 暂时无法获取影视资料") from None
    finally:
        _slots.release()
