"""Public AniBT release endpoints and optional peer statistics."""

import re
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

BASE = "https://anibt.net/api/"
TRACKER = "https://tracker.anibt.net/announce"
HEADERS = {"User-Agent": "MediaSubscriptions/0.1"}
retry_at = 0.0


def torrent_url(release):
    if not re.fullmatch(r"o?rel_[A-Za-z0-9_-]{1,175}", release):
        raise ValueError("无效的 AniBT 发布编号")
    return (
        BASE
        + ("other-torrent/" if release.startswith("orel_") else "torrent/")
        + release
        + ".torrent"
    )


def release_id(url):
    m = re.fullmatch(
        r"https://anibt\.net/(?:api/(?:other-)?torrent/|(?:other-)?release/)(o?rel_[a-zA-Z0-9_-]{1,175})(?:\.torrent)?",
        url,
    )
    return m[1] if m else ""


def stats(rows):
    global retry_at
    if time.monotonic() < retry_at:
        return
    ids = list(dict.fromkeys(rid for row in rows if (rid := release_id(row["url"]))))[
        :60
    ]
    if not ids:
        return
    try:
        r = httpx.post(
            BASE + "tracker-stats/batch",
            json={
                "releases": [
                    {
                        "kind": "other-release"
                        if rid.startswith("orel_")
                        else "release",
                        "releaseId": rid,
                    }
                    for rid in ids
                ]
            },
            headers=HEADERS,
            timeout=4,
        )
        if r.status_code in (429, 503):
            delay = r.headers.get("Retry-After", "")
            retry_at = time.monotonic() + (int(delay) if delay.isdigit() else 30)
            return
        data = r.raise_for_status().json()["statsByRelease"]
        for row in rows:
            rid = release_id(row["url"])
            item = data.get(
                "other-release" if rid.startswith("orel_") else "release", {}
            ).get(rid, {})
            if (
                item.get("state") in ("fresh", "stale")
                and type(item.get("seeders")) is int
            ):
                row["seeders"] = item["seeders"]
    except (httpx.HTTPError, KeyError, AttributeError, ValueError, TypeError):
        return


def convert(magnet):
    # Never send display names, tracker passkeys or private web seeds.
    if len(magnet.encode()) > 8192:
        raise ValueError("磁力链接过长")
    ids = parse_qs(urlsplit(magnet).query).get("xt", [])
    if (
        not ids
        or len(ids) > 2
        or any(
            not re.fullmatch(
                r"urn:(?:btih:(?:[a-f0-9]{40}|[a-z2-7]{32})|btmh:1220[a-f0-9]{64})",
                x,
                re.I,
            )
            for x in ids
        )
    ):
        raise ValueError("无效磁力链接")
    body = {"magnet": "magnet:?" + urlencode({"xt": ids}, doseq=True, safe=":")}
    retried = False
    while True:
        with httpx.stream(
            "POST", BASE + "magnet-to-torrent", headers=HEADERS, json=body, timeout=10
        ) as r:
            if r.status_code == 202:
                delay = r.headers.get("Retry-After", "")
                if retried or not delay.isdigit() or not 1 <= int(delay) <= 5:
                    raise ValueError("磁力解析排队中，请稍后重试")
            elif r.status_code == 200:
                buf = bytearray()
                for chunk in r.iter_bytes(65536):
                    buf.extend(chunk)
                    if len(buf) > 8388608:
                        raise ValueError("种子文件过大")
                if not buf.startswith(b"d") or not buf.endswith(b"e"):
                    raise ValueError("种子内容无效")
                return bytes(buf)
            else:
                raise ValueError("暂时无法转换磁力链接")
        retried = True
        time.sleep(int(delay))
