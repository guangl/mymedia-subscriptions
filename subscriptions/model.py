import time
from collections import defaultdict
from email.utils import parsedate_to_datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4

import regex as re
from defusedxml.ElementTree import fromstring
from pydantic import BaseModel, Field, field_validator, model_validator

from .torrents import torrent_url

SECONDARY = "有更优版本"
VIDEO = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".webm"}
SUB = {".ass", ".srt", ".ssa", ".vtt", ".sup"}
DEFAULT_EXCLUDE = ["720[Pp]", r"\d-\d", "合集", "特别篇", "1280x720", "1920x720"]


SUBTITLE_LABELS = frozenset(
    "chs cht 简 繁 簡 日 内封 内嵌 外挂 中文 中字 简中 繁中 简体 繁体 双语 中文字幕".split()
)


def all_groups(url):
    """Keep the subject and other feed options, including standby subjects."""
    parts = urlsplit(url)
    if parts.hostname != "anibt.net" or parts.path != "/rss/anime.xml":
        return url
    query = parse_qsl(parts.query, keep_blank_values=True)
    if not any(k == "bgmId" and v.isdecimal() for k, v in query):
        return url
    kept = [(k, v) for k, v in query if k.casefold() not in {"groupslug", "groupid"}]
    if len(kept) == len(query):
        return url
    return parts._replace(query=urlencode(kept)).geturl()


class Source(BaseModel):
    url: str
    offset: int = 0

    @field_validator("url")
    @classmethod
    def check(cls, v):
        u = urlsplit(v)
        if u.scheme != "https" or not u.hostname or u.username or u.password:
            raise ValueError("请填写 HTTPS RSS 地址")
        return all_groups(v)


class MediaKind(StrEnum):
    ANIME = "anime"
    MOVIE = "movie"
    SERIES = "series"
    AV = "av"
    NOVEL = "novel"
    COMIC = "comic"
    MUSIC = "music"


class Subscription(BaseModel):
    image: str = ""
    updated: float = 0
    kind: MediaKind
    title: str = Field(min_length=1, max_length=200)
    enabled: bool = True
    notify: bool = True


class Show(Subscription):
    kind: Literal["anime"] = "anime"
    originalTitle: str = ""
    automatic: bool = False
    season: int = Field(default=1, ge=1, le=999)
    feeds: list[Source] = Field(min_length=1, max_length=10)
    bgm: int = 0
    day: int = Field(default=0, ge=0, le=7)
    total: int = Field(default=0, ge=0, le=5000)
    start: int = Field(default=1, ge=1, le=5000)
    end: int = Field(default=0, ge=0, le=5000)
    skip: list[int] = []
    include: list[str] = []
    exclude: list[str] = DEFAULT_EXCLUDE
    prefer: list[str] = ["CHS|简", "内封", "HEVC|265", "MKV"]
    upgrade: bool = False
    renew: bool = False
    wait: int = Field(default=0, ge=0, le=720)
    limit: int = Field(default=0, ge=0)
    locked: list[int] = []
    groups: list[str] = []
    ceiling: int = Field(default=0, ge=0, le=4320)
    corrections: dict[str, int] = {}

    @model_validator(mode="after")
    def validate_show(self):
        if (
            self.title.startswith(".")
            or self.title.strip() != self.title
            or any(c in self.title for c in "/\\\0\n\r")
        ):
            raise ValueError("无效目录名")
        for p in self.include + self.exclude + self.prefer:
            try:
                re.compile(pattern(p)[1])
            except re.error as e:
                raise ValueError(str(e)) from e
        return self

    @property
    def name(self):
        return (
            re.sub(r"\s*(?:\(\d{4}\)|\[tmdbid=\d+\])", "", self.title).strip()
            or self.title
        )

    def target(self, n):
        tag = f" [bangumiid={self.bgm}]" if self.automatic and self.bgm > 0 else ""
        return f"{self.name} S{self.season:02}E{n:02}{tag}"


def pattern(p):
    m = re.fullmatch(r"\{\{(.+?)\}\}:(.*)", p)
    return m.groups() if m else ("", p)


def migrate(rows, exclude=None):
    result = {}
    for x in rows:
        if "feeds" in x:
            show = Show.model_validate(x)
        else:
            bgm = re.search(r"/subject/(\d+)", x.get("bgmUrl") or "")
            show = Show(
                title=x["title"],
                image=x.get("image") or "",
                updated=(x.get("lastDownloadTime") or 0) / 1000,
                season=x["season"],
                bgm=int(bgm[1]) if bgm else 0,
                day=dict(zip(["星期" + s for s in "一二三四五六日"], range(1, 8))).get(
                    x.get("weekLabel"), 0
                ),
                feeds=[
                    Source(url=y["url"], offset=y.get("offset", 0))
                    for y in [x] + x.get("standbyRssList", [])
                ],
                enabled=x["enable"],
                notify=x.get("message", True),
                skip=x.get("notDownload", []),
                total=x.get("totalEpisodeNumber", 0),
                start=(
                    x.get("currentEpisodeNumber", 0) + 1 if x.get("downloadNew") else 1
                ),
                include=x.get("match", []),
                exclude=list(
                    dict.fromkeys(
                        x.get("exclude", [])
                        + (
                            (DEFAULT_EXCLUDE if exclude is None else exclude)
                            if x.get("globalExclude")
                            else []
                        )
                    )
                ),
            )
        key = (show.title, show.season)
        if key in result:
            raise ValueError(f"重复订阅 {key}")
        result[key] = show.model_dump()
    return {uuid4().hex: v for v in result.values()}


