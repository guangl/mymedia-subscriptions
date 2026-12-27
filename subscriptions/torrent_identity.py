"""Compare a public magnet, a .torrent and a qB task without trusting filenames."""

import base64
import hashlib
import re
from urllib.parse import parse_qs, urlsplit


class Rejected(ValueError):
    """The source failed before submission, or qB explicitly refused the request."""


def digest(value):
    if (
        isinstance(value, str)
        and re.fullmatch("[a-fA-F0-9]{40}", value)
        and int(value, 16)
    ):
        return value.lower()
    return ""


def magnet(link):
    if not link.startswith("magnet:?") or len(link) > 8192:
        return ""
    ids = parse_qs(urlsplit(link).query).get("xt", [])
    hashes = [xt[9:] for xt in ids if xt.lower().startswith("urn:btih:")]
    if len(hashes) != 1:
        return ""
    value = hashes[0]
    if re.fullmatch("[a-zA-Z2-7]{32}", value):
        value = base64.b32decode(value.upper()).hex()
    return digest(value)


def torrent(data):
    return hashlib.sha1(info_bytes(data), usedforsecurity=False).hexdigest()


def info_bytes(data):
    """Preserve the original info span. Do not decode or reserialize pieces."""
    bad = "种子内容无效"

    def read(pos, depth):
        if depth > 48 or pos >= len(data):
            raise Rejected(bad)
        kind = data[pos]
        if 48 <= kind <= 57:
            end = data.find(b":", pos, pos + 10)
            if end < 0 or not data[pos:end].isdigit():
                raise Rejected(bad)
            stop = end + 1 + int(data[pos:end])
            if stop > len(data):
                raise Rejected(bad)
            return stop
        if kind == ord("i"):
            end = data.find(b"e", pos + 1, pos + 24)
            if end < 0 or not re.fullmatch(rb"-?[0-9]+", data[pos + 1 : end]):
                raise Rejected(bad)
            return end + 1
        if kind not in (ord("d"), ord("l")):
            raise Rejected(bad)
        pos += 1
        while pos < len(data) and data[pos] != ord("e"):
            if kind == ord("d"):
                if not 48 <= data[pos] <= 57:
                    raise Rejected(bad)
                pos = read(pos, depth + 1)
            pos = read(pos, depth + 1)
        if pos >= len(data):
            raise Rejected(bad)
        return pos + 1

    if not data.startswith(b"d") or not data.endswith(b"e") or len(data) > 8388608:
        raise Rejected(bad)
    pos = 1
    found = b""
    while pos < len(data) - 1:
        if not 48 <= data[pos] <= 57:
            raise Rejected(bad)
        start = read(pos, 1)
        stop = read(start, 1)
        if data[pos:start] == b"4:info":
            if found or data[start] != ord("d"):
                raise Rejected(bad)
            found = data[start:stop]
        pos = stop
    if pos != len(data) - 1 or not found:
        raise Rejected(bad)
    return found
