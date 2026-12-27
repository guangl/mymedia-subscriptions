"""Read public result pages for one exact code, without credentials or redirects."""

import json
import os
import re
from array import array
from contextlib import closing
from hashlib import sha256
from html.parser import HTMLParser
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from time import monotonic
from urllib.parse import urlencode

import httpx

from ... import torrent_identity
from . import candidates
from .identity import normalize
from .pages import Page

_DB = "https://javdb.com"
_BUS = "https://www.javbus.com"
_JAVDATABASE = "https://www.javdatabase.com"
_CSV = "https://torrents-csv.com"
_BAY = "https://apibay.org"
_KNABEN = "https://api.knaben.org"
_TOKYO = "https://www.tokyotosho.info"
_INDEXES = (_CSV, _BAY, _KNABEN, _TOKYO)
_links = {}
_link_file = None
_links_lock = Lock()
_DEFAULT = "javdb-javbus"
_LABELS = {
    _DEFAULT: "JavDB / JavBus",
    "torrents-csv": "Torrents.csv",
    "multi": "JavDB / JavBus / Torrents.csv / APIBay / Knaben / Tokyo Toshokan",
}
BAY_ERROR = "APIBay 暂不可用"
KNABEN_ERROR = "Knaben 暂不可用"
TOKYO_ERROR = "Tokyo Toshokan 暂不可用"
_preference = "multi"
CONFIG_ERROR = "私密订阅来源配置无效，请检查 AV_SOURCE"
INDEX_ERROR = "私密订阅的 Torrents.csv 暂不可用"
_LIMIT = 2 * 1024 * 1024
# Client logs URLs at INFO level. The transport pools connections but neither
# logs request URLs nor follows redirects, carries cookies or reads proxies.
_transport = httpx.HTTPTransport(
    trust_env=False, limits=httpx.Limits(max_connections=3)
)
_retry_at: dict[str, float] = {}
_DB_DETAIL = re.compile(r"(?:https://javdb\.com)?(/v/[a-zA-Z0-9_-]{1,64})/?(?:[?#].*)?")
_BUS_DETAIL = re.compile(r"(?:https://www\.javbus\.com)?/([a-zA-Z0-9_-]{1,64})/?")
_DB_ACTORS = re.compile(
    r"/(?:search\?q=[^&?#]+&f=actor&locale=zh|actors/[A-Za-z0-9_-]{1,64}\?(?:page=[1-9][0-9]*&)?locale=zh)"
)
_GATE = re.compile(
    r"<title>\s*(?:Just a moment|Sign in|Log ?in|登录|登入|Rate limit)|"
    r"Too many requests|人机验证|人機驗證|请求过于频繁|請求過於頻繁|"
    r"/cdn-cgi/challenge-platform/|请先登录|請先登入|"
    r"""id=['"]challenge-form|_cf_chl_opt|cf-turnstile|g-recaptcha|h-captcha""",
    re.I,
)
_BLOCKED = re.compile(
    _GATE.pattern + r"|验证码|驗證碼|"
    r"""<input\b[^>]{0,400}\btype\s*=\s*['"]?password\b""",
    re.I,
)


class Unavailable(Exception):
    pass


class AccessRequired(Unavailable):
    pass


ACCESS_ERRORS = {"JavDB": "JavDB 要求登录或验证", "JavBus": "JavBus 要求登录或验证"}


class _InactiveAuth(HTMLParser):
    """Drop only complete, dormant login controls from public actor pages."""

    def __init__(self, html, actors):
        self.actors = actors
        super().__init__()
        self.html = html
        self.lines = array("I", [0])
        self.lines.extend(m.end() for m in re.finditer("\n", html))
        self.stack = []
        self.parts = []
        self.last = 0
        self.feed(html)
        self.close()
        self.parts.append(html[self.last :])

    def _offset(self):
        line, column = self.getpos()
        return self.lines[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if tag not in {"div", "section", "form", "dialog"}:
            return
        if len(self.stack) >= 128:
            raise Unavailable
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        modal = self.stack[-1][1] if self.stack else None
        visible = (
            bool(classes & {"is-active", "show", "is-visible"})
            or attrs.get("aria-hidden") == "false"
            or "open" in attrs
            or bool(attrs.get("style"))
        )
        if "modal" in classes:
            modal = not visible
        start = None
        if (
            {"modal", "auth-modal"} <= classes
            and attrs.get("id") == "auth-modal"
            and modal
        ):
            start = self._offset()
        elif (
            self.actors
            and classes & {"auth-body", "auth-view"}
            and modal is not False
            and not visible
        ):
            if modal or "is-hidden" in classes:
                start = self._offset()
        self.stack.append((tag, modal, start))

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1][0] != tag:
            return
        _, _, start = self.stack.pop()
        if start is not None and not any(s is not None for _, _, s in self.stack):
            self.parts.append(self.html[self.last : start])
            self.last = self.html.index(">", self._offset()) + 1


