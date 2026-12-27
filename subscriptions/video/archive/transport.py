"""Resolve Archive's public metadata and original torrent on its own servers."""

import hashlib
import json
import re
from functools import lru_cache
from threading import BoundedSemaphore
from time import monotonic
from urllib.parse import urlencode

import httpx

from ... import io, torrent_identity

BASE = "https://archive.org"
IDENTIFIER = r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}"
_LINK = re.compile(
    rf"{BASE.replace('.', '[.]')}/download/({IDENTIFIER})/\1_archive\.torrent"
)
_HOST = re.compile(r"(?:ia|dn)[0-9]{3,9}\.[a-z]{2}\.archive\.org")
_CAPACITY = BoundedSemaphore(3)
_FAILURES = (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, RecursionError)


def server_name(host):
    return isinstance(host, str) and _HOST.fullmatch(host) is not None


def identifier(url):
    m = isinstance(url, str) and _LINK.fullmatch(url)
    return m[1] if m and ".." not in m[1] else ""


def link(key):
    return f"{BASE}/download/{key}/{key}_archive.torrent"


def public(data):
    flags = ("access-restricted-item", "is_dark", "private", "noindex")
    return isinstance(data, dict) and all(
        data.get(k) in (None, False, "false", "0") for k in flags
    )


@lru_cache(maxsize=64)
def _json(url, window):
    if not _CAPACITY.acquire(timeout=3):
        raise ValueError("档案检索繁忙")
    try:
        data = json.loads(io.fetch(url, trust_env=False))
        if not isinstance(data, dict):
            raise ValueError("档案索引无效")
        return data
    finally:
        _CAPACITY.release()


def query(q):
    params = {
        "output": "json",
        "q": q,
        "fl[]": "identifier,title,year,licenseurl",
        "rows": 20,
    }
    url = BASE + "/advancedsearch.php?" + urlencode(params)
    return _json(url, int(monotonic() // 300))["response"]["docs"]


def metadata(key):
    if not isinstance(key, str) or not re.fullmatch(IDENTIFIER, key) or ".." in key:
        raise ValueError("无效档案标识")
    data = _json(f"{BASE}/metadata/{key}", int(monotonic() // 300))
    meta = data.get("metadata")
    if (
        not public(data)
        or not public(meta)
        or meta.get("identifier") != key
        or meta.get("mediatype") != "movies"
        or not isinstance(data.get("files"), list)
        or len(data["files"]) > 1500
    ):
        raise ValueError("无法核实公开档案")
    return data


def _servers(data, key):
    directory = data.get("dir")
    if not isinstance(directory, str) or not re.fullmatch(
        rf"/[0-9]{{1,4}}/items/{re.escape(key)}", directory
    ):
        return []
    return list(
        dict.fromkeys(
            f"https://{host}{directory.removesuffix(key)}"
            for host in (data.get("d1"), data.get("d2"), data.get("server"))
            if server_name(host)
        )
    )


def _seeded(raw, servers):
    # Archive's HTTP tracker and stale web seeds can point to retired nodes.
    # Keep the official info dictionary byte-for-byte (including every piece),
    # binding transport only to current HTTPS origins in the public catalogue.
    info = torrent_identity.info_bytes(raw)
    seeds = [s.encode("ascii") for s in servers]
    urls = b"".join(str(len(s)).encode() + b":" + s for s in seeds)
    return b"d4:info" + info + b"8:url-listl" + urls + b"ee"


def source(url):
    key = identifier(url)
    try:
        data = metadata(key)
        name = key + "_archive.torrent"
        (record,) = [
            r
            for r in data["files"]
            if isinstance(r, dict)
            and r.get("name") == name
            and r.get("format") == "Archive BitTorrent"
        ]
        sha1 = torrent_identity.digest(record.get("sha1"))
        if not sha1 or not 0 < int(record["size"]) <= 8388608:
            raise ValueError()
        servers = _servers(data, key)
        for base in servers:
            try:
                raw = io.fetch(base + key + "/" + name, trust_env=False)
                if (
                    len(raw) != int(record["size"])
                    or hashlib.sha1(raw, usedforsecurity=False).hexdigest() != sha1
                ):
                    continue
                torrent = _seeded(raw, servers)
                return torrent, torrent_identity.torrent(torrent)
            except _FAILURES:
                continue
    except _FAILURES:
        pass
    raise torrent_identity.Rejected("无法核实公开档案种子")
