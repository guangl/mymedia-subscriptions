"""Look up performers only on private catalogues. Never mix their IDs or images."""

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from time import monotonic
from unicodedata import normalize
from urllib.parse import quote, urlencode

import httpx

from ..video import av, library
from ..video.av import sources
from ..video.av.pages import Page
from ..video.model import release_day

_ID = r"[A-Za-z0-9_-]{1,64}"
_REF = re.compile(rf"(javdb|javbus):({_ID})")
_ORIGIN = {"javdb": "https://javdb.com", "javbus": "https://www.javbus.com"}
_PREFIX = {"javdb": "/actors/", "javbus": "/star/"}
_ERROR = "私密人物来源暂不可用或需验证"
_FAILURE = (sources.Unavailable, httpx.HTTPError, OSError, ValueError)
# Leave time for the gateway to return a complete response within 180 seconds.
_CATALOGUE_TIMEOUT = 165
_VOID = set(
    "area base br col embed hr img input link meta param source track wbr".split()
)
_UNRELATED = set(
    "related related-videos recommendation recommendations recommended suggestions "
    "comments comments-area comment-list comment-respond".split()
)
_FEMALE = {"actor-female", "icon-female", "fa-venus", "female"}
_MALE = {"actor-male", "icon-male", "fa-mars", "male"}
_MALE_LABELS = {"男優", "男优", "男性", "男", "♂"}


def _guard(kind, role):
    if kind != "av" or role != "actress" or not library.private_enabled():
        raise ValueError("未开启私密人物订阅")


def _name(value):
    if not isinstance(value, str) or len(value) > 96:
        return ""
    text = " ".join(normalize("NFKC", value).split())
    if not text.isprintable() or re.search(r"[<>/\\:?#&=]", text):
        return ""
    return text if any(c.isalpha() for c in text) else ""


@dataclass
class _Actor:
    identifier: str
    title: str | None
    classes: set = field(default_factory=set)
    parts: list[str] = field(default_factory=list)
    names: list[list[str]] = field(default_factory=list)


@dataclass
class _Box:
    depth: int
    actors: list[_Actor] = field(default_factory=list)
    classes: set = field(default_factory=set)


@dataclass
class _Scope:
    tag: str = ""
    skip: bool = False
    movies: bool = False
    actors: bool = False
    directory: bool = False
    box: _Box | None = None
    actor: _Actor | None = None
    strong: list[str] | None = None


