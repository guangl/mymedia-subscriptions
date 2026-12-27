"""Check the release and check the actual file again before publishing it."""

import re
from unicodedata import normalize

from ..model import SECONDARY
from . import av

YEAR = re.compile(r"(?<![a-z0-9])((?:18|19|20|21)[0-9]{2})(?![a-z0-9])", re.I)
_DIGIT = "[一二三四五六七八九两兩]"
_ORDINAL = rf"(?:[0-9]{{1,4}}|{_DIGIT}百(?:零{_DIGIT}|{_DIGIT}十{_DIGIT}?)?|{_DIGIT}?十{_DIGIT}?|{_DIGIT})"
EPISODE = re.compile(
    r"(?:(?<![a-z0-9])s(?:eason)?[ ._-]*([0-9]{1,3})[ ._-]*e(?:p(?:isode)?)?[ ._]*([0-9]{1,4})"
    r"|(?<![a-z0-9])([0-9]{1,3})x([0-9]{1,4})"
    rf"|第\s*({_ORDINAL})\s*季[ ._·-]*第?\s*({_ORDINAL})\s*[集话話])"
    r"(?:v[0-9]{1,2})?(?![a-z0-9])",
    re.I,
)
TMDB = re.compile(
    r"(?<![a-z0-9])tmdb(?:id)?[ :=_-]+([1-9][0-9]{0,11})(?![a-z0-9])", re.I
)
_TAG_PREFIX = r"(?<![a-z0-9])(tmdb|tvmaze|wikidata)(?:id)?[ :=_-]+"
REFERENCE = re.compile(_TAG_PREFIX + r"(q?[1-9][0-9]{0,11})(?![a-z0-9])", re.I)
_BAD_ID = re.compile(_TAG_PREFIX, re.I)
UNSAFE = re.compile(
    r"(?<![a-z0-9])(?:sample|extras?|trailer|teaser|soundtrack|ost|bonus|featurettes?|"
    r"camrip|hdcam|cam|telesync|screener|xxx|compilation|collection|complete|pack|"
    r"(?:part|vol|disk|disc|cd|pt)[ ._-]*(?:[0-9]+|[ivx]+|one|two|three|four)|"
    r"s(?:eason)?[ ._-]*[0-9]+(?:e[0-9]+)*)"
    r"(?![a-z0-9])|合集|预告|預告|花絮|全集|特典|特别篇|特別篇|全\s*"
    + _ORDINAL
    + r"\s*集|第\s*"
    + _ORDINAL
    + r"\s*季|\.(?:exe|scr|iso|zip|rar|7z|apk|torrent|lnk|bat|dmg|srt|ass|nfo|mp3|flac|jpg|pdf)$",
    re.I,
)
MULTIPLE = re.compile(
    r"^[\s._\[\]]*(?:(?:[-~+&,/–—]|至|到|to|and|thru|through)[\s._\[]*)?(?:e[p]?|第)?"
    r"[0-9]{1,4}(?![0-9a-z])"
    rf"|(?:至|到|第)\s*{_ORDINAL}\s*[集话話]|(?<![a-z0-9])ep?[ ._-]*[0-9]+(?![a-z0-9])",
    re.I,
)
GROUP = re.compile(r"^(?:\[[^\]]{1,50}\]|【[^】]{1,50}】)\s*")
HEIGHT = re.compile(r"(?<![0-9])(2160|1080|720|480)[pi]?(?![a-z0-9])", re.I)


def canonical(value):
    text = normalize("NFKC", value).casefold()
    text = re.sub(r"(?<=\w)['’](?=\w)", "", text)
    words = " ".join(re.findall(r"[^\W_]+", text))
    return re.sub(r"(?<=[一-鿿]) (?=[一-鿿0-9])|(?<=[0-9]) (?=[一-鿿])", "", words)


def _number(text):
    if text.isdecimal():
        return int(text)
    digits = "零一二三四五六七八九"
    text = text.replace("两", "二").replace("兩", "二")
    n = 0
    for unit, scale in (("百", 100), ("十", 10)):
        if unit in text:
            high, text = text.split(unit)
            n += digits.index(high or "一") * scale
    return n + digits.index(text.removeprefix("零") or "零")


def episode_number(match):
    values = [_number(v) for v in match.groups() if v]
    return values[0], values[1]


def work_names(show):
    names = {name for s in (show.title, show.originalTitle) if (name := canonical(s))}
    if len(names) == 2:
        for a, b in (
            (show.title, show.originalTitle),
            (show.originalTitle, show.title),
        ):
            names.add(canonical(f"{a} {b}"))
    if show.kind == "movie" and show._english:
        names.add(canonical(show._english))
    return names