def episode(title):
    for p in (
        r"(?i)S\d+E(\d+)",
        r"第\s*(\d+)\s*[话話集]",
        r"(?i)(?:\[|【| - |\bEP\s*)(\d{1,4})(?:v\d+)?(?=\s|\]|】|$)",
    ):
        m = re.search(p, title)
        if m and int(m[1]) not in (720, 1080, 2160):
            return int(m[1])
    return 0


def parse(xml, *, personal=False):
    root = fromstring(xml)
    if root.find("channel") is None:
        raise ValueError("需要 RSS 2.0")
    for item in root.findall("./channel/item")[:500]:
        fields = {e.tag.split("}")[-1]: e.text or "" for e in item}
        title = fields.get("title", "")[:512]
        url = fields.get("torrentUrl") or item.findtext("magnetURI") or ""
        rid = fields.get("releaseId", "")
        if re.fullmatch(r"o?rel_[a-zA-Z0-9_-]{1,175}", rid) and any(
            e.tag == "{https://anibt.net/xmlns/rss/1.0/}releaseId" for e in item
        ):
            url = torrent_url(rid)
        if not url and (e := item.find("enclosure")) is not None:
            url = e.get("url", "")
        if not url:
            url = fields.get("link", "")
        ep = fields.get("episode", "")
        try:
            published = parsedate_to_datetime(fields.get("pubDate", "")).timestamp()
        except (ValueError, TypeError, OverflowError):
            published = 0
        yield dict(
            **(
                {
                    "bgm": int(fields["bgmId"])
                    if re.fullmatch(r"[1-9][0-9]{0,7}", fields.get("bgmId", ""))
                    and fields.get("type", "anime") == "anime"
                    else 0,
                    "animeTitle": fields.get("animeTitle", ""),
                }
                if personal
                else {}
            ),
            published=published,
            title=title,
            url=url,
            group=fields.get("groupName", ""),
            subtitle=fields.get("subtitle", ""),
            resolution=fields.get("resolution", ""),
            size=int(fields.get("fileSize") or 0),
            ep=int(ep) if ep.isdigit() else (0 if ep else episode(title)),
            version=fields.get("version", ""),
        )


def decide(show, r, index, have, busy, old):
    title = r["title"]
    n = show.corrections.get(title, r["ep"] + show.feeds[index].offset)
    r.update(n=n, index=index, score=0)
    if (
        (not r["ep"] and title not in show.corrections)
        or n < 1
        or re.search(
            r"(?i)\b(?:OVA|OAD|SP|NCOP|NCED)\b|剧场版|总集篇|\d+\.5\b|\d+\s*[-~]\s*\d+\]",
            title,
        )
    ):
        return "待确认集数或特别篇"
    if n < show.start or n in show.skip or n > (show.end or show.total or 5000):
        return "超出范围或已忽略"
    if show.automatic:
        if re.search(r"(?i)(?:480|540|720|900)p\b", title) or not re.search(
            r"(?i)(?:1080p?|2160p?|4K)\b", r.get("resolution") or title
        ):
            return "等待高清单集"
        if re.search(
            r"(?i)合集|全集|合辑|\b(?:batch|pack)\b|\d+[-~～]\d+\b|[\[【]\d+\s*[-~～]\s*\d+",
            title,
        ):
            return "排除合集"
    if n in busy:
        return "已有下载任务"
    if n in have and (not show.upgrade or n in show.locked):
        return "已入库"
    if not (
        r["url"].startswith("magnet:?xt=urn:bt")
        or (r["url"].startswith("https://") and ".torrent" in r["url"])
    ):
        return "缺少种子链接"
    if show.limit and r["size"] > show.limit * 1048576:
        return "超过大小限制"

    def match(p):
        return bool(re.search(p, title, timeout=0.05))

    subtitle_bonus = 0
    for rules, want in [(show.exclude, False), (show.include, True)]:
        for rule in rules:
            group, p = pattern(rule)
            if group:
                # Imported group-specific codecs and subtitle labels are hints.
                # Apply resolution requirements equally to every release.
                if p in ("1080[Pp]", "1080[Pp]|1920x1080", "1920x1080"):
                    p = r"(?i)1080p|1920x1080"
                else:
                    subtitle_bonus += 1000 * int(match(p) == want)
                    continue
            # Preserve imported rules on disk. Only standalone subtitle labels
            # become preferences, never reinterpret arbitrary release regexes.
            if want and SUBTITLE_LABELS.issuperset(p.casefold().split("|")):
                subtitle_bonus += 1000 * int(match(p))
                continue
            if match(p) != want:
                return ("缺少 " if want else "排除 ") + p
    rank = next(
        (
            len(show.groups) - i
            for i, g in enumerate(show.groups)
            if g.casefold() == r["group"].casefold()
            or ("[" + g + "]").casefold() in title.casefold()
        ),
        0,
    )
    if n in have and old and show.ceiling and old["score"] // 1000000 >= show.ceiling:
        return "已达目标质量"
    v = re.search(r"(?i)v(\d+)\b", r["version"] or title)
    height = next((x for x in (2160, 1080, 720) if str(x) in title), 0)
    r["score"] = (
        height * 1000000
        + int(match("(?i)BDRip|BluRay")) * 100000
        + (10 - index) * 1000
        + min(rank, 50) * 1000
        + subtitle_bonus
        + sum(100 - i for i, p in enumerate(show.prefer[:99]) if match(p)) * 10
        + (int(v[1]) if v else 1)
    )
    if show.automatic:
        # Subtitles affect preference only. The library can fill missing tracks.
        raw = r.get("subtitle", "").upper() == "NONE" or match(
            r"(?i)\b(?:raw|no[ ._-]?subs?)\b|无字幕|無字幕|生肉"
        )
        language = 0
        if not raw:
            if match(r"(?i)简|簡|CHS|zh[-_ ]?(?:cn|hans)|\bGB\b"):
                language = 3
            elif match(r"(?i)繁|双语|雙語|中文|中字|CHT|zh[-_ ]?(?:tw|hant)|BIG5"):
                language = 2
            elif r.get("subtitle") or match(r"(?i)\b(?:EN|ENG|JA|JPN)\b|内封|外挂"):
                language = 1
        r["score"] = (
            language * 2 + int("1080" in title + r.get("resolution", ""))
        ) * 10**10 + r["score"]
    if n in have:
        if not old:
            return "旧版本质量未知，保留"
        if r["score"] <= old["score"] or old["url"] == r["url"]:
            return "未达到升级条件"
    return ""


