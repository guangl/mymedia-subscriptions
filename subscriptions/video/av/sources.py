"""Read public result pages for one exact code, without credentials or redirects."""

import base64
import re
from contextlib import closing
from time import monotonic
from urllib.parse import parse_qsl, urlencode

import httpx

from .identity import matches, normalize
from .pages import Page

_DB = "https://javdb.com"
_BUS = "https://www.javbus.com"
_LIMIT = 2 * 1024 * 1024
# Client logs URLs at INFO level. The transport pools connections but neither
# logs request URLs nor follows redirects, carries cookies or reads proxies.
_transport = httpx.HTTPTransport(
    trust_env=False, limits=httpx.Limits(max_connections=3)
)
_retry_at: dict[str, float] = {}
_DB_DETAIL = re.compile(r"(?:https://javdb\.com)?(/v/[a-zA-Z0-9_-]{1,64})/?(?:[?#].*)?")
_BUS_DETAIL = re.compile(r"(?:https://www\.javbus\.com)?/([a-zA-Z0-9_-]{1,64})/?")
_BLOCKED = re.compile(
    r"<title>\s*(?:Just a moment|Sign in|Log ?in|登录|登入|Rate limit)|"
    r"Too many requests|人机验证|人機驗證|验证码|驗證碼|请求过于频繁|請求過於頻繁|"
    r"/cdn-cgi/challenge-platform/|请先登录|請先登入|"
    r"""id=['"]challenge-form|_cf_chl_opt|cf-turnstile|g-recaptcha|h-captcha|"""
    r"""<input\b[^>]{0,400}\btype\s*=\s*['"]?password\b""",
    re.I,
)


class Unavailable(Exception):
    pass


def read_html(origin, path, deadline, referer=None):
    # Only locally constructed paths, including the opaque ID from _DB_DETAIL.
    if (
        origin not in (_DB, _BUS)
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
        "Accept": "text/html",
        "Accept-Encoding": "identity",
    }
    if referer:
        headers["Referer"] = referer
    timeout = httpx.Timeout(min(8, deadline - now), connect=min(4, deadline - now))
    request = httpx.Request(
        "GET", origin + path, headers=headers, extensions={"timeout": timeout.as_dict()}
    )
    with closing(_transport.handle_request(request)) as response:
        if response.status_code == 404:
            return None
        if response.status_code in (403, 429, 503):
            retry = response.headers.get("retry-after", "")
            delay = max(1, int(retry)) if re.fullmatch(r"[0-9]{1,6}", retry) else 60
            _retry_at[origin] = monotonic() + delay
        if response.status_code != 200:
            raise Unavailable
        length = response.headers.get("content-length", "")
        if length.isdecimal() and (len(length) > 12 or int(length) > _LIMIT):
            raise Unavailable
        data = bytearray()
        for chunk in response.iter_bytes():
            if len(data) + len(chunk) > _LIMIT or monotonic() > deadline:
                raise Unavailable
            data.extend(chunk)
    html = data.decode("utf-8")
    if _BLOCKED.search(html):
        _retry_at[origin] = monotonic() + 60
        raise Unavailable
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


def _magnet(href):
    # Never forward search/display text, tracker addresses or web seeds.
    try:
        fields = parse_qsl(href[8:], keep_blank_values=True, max_num_fields=64)
    except ValueError:
        return None
    xt = [value.lower() for key, value in fields if key.lower() == "xt"]
    if len(xt) != 1 or not xt[0].startswith("urn:btih:"):
        return None
    digest = xt[0][9:]
    if re.fullmatch(r"[a-z2-7]{32}", digest):
        digest = base64.b32decode(digest.upper()).hex()
    if not re.fullmatch(r"[0-9a-f]{40}", digest) or digest == "0" * 40:
        return None
    names = " ".join(value for key, value in fields if key.lower() == "dn")
    return "magnet:?xt=urn:btih:" + digest, names


def _candidates(page, code):
    winners = {}
    for title, href in page.magnets:
        magnet = _magnet(href)
        if not magnet or not matches(title, code):
            continue
        url, name = magnet
        if name and not matches(name, code):
            continue
        text = (title + " " + name).upper()
        hd = re.search(r"(?<![A-Z0-9])(2160P|4K|1080P)(?![A-Z0-9])", text)
        height = (1080 if hd[1].startswith("1080") else 2160) if hd else 0
        subtitled = bool(re.search(r"中字|中文字幕|中文|[-_.]U?C(?![A-Z])", text))
        label = (
            code + (f" {height}p" if height else "") + (" 中字" if subtitled else "")
        )
        score = height * 100 + 10 * int(subtitled)
        if url not in winners or score > winners[url]["score"]:
            winners[url] = dict(title=label, url=url, n=1, score=score)
    return sorted(winners.values(), key=lambda row: -row["score"])[:32]


def _db_search(query, deadline):
    params = urlencode({"q": query, "f": "all", "locale": "zh"})
    search = _read(_DB, "/search?" + params, deadline)
    if not search or not search.catalogue:
        raise Unavailable
    return search


def _javdb(code, deadline):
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
            if rows := _candidates(detail, code):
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
    if rows := _candidates(detail, code):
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
    return _candidates(table, code)


def releases(code: str) -> tuple[list[dict], list[str]]:
    try:
        code = normalize(code)
    except ValueError:
        return [], ["无效的订阅番号"]
    errors = []
    for name, lookup in (("JavDB", _javdb), ("JavBus", _javbus)):
        try:
            if rows := lookup(code, monotonic() + 18):
                return rows, []
        except (Unavailable, httpx.HTTPError, OSError, ValueError):
            errors.append(name + " 暂不可用或需验证")
    return [], errors