def title_prefixes(text):
    # A bracketed word might be a release group, or the work's actual title.
    yield text
    for _ in range(4):
        group = GROUP.match(text)
        if not group or YEAR.search(group[0]) or UNSAFE.search(group[0]):
            break
        text = text[group.end() :]
        yield text


def safe_suffix(show, suffix):
    if UNSAFE.search(suffix) or MULTIPLE.search(suffix):
        return False
    return not show.year or all(
        int(year[1]) in (show.year, 2160) for year in YEAR.finditer(suffix)
    )


def reference_matches(show, title):
    """Return True for explicit identity, False for no tag, None for conflict."""
    provider, _, expected = show.ref.partition(":")
    ids = {}
    for tag in REFERENCE.finditer(title):
        source, value = tag[1].lower(), tag[2].upper()
        if (
            (source == "wikidata") != value.startswith("Q")
            or (show.kind == "movie" and source == "tvmaze")
            or ids.setdefault(source, value) != value
            or (provider == source and value != expected)
        ):
            return None
    if _BAD_ID.search(REFERENCE.sub("", title)):
        return None
    return provider in ids


def _title_matches(show, prefix, tagged):
    names = work_names(show)
    for part in title_prefixes(prefix):
        if show.kind == "series" and canonical(REFERENCE.sub(" ", part)) in names:
            return True
        for year in YEAR.finditer(part):
            if canonical(REFERENCE.sub(" ", part[: year.start()])) not in names:
                continue
            if show.year and int(year[1]) != show.year:
                return False
            tail = REFERENCE.sub(" ", part[year.end() :])
            if show.kind == "series":
                return not canonical(tail)
            return bool(show.year or tagged) and safe_suffix(show, tail)
        if tagged and show.kind == "movie" and (marker := REFERENCE.search(part)):
            if canonical(part[: marker.start()]) in names:
                return safe_suffix(show, part[marker.end() :])
    return False


def match(show, title):
    """Require the full work name, and an unambiguous year or season/episode."""
    if not isinstance(title, str) or not title.strip() or len(title) > 512:
        return None
    if show.kind == "av":
        return 1 if av.matches(title, show.title) else None
    if show.kind not in ("series", "movie"):
        return None
    title = normalize("NFKC", title).strip()
    tagged = reference_matches(show, title)
    if tagged is None or not title.isprintable():
        return None
    episodes = list(EPISODE.finditer(title))
    if show.kind == "movie":
        return 1 if not episodes and _title_matches(show, title, tagged) else None
    if len(episodes) != 1:
        return None
    token = episodes[0]
    season, n = episode_number(token)
    if season != show.season or not 1 <= n <= (show.total or 5000):
        return None
    if not safe_suffix(show, REFERENCE.sub(" ", title[token.end() :])):
        return None
    return n if _title_matches(show, title[: token.start()], tagged) else None


def rank(title):
    quality = HEIGHT.search(title)
    height = int(quality[1]) if quality else 0
    if not height and re.search(r"(?<![a-z0-9])4k(?![a-z0-9])", title, re.I):
        height = 2160
    chinese = bool(
        re.search(
            r"简中|中字|简体|双语|中英双字|(?<![a-z])(?:chs|zh|chinese)(?![a-z])",
            title,
            re.I,
        )
    )
    codec = bool(
        re.search(r"(?<![a-z0-9])(?:hevc|[hx][ .]?265|av1)(?![a-z0-9])", title, re.I)
    )
    return height * 100 + 10 * chinese + int(codec)


def select(show, releases, have, busy):
    """Prefer a seeded, high quality single release. Never upgrade a local file."""
    rows = []
    picks = {}
    ignored = set(show.skip)
    for row in releases:
        n = match(show, row["title"])
        if not n:
            continue
        reason = ""
        if n in have:
            reason = "已入库"
        elif n in ignored:
            reason = "已忽略"
        elif n in busy:
            reason = "任务未结束"
        elif row.get("seeders") is not None and (
            type(row["seeders"]) is not int or row["seeders"] <= 0
        ):
            reason = "暂无做种"
        candidate = dict(
            row,
            n=n,
            score=row["score"] if "score" in row else rank(row["title"]),
            reason=reason,
        )
        rows.append(candidate)
        if not reason:
            previous = picks.get(n)
            if not previous or _priority(candidate) > _priority(previous):
                if previous:
                    previous["reason"] = SECONDARY
                picks[n] = candidate
            else:
                candidate["reason"] = SECONDARY
    return rows, picks


def _priority(row):
    seeds = row.get("seeders") or 0
    return (bool(seeds), row["score"], seeds)