def configurable():
    return os.getenv("AV_SOURCE") == "multi" and bool(os.getenv("AV_LIBRARY"))


def configure(value):
    global _preference
    if not configurable() or not isinstance(value, str) or value not in _LABELS:
        raise ValueError(CONFIG_ERROR)
    _preference = value


def mode():
    return _preference if configurable() else os.getenv("AV_SOURCE", _DEFAULT)


def load_details(path):
    """Called under the service's single-writer lock. A damaged cache is disposable."""
    global _link_file
    with _links_lock:
        _link_file = path
        _links.clear()
        try:
            if path.is_symlink() or path.stat().st_size > 160_000:
                return
            rows = json.loads(path.read_bytes())
        except (OSError, ValueError, RecursionError):
            return
        if isinstance(rows, dict):
            for digest, key in list(rows.items())[-1024:]:
                if (
                    re.fullmatch("[a-f0-9]{64}", digest)
                    and isinstance(key, str)
                    and re.fullmatch("[a-zA-Z0-9_-]{1,64}", key)
                ):
                    _links[digest] = key


def remember_details(links):
    # Keep only hashed catalogue numbers and opaque IDs. Always recheck the detail.
    with _links_lock:
        changed = False
        for code, key in links.items():
            if code and re.fullmatch("[a-zA-Z0-9_-]{1,64}", key):
                digest = sha256(code.encode()).hexdigest()
                if _links.get(digest) != key:
                    _links.pop(digest, None)
                    _links[digest] = key
                    changed = True
        while len(_links) > 1024:
            _links.pop(next(iter(_links)))
        if changed and _link_file is not None:
            with NamedTemporaryFile(dir=_link_file.parent, delete=False) as f:
                try:
                    f.write(json.dumps(_links).encode())
                    f.flush()
                    os.fsync(f.fileno())
                    os.replace(f.name, _link_file)
                finally:
                    Path(f.name).unlink(missing_ok=True)


def label():
    return _LABELS.get(mode(), CONFIG_ERROR)


def uses_index():
    return mode() in ("torrents-csv", "multi")


def _redact_trace(event, info):
    # httpcore DEBUG traces can include a Location header echoing the query.
    # Redact only this request's diagnostic payload, never live request kwargs.
    if event.endswith((".complete", ".failed")):
        info.clear()