def normalized_episodes(rows):
    # Multiple releases of one episode count only once. Require three distinct
    # weekly matches before joining continuous and season numbering.
    votes = defaultdict(lambda: defaultdict(set))
    dated = [r for r in rows if r.get("published") and r["ep"] and r.get("group")]
    for high in dated:
        for low in dated:
            delta = high["ep"] - low["ep"]
            if delta < 6 or high["group"] == low["group"]:
                continue
            if abs(high["published"] - low["published"]) <= 36 * 3600:
                votes[high["group"]][delta].add(low["ep"])
    offsets = {}
    for group, choices in votes.items():
        valid = [d for d, episodes in choices.items() if len(episodes) >= 3]
        if len(valid) == 1:
            offsets[group] = valid[0]
    for row in rows:
        delta = offsets.get(row["group"], 0)
        yield {**row, "ep": row["ep"] - delta} if delta and row["ep"] > delta else row


def select(show, feeds, have, busy, history, seen, now=None):
    now = now or time.time()
    results = []
    winners = {}
    for i, rows in enumerate(feeds):
        for row in (
            normalized_episodes(rows)
            if show.automatic and not show.feeds[i].offset
            else rows
        ):
            r = row.copy()
            r["reason"] = decide(
                show,
                r,
                i,
                have,
                busy,
                history.get(
                    str(
                        show.corrections.get(
                            row["title"], row["ep"] + show.feeds[i].offset
                        )
                    )
                ),
            )
            results.append(r)
            if r["reason"]:
                continue
            n = r["n"]
            if i and now - seen.setdefault(str(n), now) < show.wait * 3600:
                r["reason"] = "等待首选来源"
                continue
            if n not in winners or (
                winners[n]["score"],
                winners[n].get("seeders", 0),
            ) < (r["score"], r.get("seeders", 0)):
                if n in winners:
                    winners[n]["reason"] = SECONDARY
                winners[n] = r
            else:
                r["reason"] = SECONDARY
    return results, winners


def inventory(folder: Path, season, names=None):
    found = {}
    if names is not None or folder.exists():
        for path in map(Path, names) if names is not None else folder.iterdir():
            m = re.search(r"(?i)S0*(\d+)E(\d+)", path.stem)
            if (
                path.suffix.lower() in VIDEO
                and (names is not None or (path.is_file() and path.stat().st_size))
                and m
                and int(m[1]) == season
            ):
                found.setdefault(int(m[2]), []).append(path)
    return found


def season_number(title):
    match = re.search(
        r"(?i)第\s*([一二三四五六七八九十]|\d{1,2})\s*季|\bSeason\s+(\d{1,2})\b", title
    )
    if not match:
        return 1
    value = match[1] or match[2]
    return (
        max(1, int(value))
        if value.isdecimal()
        else "零一二三四五六七八九十".index(value)
    )
