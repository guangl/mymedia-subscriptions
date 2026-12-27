"""Stable identities and safe filenames for non-anime video subscriptions."""

import re
from datetime import date, datetime, timedelta, timezone
from typing import Literal
from unicodedata import normalize

from pydantic import Field, PrivateAttr, model_validator

from ..model import Show, Subscription
from . import av

KINDS = ("movie", "series", "av")
SOURCES = {
    "tmdb": "TMDB",
    "tvmaze": "TVmaze",
    "wikidata": "Wikidata",
    "av": "JavDB / JavBus",
}
IMAGE = re.compile(
    r"https://(?:image\.tmdb\.org/t/p/w342/[\w-]+|static\.tvmaze\.com/uploads/images/medium_portrait/\d+/\d+)\.(?:jpg|png|webp)",
    re.ASCII,
)


def filename(title):
    clean = re.sub(r'[\x00-\x1f/\\:?*"<>|\x7f]', " ", normalize("NFKC", title))
    clean = " ".join(clean.split()).strip(". ")
    if not clean or len(clean.encode()) > 186:
        raise ValueError("无效或过长的作品目录名")
    return clean


def release_day(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value
    ):
        return ""
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return ""


def upcoming(value):
    # Japanese catalogues publish calendar days with no time or offset.
    return (
        release_day(value)
        > datetime.now(timezone(timedelta(hours=9))).date().isoformat()
    )


class Video(Subscription):
    # Never set from client input or serialized as a subscription edit.
    _english: str = PrivateAttr(default="")
    kind: Literal["movie", "series", "av"]
    ref: str = Field(max_length=90)
    releaseDate: str = Field(default="", exclude_if=lambda value: not value)
    originalTitle: str = Field(default="", max_length=300)
    source: str = ""
    year: int = Field(default=0, ge=0, le=9999)
    season: int = Field(default=1, ge=1, le=999)
    total: int = Field(default=0, ge=0, le=5000)
    skip: list[int] = Field(default_factory=list, max_length=5000)
    # Legacy clients decode these as mandatory even outside the anime calendar.
    bgm: Literal[0] = 0
    day: Literal[0] = 0

    @model_validator(mode="after")
    def validate_identity(self):
        self.releaseDate = release_day(self.releaseDate) if self.kind == "av" else ""
        if self.kind == "av":
            code = av.normalize(self.title)
            if self.ref != "av:" + code:
                raise ValueError("番号不一致")
            self.title = code
            self.image = self.originalTitle = ""
            self.year = 0
            self.notify = False
        else:
            other = "wikidata:Q" if self.kind == "movie" else "tvmaze:"
            if not re.fullmatch(rf"(tmdb:|{other})[1-9][0-9]{{0,11}}", self.ref):
                raise ValueError("缺少作品编号")
            self.title = self.title.strip()
            filename(self.title)
            if self.year and not 1870 <= self.year <= 2199:
                raise ValueError("无效的年份")
            if not IMAGE.fullmatch(self.image):
                self.image = ""
        self.source = SOURCES[self.ref.split(":")[0]]
        if self.kind != "series":
            self.season = self.total = 1
        if any(not 1 <= n <= 5000 for n in self.skip):
            raise ValueError("无效的忽略集数")
        return self

    @property
    def name(self):
        return filename(self.title) + (f" ({self.year})" if self.year else "")

    @property
    def marker(self):
        return f" [tmdbid={self.ref[5:]}]" if self.ref.startswith("tmdb:") else ""

    def target(self, n):
        suffix = f" S{self.season:02}E{n:02}" if self.kind == "series" else ""
        return self.name + suffix + self.marker


def parse_show(row):
    return Video(**row) if row.get("kind") in KINDS else Show(**row)


def video_input(row, *, backup=False):
    # A new search result cannot inject skipped episodes, updater state or a feed.
    fields = {
        "releaseDate",
        "kind",
        "ref",
        "title",
        "originalTitle",
        "image",
        "year",
        "season",
    }
    if backup:
        fields.update(("enabled", "skip", "notify", "updated", "total"))
    try:
        return Video.model_validate({k: v for k, v in row.items() if k in fields})
    except ValueError:
        raise ValueError("无效的影视订阅，请重新搜索") from None