def _fetch(origin, path, deadline, referer=None):
    # Only locally constructed paths, including the opaque ID from _DB_DETAIL.
    if (
        origin not in (_DB, _BUS, _JAVDATABASE, *_INDEXES)
        or not path.startswith("/")
        or path.startswith("//")
        or "\\" in path
    ):
        raise Unavailable
    now = monotonic()
    if deadline <= now or now < _retry_at.get(origin, 0):
        raise Unavailable
    headers = {
        "User-Agent": "MediaSubscriptions/0.1",
        "Accept": "application/json" if origin in _INDEXES else "text/html",
        "Accept-Encoding": "identity",
    }
    if origin == _TOKYO:
        headers["Accept"] = "application/rss+xml"
    if referer:
        headers["Referer"] = referer
    timeout = httpx.Timeout(min(8, deadline - now), connect=min(4, deadline - now))
    request = httpx.Request(
        "GET",
        origin + path,
        headers=headers,
        extensions={"timeout": timeout.as_dict(), "trace": _redact_trace},
    )
    with closing(_transport.handle_request(request)) as response:
        if response.status_code == 404 and origin not in _INDEXES:
            return None
        if response.status_code in (403, 429, 503):
            retry = response.headers.get("retry-after", "")
            delay = max(1, int(retry)) if re.fullmatch(r"[0-9]{1,6}", retry) else 60
            _retry_at[origin] = monotonic() + delay
        if response.status_code in (401, 403) or (
            response.is_redirect
            and response.headers.get("location", "").split("?")[0]
            in (
                "/login",
                _DB + "/login",
                "/doc/driver-verify",
                _BUS + "/doc/driver-verify",
            )
        ):
            raise AccessRequired
        if response.status_code != 200:
            raise Unavailable
        if origin in _INDEXES and (
            response.headers.get("content-type", "").split(";")[0].strip().lower()
            != ("application/rss+xml" if origin == _TOKYO else "application/json")
            or response.headers.get("content-encoding", "identity").lower()
            != "identity"
        ):
            raise Unavailable
        length = response.headers.get("content-length", "")
        if length.isdecimal() and (len(length) > 12 or int(length) > _LIMIT):
            raise Unavailable
        data = bytearray()
        for chunk in response.iter_bytes():
            if len(data) + len(chunk) > _LIMIT or monotonic() > deadline:
                raise Unavailable
            data.extend(chunk)
    return data.decode("utf-8")


def _catalogue_html(html, actors):
    # The ranking menu advertises a separate sign-in-only feature. The
    # background JSD asset is also present on normal, fully rendered pages.
    check = re.sub(
        r'<a class="navbar-item" data-auth-open="signin" data-auth-notice="(?:請先登入|请先登录)[^"<>]{0,64}" href="/rankings/crack_requests">',
        "<a>",
        html,
    )
    check = re.sub(
        r"""/cdn-cgi/challenge-platform/scripts/jsd/main\.js\?ray=[a-f0-9]{16}(['"])""",
        r"\1",
        check,
    )
    # "auth-captcha" contains "h-captcha" but is a local CSS class.
    if _GATE.search(check.replace("auth-captcha", "auth_captcha")):
        raise AccessRequired
    return "".join(_InactiveAuth(check, actors).parts)


def read_html(origin, path, deadline, referer=None):
    if origin not in (_DB, _BUS, _JAVDATABASE):
        raise Unavailable
    html = _fetch(origin, path, deadline, referer)
    if html is None:
        return None
    try:
        if origin == _DB:
            if _DB_DETAIL.fullmatch(path):
                # A public detail may offer a separate, sign-in-only vote.
                # Leave every other notice and the link's visible text intact.
                html = re.sub(
                    r'<a href="/login"\s+class="button crack-request-btn"\s+'
                    r'data-auth-open="signin"\s+data-auth-notice="'
                    r'(?:請先登入後再投票想看破解版|请先登录后再投票想看破解版)">',
                    '<a href="/login">',
                    html,
                )
            html = _catalogue_html(html, bool(_DB_ACTORS.fullmatch(path)))
        if _BLOCKED.search(html):
            raise AccessRequired
    except Unavailable:
        _retry_at[origin] = monotonic() + 60
        raise
    return html


def _read(origin, path, deadline, referer=None):
    html = read_html(origin, path, deadline, referer)
    return Page(html, bus=origin == _BUS) if html is not None else None


def _same(value, code):
    try:
        return normalize(value) == code
    except ValueError:
        return False


def _verify(page, code):
    if not page.ids or not all(_same(identifier, code) for identifier in page.ids):
        raise Unavailable


def _db_search(query, deadline):
    params = urlencode({"q": query, "f": "all", "locale": "zh"})
    search = _read(_DB, "/search?" + params, deadline)
    if not search or not search.catalogue:
        raise Unavailable
    return search


