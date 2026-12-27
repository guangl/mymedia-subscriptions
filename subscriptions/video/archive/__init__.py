"""Bounded fallback for movies and single episodes in the public Archive index."""

import os
import re
from pathlib import PurePosixPath
from unicodedata import normalize

import httpx

from ... import torrent_identity
from ...localization import converter
from ...model import VIDEO
from .. import matching
from . import transport

MAX_DVD_BYTES = 9 * 1024**3
_BAD = (
    OSError,
    httpx.HTTPError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    RecursionError,
)
_NON_FEATURE = re.compile(
    r"trailer|review|commentary|sample|teaser|clip|预告|花絮|片段|影评|解说|解說|配音版",
    re.I,
)
_MEDIA = re.compile(r"\b(?:dvd|blu[- ]?ray|web[- ]?dl|hd|sd|[0-9]{3,4}p)\b", re.I)
_DATE = re.compile(r"(\d{4})(?:-[0-9]{2}(?:-[0-9]{2})?)?")
# Some Archive originals are not directly playable but have an MP4 conversion.
_ORIGINALS = VIDEO | {".mpeg", ".mpg", ".ogv", ".m2ts", ".flv", ".wmv", ".iso"}
_ENCODING = re.compile(
    r"[\W_]+(?:[0-9]{3,4}[pi]|[248]k|[0-9]{2,5}k(?:b|bps)?|"
    r"web[ ._-]?(?:dl|rip)|blu[ ._-]?ray|(?:dvd|bd|br|hd)rip|dvd|"
    r"divx[3-6]?|xvid|[xh][ ._-]?26[45]|mpeg[ ._-]?[124]|hevc|av[1c]|"
    r"aac|ac3|dts|flac|mp3|denoised|ia)[\W_]*$",
    re.I,
)


def enabled():
    # An installation can opt into the public catalogue once for every title.
    return os.getenv("VIDEO_INTERNET_ARCHIVE") == "1"


def _canonical(title, *, compact=False):
    text = matching.canonical(converter.convert(title))
    return text.replace(" ", "") if compact else text


def _aliases(show):
    names = []
    for raw in (show.title, show.originalTitle):
        if (
            not raw
            or len(raw) > 180
            or not raw.isprintable()
            or re.search(r"[:/\\@#=%]", raw)
        ):
            continue
        for variant in (raw, converter.convert(raw)):
            title = matching.canonical(variant)
            if title and len(title) >= 2 and title not in names:
                names.append(title)
    return names


def _year(value):
    match = _DATE.fullmatch(str(value))
    return int(match[1]) if match else 0


def _names(show):
    names = {_canonical(n) for n in _aliases(show)}
    return names | {_canonical(f"{a} {b}") for a in names for b in names if a != b}


def _untagged(show, title):
    # A release tag may confirm an identity, never overwrite a conflicting one.
    title = normalize("NFKC", title)
    tagged = matching.reference_matches(show, title)
    if tagged is None or (not tagged and matching.REFERENCE.search(title)):
        return ""
    return matching.REFERENCE.sub(" ", title)


def _same_id(show, row):
    provider, _, expected = show.ref.partition(":")
    return all(
        str(value).strip().casefold() == expected.casefold()
        for field, value in row.items()
        if field.lower().replace("_", "").replace("-", "") == provider + "id"
    )


def _identity(show, row, year_key):
    title = row.get("title")
    if (
        not isinstance(title, str)
        or len(title) > 300
        or not title.isprintable()
        or not show.year
        or _year(row.get(year_key)) != show.year
        or not _same_id(show, row)
        or _NON_FEATURE.search(title)
    ):
        return False
    title = _untagged(show, title)
    if not title or any(int(y[1]) != show.year for y in matching.YEAR.finditer(title)):
        return False
    text = _MEDIA.sub("", matching.YEAR.sub("", title))
    if show.kind == "series":
        if matching.EPISODE.search(title) and not matching.match(show, title):
            return False
        text = matching.EPISODE.sub("", text)
        return _canonical(text, compact=True) in {
            n.replace(" ", "") for n in _names(show)
        }
    if _canonical(text) in _names(show):
        return True
    # Some bilingual entries add a parenthesised romanisation. Require one
    # syllable per Han character and independent title evidence in the file.
    m = re.fullmatch(r"(.+?)\s+\(([a-zA-Z]{1,7}(?:[ '-][a-zA-Z]{1,7})+)\)\s*", text)
    return bool(
        show.kind == "movie"
        and m
        and _canonical(m[1]) in {_canonical(n) for n in _aliases(show)}
        and any(
            re.fullmatch(r"[一-鿿]+", n) and len(n) == len(re.split("[ '-]", m[2]))
            for n in _aliases(show)
        )
        and not matching.UNSAFE.search(m[2])
    )


def _movie_file(show, stem, names):
    text = _untagged(show, stem)
    if not text or matching.UNSAFE.search(text) or matching.EPISODE.search(text):
        return False
    years = list(matching.YEAR.finditer(text))
    if years and (
        len(years) != 1
        or int(years[0][1]) != show.year
        or _canonical(text[: years[0].start()]) not in names
    ):
        return False
    # The dated catalogue may supply the year for an undated exact basename.
    # Strip only recognised trailing encoding tokens, not arbitrary title words.
    text = matching.YEAR.sub(" ", text)
    while _canonical(text) not in names:
        suffix = _ENCODING.search(text)
        if not suffix:
            return False
        text = text[: suffix.start()]
    return True


