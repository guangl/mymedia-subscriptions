"""Build private candidates without retaining publisher titles or extra URLs."""

import base64
import json
import re
from html import unescape
from urllib.parse import parse_qsl
from xml.etree.ElementTree import ParseError

from defusedxml.ElementTree import fromstring

from .identity import matches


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


def _row(code, text, url):
    text = text.upper()
    hd = re.search(r"(?<![A-Z0-9])(2160P|4K|1080P)(?![A-Z0-9])", text)
    height = (1080 if hd[1].startswith("1080") else 2160) if hd else 0
    subtitled = bool(re.search(r"中字|中文字幕|中文|[-_.]U?C(?![A-Z])", text))
    label = code + (f" {height}p" if height else "") + (" 中字" if subtitled else "")
    return dict(title=label, url=url, n=1, score=height * 100 + 10 * int(subtitled))


def from_page(page, code):
    winners = {}
    for title, href in page.magnets:
        magnet = _magnet(href)
        if not magnet or not matches(title, code):
            continue
        url, name = magnet
        if name and not matches(name, code):
            continue
        row = _row(code, title + " " + name, url)
        if url not in winners or row["score"] > winners[url]["score"]:
            winners[url] = row
    return sorted(winners.values(), key=lambda row: -row["score"])[:32]


def _priority(row):
    seeds = row.get("seeders")
    return (seeds != 0, bool(seeds), row["score"], seeds or 0)


def from_index(body, code):
    """Accept the public JSON schema only. Never use a link supplied by an index."""
    data = json.loads(body)
    if not isinstance(data, dict) or not isinstance(data.get("torrents"), list):
        raise ValueError("无效的索引响应")
    return _rank(data["torrents"][:100], code)


def from_bay(body, code):
    data = json.loads(body)
    if not isinstance(data, list):
        raise ValueError("无效的索引响应")
    entries = []
    for item in data[:100]:
        if (
            not isinstance(item, dict)
            or item.get("private")
            or item.get("status") in ("banned", "deleted")
        ):
            continue
        seeds = item.get("seeders")
        if not isinstance(seeds, str) or not re.fullmatch("[0-9]{1,10}", seeds):
            continue
        if not re.fullmatch("5[0-9]{2}", str(item.get("category"))):
            continue
        entries.append(dict(item, infohash=item.get("info_hash"), seeders=int(seeds)))
    return _rank(entries, code)


def from_knaben(body, code):
    data = json.loads(body)
    if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
        raise ValueError("无效的索引响应")
    entries = []
    for item in data["hits"][:100]:
        if (
            not isinstance(item, dict)
            or item.get("category") != "XXX"
            or item.get("unsafe")
            or item.get("banned")
        ):
            continue
        # Ignore upstream URLs, descriptions and tracker parameters.
        entries.append(
            dict(
                item,
                name=item.get("title"),
                infohash=item.get("hash"),
                seeders=item.get("liveSeeders", item.get("seeders")),
            )
        )
    return _rank(entries, code)


def from_tokyo(body, code):
    try:
        root = fromstring(body, forbid_dtd=True)
    except ParseError as exc:
        raise ValueError("无效的订阅源") from exc
    if root.tag != "rss" or root.find("channel") is None:
        raise ValueError("无效的订阅源")
    entries = []
    for item in root.findall("./channel/item")[:150]:
        if item.findtext("category") != "JAV":
            continue
        description = item.findtext("description", "")
        links = re.findall(r'<a href="(magnet:\?[^"<>]+)"', description)
        if len(links) != 1 or not (magnet := _magnet(unescape(links[0]))):
            continue
        url, name = magnet
        if name and not matches(name, code):
            continue
        entries.append(
            dict(name=item.findtext("title"), infohash=url.rsplit(":", 1)[1])
        )
    return _rank(entries, code)


def _rank(items, code):
    winners = {}
    for item in items:
        if (
            not isinstance(item, dict)
            or item.get("private")
            or item.get("privacy", "public") != "public"
            or item.get("protocol", "torrent") != "torrent"
        ):
            continue
        name = item.get("name")
        digest = item.get("infohash")
        if (
            not isinstance(name, str)
            or len(name) > 512
            or re.search(
                r"https?://|magnet:|(?:passkey|token|api[_-]?key)\s*[=:]", name, re.I
            )
            or not matches(name, code)
            or not isinstance(digest, str)
            or not re.fullmatch(r"[a-fA-F0-9]{40}", digest)
            or not int(digest, 16)
        ):
            continue
        url = "magnet:?xt=urn:btih:" + digest.lower()
        row = _row(code, name, url)
        seeds = item.get("seeders")
        if seeds is not None:
            if type(seeds) is not int or not 0 <= seeds < 2**31:
                continue
            row["seeders"] = seeds
        if url not in winners or _priority(row) > _priority(winners[url]):
            winners[url] = row
    return sorted(winners.values(), key=_priority, reverse=True)[:32]