def _javdb(code, deadline):
    with _links_lock:
        key = _links.get(sha256(code.encode()).hexdigest())
    if key:
        detail = _read(_DB, "/v/" + key + "?locale=zh", deadline)
        if detail:
            _verify(detail, code)
            if rows := candidates.from_page(detail, code):
                return rows
    search = _db_search(code, deadline)
    # Only a positive "no entries" response justifies one shorter query on
    # the same site. The cards, detail and release still need the full FC2 ID.
    if (
        search.empty
        and not search.has_detail_links
        and (short := re.fullmatch(r"FC2-PPV-([1-9][0-9]{5,9})", code))
    ):
        search = _db_search(short[1], deadline)
    paths = {}
    for identifier, href in search.cards:
        if m := _DB_DETAIL.fullmatch(href):
            paths[m[1]] = paths.get(m[1], True) and _same(identifier, code)
    for path in [path for path, exact in paths.items() if exact][:3]:
        detail = _read(_DB, path + "?locale=zh", deadline)
        if detail is not None:
            _verify(detail, code)
            if rows := candidates.from_page(detail, code):
                return rows
    return []


def _javbus(code, deadline):
    # This site supports canonical number URLs. Only search for a different
    # spelling when the canonical URL is genuinely missing.
    path = "/" + code
    detail = _read(_BUS, path, deadline)
    if detail is None:
        search = _read(_BUS, "/search/" + code, deadline)
        if not search or not search.catalogue:
            raise Unavailable
        for identifier, href in search.cards:
            m = _BUS_DETAIL.fullmatch(href)
            if m and _same(identifier, code) and _same(m[1], code) and m[1] != code:
                path = "/" + m[1]
                detail = _read(_BUS, path, deadline)
                break
        if detail is None:
            return []
    _verify(detail, code)
    if rows := candidates.from_page(detail, code):
        return rows
    # Some pages load the magnet table as a separate same-origin HTML fragment.
    gid, uc = detail.params.get("gid", ""), detail.params.get("uc", "")
    if not re.fullmatch(r"[0-9]{1,12}", gid) or uc not in {"0", "1"}:
        return []
    img = detail.params.get("img", "")
    query = urlencode(dict(gid=gid, lang="zh", img=img, uc=uc, floor=1))
    table = _read(_BUS, "/ajax/uncledatoolsbyajax.php?" + query, deadline, _BUS + path)
    if table is None:
        raise Unavailable
    return candidates.from_page(table, code)


def releases(code: str, excluded=()) -> tuple[list[dict], list[str]]:
    def unused(rows):
        # A stalled job must be able to advance past a source that only
        # returns copies of its current or previously tried torrents.
        return [r for r in rows if torrent_identity.magnet(r["url"]) not in excluded]

    try:
        code = normalize(code)
    except ValueError:
        return [], ["无效的订阅番号"]
    source = mode()
    if source not in _LABELS:
        return [], [CONFIG_ERROR]
    if source != _DEFAULT and not os.getenv("AV_LIBRARY"):
        return [], ["未启用私密媒体库"]
    errors = []
    if source != "torrents-csv":
        for name, lookup in (("JavDB", _javdb), ("JavBus", _javbus)):
            try:
                if rows := unused(lookup(code, monotonic() + 18)):
                    return rows, []
            except AccessRequired:
                errors.append(ACCESS_ERRORS[name])
            except (Unavailable, httpx.HTTPError, OSError, ValueError):
                errors.append(name + " 暂不可用或需验证")
    if source == _DEFAULT:
        return [], errors
    cold = []
    for origin, path, parse, error in (
        (
            _CSV,
            "/service/search?" + urlencode(dict(q=code, size=100)),
            candidates.from_index,
            INDEX_ERROR,
        ),
        (_BAY, "/q.php?" + urlencode(dict(q=code)), candidates.from_bay, BAY_ERROR),
        (
            _KNABEN,
            "/v2/search?" + urlencode(dict(q=code, o="seeders", s=100)) + "&xxx",
            candidates.from_knaben,
            KNABEN_ERROR,
        ),
        (
            _TOKYO,
            "/rss.php?" + urlencode(dict(terms=code, filter=15)),
            candidates.from_tokyo,
            TOKYO_ERROR,
        ),
    ):
        if origin != _CSV and source != "multi":
            break
        try:
            rows = unused(parse(_fetch(origin, path, monotonic() + 10), code))
            if any(r.get("seeders") != 0 for r in rows):
                return rows, []
            cold.extend(rows)
        except (Unavailable, httpx.HTTPError, OSError, ValueError, RecursionError):
            errors.append(error)
    return cold, errors