def _disc_episode(show, meta, record):
    if not (
        os.getenv("VIDEO_DVD_EPISODES") == "1"
        and show.kind == "series"
        and show.season == 1
        and re.search(r"\bdvd\b", meta["title"], re.I)
        and not matching.EPISODE.search(normalize("NFKC", meta["title"]))
        and record.get("format") == "ISO Image"
        and _canonical(PurePosixPath(record["name"]).stem, compact=True)
        in {_canonical(n, compact=True) for n in _aliases(show)}
    ):
        return None
    # Only the requested target. The caller still checks the aired set, and
    # DVD extraction must confirm the episode independently of chapter order.
    skipped = set(show.skip)
    limit = show.total or min(5000, len(skipped) + 1)
    return next((n for n in range(1, limit + 1) if n not in skipped), None)


def _details(record, key):
    if not isinstance(record, dict) or not transport.public(record):
        return None
    name = record.get("name")
    if (
        not isinstance(name, str)
        or not name.isprintable()
        or not name.strip()
        or len(name.encode()) > 245
        or name.startswith(".")
        or re.search(r"[:/\\]", name)
        or _NON_FEATURE.search(name)
    ):
        return None
    sha1 = torrent_identity.digest(record.get("sha1"))
    size = str(record.get("size"))
    if not sha1 or not re.fullmatch(r"[1-9][0-9]{0,11}", size):
        return None
    return dict(path=f"{key}/{name}", size=int(size), sha1=sha1)


def _item(show, data):
    meta = data["metadata"]
    if not _identity(show, meta, "date"):
        return None
    key = meta["identifier"]
    records = data["files"]
    torrent = key + "_archive.torrent"
    if not any(
        isinstance(r, dict)
        and r.get("name") == torrent
        and r.get("format") == "Archive BitTorrent"
        and transport.public(r)
        for r in records
    ):
        return None
    # A trusted record for a conversion is not proof of the source's identity.
    # Reject compilations before filtering by quality or supported extensions.
    media = [
        r
        for r in records
        if isinstance(r, dict)
        and isinstance(r.get("name"), str)
        and PurePosixPath(r["name"]).suffix.casefold() in _ORIGINALS
        and (r["name"].lower().endswith(".iso") or not _NON_FEATURE.search(r["name"]))
    ]
    originals = [r for r in media if r.get("source") == "original"]
    if len(originals) != 1:
        return None
    origin = originals[0]
    details = _details(origin, key)
    if not details:
        return None
    original = PurePosixPath(origin["name"])
    disc = original.suffix.casefold() == ".iso"
    names = _names(show)
    if disc:
        if len(media) != 1 or details["size"] > MAX_DVD_BYTES:
            return None
        n = _disc_episode(show, meta, origin)
    elif show.kind == "movie":
        n = 1 if _movie_file(show, original.stem, names) else None
    else:
        n = matching.match(show, meta["title"])
        if not n or n != matching.match(show, original.stem):
            return None
    if not n:
        return None
    choices = []
    for r in media:
        if not _same_id(show, r):
            return None
        if r is not origin and (
            r.get("source") != "derivative" or r.get("original") != origin["name"]
        ):
            return None
        f = _details(r, key)
        if not f:
            continue
        path = PurePosixPath(f["path"])
        ext = path.suffix.casefold()
        if not disc and ext not in VIDEO:
            continue
        if r is not origin:
            if show.kind == "movie":
                if not _movie_file(show, path.stem, names):
                    return None
            elif matching.match(show, path.stem) != n:
                return None
        try:
            height = int(r.get("height") or 0)
            seconds = float(r.get("length") or 0)
        except (ValueError, TypeError, OverflowError):
            continue
        if not disc and (not 96 <= height <= 4320 or not 60 <= seconds <= 21600):
            continue
        choices.append((height, ext == ".mp4", r is origin, f))
    if not choices:
        return None
    height, _, _, f = max(choices, key=lambda x: x[:3])
    title = f"{show.target(n)} · Internet Archive"
    if disc:
        title += " DVD（待核对片头）"
    else:
        title += f" · {height}p"
    row = dict(
        title=title,
        url=transport.link(key),
        size=f["size"],
        score=height * 100,
        _file=f,
    )
    if disc:
        row["_disc"] = True
    return row


def releases(show):
    if show.kind not in ("series", "movie") or not show.year:
        return [], []
    aliases = _aliases(show)
    if not aliases:
        return [], []
    titles = " OR ".join(f'title:"{s}"' for s in aliases)
    try:
        docs = transport.query(f"mediatype:movies AND year:{show.year} AND ({titles})")
        if not isinstance(docs, list):
            raise ValueError()
    except _BAD:
        return [], ["Internet Archive 索引暂时不可用"]
    rows = []
    errors = []
    seen = set()
    for doc in docs[:20]:
        if not isinstance(doc, dict) or not _identity(show, doc, "year"):
            continue
        key = doc.get("identifier")
        if not isinstance(key, str) or key in seen:
            continue
        seen.add(key)
        try:
            data = transport.metadata(key)
            if show.kind == "series" and matching.match(
                show, doc["title"]
            ) != matching.match(show, data["metadata"]["title"]):
                continue
            row = _item(show, data)
            if row:
                rows.append(row)
        except _BAD:
            errors = ["Internet Archive 清单暂时不可用"]
        if len(seen) >= 4:
            break
    return rows, [] if rows else errors
