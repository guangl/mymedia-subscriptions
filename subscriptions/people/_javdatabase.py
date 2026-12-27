"""Read a user-selected public profile, never a free-form URL or a name search."""

import re
from dataclasses import dataclass, field
from hashlib import sha256
from html.parser import HTMLParser
from time import monotonic

from ..video import av
from ..video.av import sources
from . import private

SLUG = r"(?=[a-z0-9-]{1,64}$)[a-z0-9]+(?:-[a-z0-9]+)*"
_PREFIX = "javdatabase:"
_PROFILE = re.compile(r"https://www\.javdatabase\.com/idols/([a-z0-9-]{1,64})/?")
_MOVIE = re.compile(r"(?:https://www\.javdatabase\.com)?/movies/([a-zA-Z0-9_-]{1,64})/")
_SKIP = {"aside", "form", "script", "style", "template", "footer", "noscript"}
_UNRELATED = {
    "comments",
    "comments-area",
    "comment-list",
    "comment-respond",
    "related",
    "related-videos",
    "related-movies",
    "recommendations",
    "recommended",
    "suggestions",
    "d-none",
}


def profile_slug(query):
    match = _PROFILE.fullmatch(query)
    if match and re.fullmatch(SLUG, match[1]):
        return match[1]
    return None


def _path(slug, page):
    return f"/idols/{slug}/" + (f"?ipage={page}" if page > 1 else "")


@dataclass
class _Element:
    tag: str
    classes: set[str]
    skip: bool
    key: str = ""
    href: str = ""
    text: list[str] = field(default_factory=list)


class _Profile(HTMLParser):
    """Limit credits to the code links in the filmography, excluding comments."""

    def __init__(self, html):
        super().__init__()
        self.stack = []
        self.names = set()
        self.native = set()
        self.canonical = set()
        self.links = set()
        self.codes = {}
        self.native_label = False
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if len(self.stack) >= 128:
            raise sources.Unavailable
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        href = attrs.get("href") or ""
        if (
            tag == "link"
            and "canonical" in (attrs.get("rel") or "").split()
            and all(e.tag in ("html", "head") and not e.skip for e in self.stack)
        ):
            self.canonical.add(href)
        self.native_label = False
        if tag in private._VOID:
            return
        inside = any(e.tag == "main" for e in self.stack)
        section = inside and any("entry-content" in e.classes for e in self.stack)
        skipped = bool(
            (self.stack and self.stack[-1].skip)
            or tag in _SKIP
            or attrs.get("aria-hidden") == "true"
            or "hidden" in attrs
            or attrs.get("id") in _UNRELATED
            or classes & _UNRELATED
        )
        # Page navigation is separate from the filmography. Consume only the
        # presence of our reconstructed next page, never follow scraped links.
        if (
            section
            and not skipped
            and tag == "a"
            and "page-link" in classes
            and any("pagination" in e.classes for e in self.stack)
        ):
            self.links.add(href)
        el = _Element(tag, classes, skipped, href=href)
        if section and not skipped and not any(e.tag == "nav" for e in self.stack):
            if tag == "h1" and "idol-name" in classes:
                el.key = "name"
            elif tag == "b" and self.stack[-1].tag == "p":
                el.key = "label"
            elif (
                tag == "a"
                and "cut-text" in classes
                and self.stack[-1].tag == "p"
                and "pcard" in self.stack[-1].classes
                and any("facetwp-template" in e.classes for e in self.stack)
                and any("card" in e.classes for e in self.stack)
            ):
                el.key = "code"
        self.stack.append(el)

    def handle_data(self, text):
        if not self.stack or self.stack[-1].skip or not text.strip():
            return
        if self.native_label:
            self.native.add(private._name(text))
            self.native_label = False
        if self.stack[-1].key:
            self.stack[-1].text.append(text)

    def handle_endtag(self, tag):
        self.native_label = False
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i].tag == tag:
                el = self.stack[i]
                del self.stack[i:]
                break
        else:
            return
        text = "".join(el.text).strip()
        if el.key == "name":
            self.names.add(private._name(text.removesuffix(" - JAV Profile")))
        elif el.key == "label":
            self.native_label = text == "JP:"
        elif el.key == "code" and (match := _MOVIE.fullmatch(el.href)):
            try:
                code = av.normalize(text)
                linked = av.normalize(match[1])
            except ValueError:
                return
            if linked != code:
                raise sources.Unavailable
            self.codes[code] = None


def _read(slug, page, deadline):
    path = _path(slug, page)
    origin = sources._JAVDATABASE
    # Normal public pages have a separate comment form. Do not submit it or
    # read its contents. A login, redirect, interstitial or partial list is not
    # a usable profile even when the server responds with HTTP 200.
    html = sources._fetch(origin, path, deadline)
    if not html or re.search(
        r"<title[^>]*>\s*(Just a moment|Sign in|Log ?in|Verify)\b|/cdn-cgi/challenge-platform/(?!scripts/jsd/main\.js)|id=['\"]challenge-form",
        html,
        re.I,
    ):
        raise sources.Unavailable
    data = _Profile(html)
    if (
        data.canonical != {origin + path}
        or len(data.names) != 1
        or "" in data.names
        or len(data.native) > 1
        or "" in data.native
        or not data.codes
    ):
        raise sources.Unavailable
    return data


def search(kind, role, slug):
    private._guard(kind, role)
    if not re.fullmatch(SLUG, slug):
        raise ValueError(private._ERROR)
    try:
        data = _read(slug, 1, monotonic() + 15)
    except private._FAILURE:
        raise ValueError(private._ERROR) from None
    name = next(iter(data.names))
    native = next(iter(data.native), name)
    return [dict(ref=_PREFIX + slug, name=native, hint=f"JavDatabase · {name}")]


def _alias(name):
    return sha256(private._name(name).casefold().encode()).hexdigest()


def verify(aliases, name, previous=None):
    # Existing rules only know the chosen display name. Once verified, also
    # pin both names so a reused URL cannot silently switch performers.
    if _alias(name) not in aliases or previous is not None and previous != aliases:
        raise ValueError(private._ERROR)


def credits(kind, role, ref, *, with_identity=False):
    private._guard(kind, role)
    slug = ref.removeprefix(_PREFIX)
    if not ref.startswith(_PREFIX) or not re.fullmatch(SLUG, slug):
        raise ValueError(private._ERROR)
    deadline = monotonic() + 25
    codes = {}
    owner = None
    try:
        for n in range(1, private._PAGES + 1):
            data = _read(slug, n, deadline)
            if owner and owner != (data.names, data.native):
                raise sources.Unavailable
            owner = (data.names, data.native)
            codes.update(data.codes)
            target = _path(slug, n + 1)
            if len(codes) >= private._MAX_TITLES or not data.links.intersection(
                {target, sources._JAVDATABASE + target}
            ):
                break
    except private._FAILURE:
        raise ValueError(private._ERROR) from None
    works = [
        dict(kind="av", ref="av:" + code, title=code)
        for code in list(codes)[: private._MAX_TITLES]
    ]
    if with_identity:
        names, native = owner
        return works, sorted({_alias(name) for name in names | native})
    return works
