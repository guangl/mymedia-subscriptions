"""AniBT personal RSS. Only the server sees the private URL."""

import json
import os
import re
import time
from tempfile import NamedTemporaryFile
from threading import Lock
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import httpx
from opencc import OpenCC

from .io import UA
from .model import Show, parse, season_number

ENDPOINT = "https://anibt.net/rss/subscriptions.xml"
converter = OpenCC("t2s")


def credentials(link):
    try:
        parts = urlsplit(link.strip())
        args = parse_qs(
            parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=3
        )
        token = args.get("key", args.get("token", [""]))[0]
        limit = int(args.get("limit", ["50"])[0])
        if (
            parts.scheme == "https"
            and parts.netloc == "anibt.net"
            and parts.path == "/rss/subscriptions.xml"
            and not parts.fragment
            and args.keys() <= {"key", "token", "limit"}
            and all(len(v) == 1 for v in args.values())
            and 1 <= limit <= 200
            and re.fullmatch(r"[!-~]{1,1024}", token)
        ):
            return {"key": token, "limit": limit}
    except (ValueError, AttributeError, TypeError):
        pass
    raise ValueError("请粘贴 AniBT「我的订阅」生成的完整个人 RSS 链接")


def read_feed(params):
    try:
        with httpx.stream(
            "GET",
            ENDPOINT + "?" + urlencode(params),
            headers=UA,
            timeout=12,
            follow_redirects=False,
        ) as r:
            if r.status_code == 401:
                raise ValueError("个人 RSS 令牌无效或已重置，请重新连接")
            if r.status_code == 429:
                raise ValueError("AniBT 请求限流，请稍后同步")
            if r.status_code != 200:
                raise ValueError("无法读取 AniBT 个人订阅，请检查链接")
            data = bytearray()
            for chunk in r.iter_bytes(65536):
                data.extend(chunk)
                if len(data) > 8388608:
                    raise ValueError("个人 RSS 响应过大")
    except (httpx.HTTPError, OSError):
        raise ValueError("AniBT 连接失败，请稍后同步") from None
    try:
        return list(parse(bytes(data), personal=True))
    except Exception:
        raise ValueError("个人 RSS 内容无效") from None


def managed(show):
    return any(f["url"] == ENDPOINT for f in show.get("feeds", []))


class Personal:
    def __init__(self, engine):
        self.engine = engine
        self.path = engine.file.with_suffix(".anibt")
        self.lock = Lock()
        self.rows = {}
        self.status = {"connected": self.path.is_file()}
        self.at = 0

    def sync(self, link=None, disconnect=False, automatic=False):
        with self.lock:
            engine = self.engine
            st = engine.state
            if disconnect:
                with engine.lock:
                    self.path.unlink(missing_ok=True)
                    self.rows = {}
                    self.status = {"connected": False}
                    for uid, show in st["shows"].items():
                        if managed(show) and show["enabled"]:
                            st.setdefault("anibtPaused", []).append(uid)
                            show["enabled"] = False
                    engine.save()
                return
            if automatic and (
                not self.path.exists() or time.time() - self.at < st["interval"] * 60
            ):
                return
            if link is None and not self.path.exists():
                raise ValueError("请先连接 AniBT 个人订阅")
            params = (
                credentials(link)
                if link is not None
                else json.loads(self.path.read_text())
            )
            try:
                releases = read_feed(params)
            except ValueError as exc:
                if link is not None:
                    raise
                with engine.lock:
                    self.at = time.time()
                    self.rows = {}
                    self.status = {**self.status, "error": str(exc)}
                if not automatic:
                    raise
                return
            grouped = {}
            for row in releases:
                if (
                    row.get("bgm")
                    and row.get("animeTitle")
                    and (
                        re.fullmatch(
                            r"https://anibt\.net/api/torrent/rel_[a-zA-Z0-9_-]+\.torrent",
                            row["url"],
                        )
                        or row["url"].startswith("magnet:?xt=urn:bt")
                    )
                ):
                    grouped.setdefault(row["bgm"], []).append(row)
            with engine.lock:
                if link is not None:
                    with NamedTemporaryFile(
                        dir=self.path.parent, delete=False, mode="w"
                    ) as temp:
                        json.dump(params, temp)
                    os.replace(temp.name, self.path)
                for uid in st.pop("anibtPaused", []):
                    show = st["shows"].get(uid)
                    if show and managed(show):
                        show["enabled"] = True
                self.rows = grouped
                self.at = time.time()
                added = 0
                shows = st["shows"]
                for bgm, items in grouped.items():
                    if bgm in st.get("anibtIgnored", []) or any(
                        x.get("bgm") == bgm for x in shows.values()
                    ):
                        continue
                    title = (
                        converter.convert(items[0]["animeTitle"])
                        .strip()
                        .replace("/", "／")
                        .replace(chr(92), "＼")
                    )
                    try:
                        show = Show(
                            title=title,
                            bgm=bgm,
                            season=season_number(title),
                            automatic=True,
                            feeds=[{"url": ENDPOINT}],
                        )
                    except ValueError:
                        continue
                    if any(
                        x.get("kind") == "anime"
                        and (x["title"], x["season"]) == (title, show.season)
                        for x in shows.values()
                    ):
                        continue
                    shows[uuid4().hex] = show.model_dump()
                    added += 1
                self.status = dict(
                    connected=True,
                    at=self.at,
                    matched=len(grouped),
                    added=added,
                    skipped=len(releases) - sum(map(len, grouped.values())),
                )
                for key, show in shows.items():
                    if managed(show) and show.get("enabled"):
                        st["status"].setdefault(key, {})["at"] = 0
                engine.save()
                if not automatic:
                    engine.wake.set()