class _Profiles(HTMLParser):
    """Only accept performer links, never arbitrary search text or artwork."""

    def __init__(self, html, site):
        super().__init__()
        self.site = site
        self.stack = [_Scope()]
        self.names = {}
        self._compact = {}
        self._directory = False
        self.identities = set()
        self.next_links = set()
        self.empty = False
        self.cards = set()
        self.feed(html)
        self.close()
        if not self._directory:
            self.names = self._compact

    def handle_starttag(self, tag, attrs):
        if len(self.stack) >= 128:
            raise sources.Unavailable
        attrs = dict(attrs)
        css = set((attrs.get("class") or "").split())
        classes = css | {attrs.get("id")}
        parent = self.stack[-1]
        node = _Scope(tag)
        aria_hidden = (attrs.get("aria-hidden") or "").strip().casefold() == "true"
        node.skip = bool(
            parent.skip
            or tag in {"script", "style", "template", "aside", "footer", "noscript"}
            or classes & _UNRELATED
            or classes & {"auth-body", "auth-view", "modal", "is-hidden"}
            or "hidden" in attrs
            or aria_hidden
        )
        if tag not in _VOID:
            self.stack.append(node)
        if node.skip:
            # Decorative icons often hide their glyph from screen readers.
            # Preserve gender evidence, never hidden links or display names.
            if aria_hidden and not parent.skip and tag in {"i", "span"}:
                icons = css & (_MALE | _FEMALE)
                if parent.actor:
                    parent.actor.classes.update(icons)
                if parent.box:
                    parent.box.classes.update(icons)
            return
        node.movies = (
            parent.movies
            or ("movie-list" if self.site == "javdb" else "waterfall") in classes
        )
        node.directory = self.site == "javdb" and "actors" in css
        node.actors = parent.actors or node.directory
        self._directory |= node.directory
        node.box = parent.box
        if parent.directory and {"box", "actor-box"} <= css:
            if node.box is not None:
                raise sources.Unavailable
            node.box = _Box(len(self.stack))
        if node.box is not None:
            node.box.classes.update(classes)
            if attrs.get("title") in _MALE_LABELS:
                node.box.classes.add("male")
        href = attrs.get("href") or ""
        rel = (attrs.get("rel") or "").split()
        if tag == "link" and "canonical" in rel:
            self.identities.add(href)
        if tag == "meta" and attrs.get("property") == "og:url":
            self.identities.add(attrs.get("content") or "")
        if (
            tag in {"link", "a"}
            and ("next" in rel or classes & {"next", "pagination-next"})
            and href
        ):
            self.next_links.add(href)
        if classes & {"empty-message", "alert-warning"}:
            self.empty = True
        node.actor, node.strong = parent.actor, parent.strong
        if tag == "a":
            if (
                node.movies
                and ("box" if self.site == "javdb" else "movie-box") in classes
            ):
                self.cards.add(href)
            path = href.removeprefix(_ORIGIN[self.site])
            match = re.fullmatch(
                _PREFIX[self.site] + rf"({_ID})/?(?:\?locale=zh)?", path
            )
            node.actor = _Actor(match[1], attrs.get("title")) if match else None
            node.strong = None
            if node.actor and node.box:
                node.box.actors.append(node.actor)
        if node.actor:
            node.actor.classes.update(classes)
            if tag == "img" and not node.actor.title:
                node.actor.title = attrs.get("title") or attrs.get("alt")
            if tag == "strong" and node.box:
                name = []
                node.actor.names.append(name)
                if parent.tag == "a" and len(self.stack) == node.box.depth + 2:
                    node.strong = name

    def handle_data(self, data):
        node = self.stack[-1]
        if node.box and data.strip() in _MALE_LABELS:
            node.box.classes.add("male")
        if node.actor:
            node.actor.parts.append(data)
            if node.strong is not None:
                node.strong.append(data)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            node = self.stack[i]
            if node.tag == tag:
                del self.stack[i:]
                if node.box and node.box is not self.stack[-1].box:
                    self._box(node.box)
                elif tag == "a" and node.actor and not node.actors:
                    actor = node.actor
                    name = _name("".join(actor.parts)) or _name(actor.title)
                    if actor.classes & _MALE:
                        self._record(self._compact, actor.identifier, "")
                    elif actor.classes & _FEMALE or (
                        self.site == "javbus" and "avatar-box" in actor.classes
                    ):
                        self._record(self._compact, actor.identifier, name)
                return

    def _box(self, box):
        # A directory card identifies a performer even if no gender icon is
        # shown. Only return the exact linked name, never infer a gender.
        keys = {actor.identifier for actor in box.actors}
        names = {_name("".join(parts)) for actor in box.actors for parts in actor.names}
        valid = len(keys) == len(names) == 1 and not box.classes & _MALE
        name = next(iter(names)) if valid else ""
        for key in keys:
            self._record(self.names, key, name)

    @staticmethod
    def _record(rows, key, name):
        if key not in rows and len(rows) >= 100:
            return
        if rows.setdefault(key, name) != name:
            rows[key] = ""


def _read(site, path, deadline):
    html = sources.read_html(_ORIGIN[site], path, deadline)
    if not html:
        raise sources.Unavailable
    return _Profiles(html, site), html


def search(kind, role, q):
    _guard(kind, role)
    query = _name(q)
    if not query:
        raise ValueError("请输入有效的女优姓名")
    paths = {
        "javdb": "/search?" + urlencode(dict(q=query, f="actor", locale="zh")),
        "javbus": "/search/" + quote(query, safe=""),
    }
    deadline = monotonic() + 20
    empty = False
    for site, path in paths.items():
        try:
            page, _ = _read(site, path, deadline)
        except _FAILURE:
            continue
        empty |= page.empty
        rows = [
            dict(ref=site + ":" + key, name=name, hint="")
            for key, name in page.names.items()
            if name and query.casefold() == name.casefold()
        ]
        if rows:
            return rows[:30]
    if empty:
        return []
    raise ValueError(_ERROR)


def _codes(html, site, cards, links):
    # Reuse the number parser from individual subscriptions. Reject conflicting
    # identifiers for the same detail URL. Bind dates to that exact card only.
    bus = site == "javbus"
    page = Page(html, bus=bus)
    entries = {}
    dates = {}
    pattern = rf"/({_ID})/?" if bus else rf"/v/({_ID})/?(?:[?#].*)?"
    for text, href in page.cards:
        if href not in cards:
            continue
        path = href.removeprefix(_ORIGIN[site])
        if not (match := re.fullmatch(pattern, path)):
            continue
        try:
            code = av.normalize(text)
            if bus and av.normalize(match[1]) != code:
                continue
        except ValueError:
            continue
        if day := release_day(page.card_dates.get(href)):
            dates[code] = day
        if entries.setdefault(match[1], code) != code:
            entries[match[1]] = ""
    if not bus:
        links.update({code: key for key, code in entries.items() if code})
    return {code: dates.get(code) for code in entries.values() if code}


def _path(site, profile, page):
    if site == "javbus":
        return profile if page == 1 else f"{profile}/{page}"
    return profile + ("?locale=zh" if page == 1 else f"?page={page}&locale=zh")


def _check_progress(visited, codes):
    # Some sources repeat a page even though the next URL keeps advancing.
    signature = frozenset(codes)
    if signature in visited:
        raise sources.Unavailable
    visited.add(signature)


def credits(kind, role, ref):
    _guard(kind, role)
    if not isinstance(ref, str) or not (match := _REF.fullmatch(ref)):
        raise ValueError("无效的私密人物编号")
    site, key = match.groups()
    profile = _PREFIX[site] + key
    visited = set()
    rows = {}
    links = {}
    try:
        deadline = monotonic() + _CATALOGUE_TIMEOUT
        number = 0
        while True:
            number += 1
            path = _path(site, profile, number)
            page, html = _read(site, path, deadline)
            # No redirects are allowed. An actor catalogue must identify itself
            # as this profile on every page, including its pagination links.
            owners = {
                url.removeprefix(_ORIGIN[site]).split("?")[0].rstrip("/")
                for url in page.identities
            }
            if (
                not page.cards
                or not owners
                or not owners <= {profile, path.split("?")[0]}
            ):
                raise sources.Unavailable
            codes = _codes(html, site, page.cards, links)
            if not codes:
                raise sources.Unavailable
            for code, day in codes.items():
                row = rows.setdefault(
                    code, dict(kind="av", ref="av:" + code, title=code)
                )
                if day:
                    row.setdefault("releaseDate", day)
            if not page.next_links:
                break
            _check_progress(visited, codes)
            target = _path(site, profile, number + 1)
            # Reconstruct the URL, never request any href from the page.
            allowed = {target}
            if site == "javdb":
                for query in (
                    f"?page={number + 1}",
                    f"?locale=zh&page={number + 1}",
                    f"?page={number + 1}&locale=zh",
                ):
                    allowed.update({query, profile + query})
            if any(
                url.removeprefix(_ORIGIN[site]) not in allowed
                for url in page.next_links
            ):
                raise sources.Unavailable
    except _FAILURE:
        raise ValueError(_ERROR) from None
    sources.remember_details(links)
    return list(rows.values())
