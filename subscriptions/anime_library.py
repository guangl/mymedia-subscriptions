"""Read both the original subscription season and the organizer's exact aliases."""

import errno
import os
import re
from contextlib import ExitStack
from stat import S_ISREG
from unicodedata import normalize

from .model import VIDEO

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_TITLE = re.compile(
    r"(.+?)(?: *\(([0-9]{4})\))?(?: *\[tmdbid=([1-9][0-9]{0,11})\])?",
    re.ASCII | re.I,
)
_ID = re.compile(r"\[(tmdbid|bangumiid)=([0-9]+)\]", re.ASCII | re.I)
_EPISODE = re.compile(r"S0*(\d+)E(\d+)", re.I)
_ORGANIZED = re.compile(
    r"(.+?)[ ._]S([0-9]{1,3})E([0-9]{1,4})(?: \[(?:tmdbid|bangumiid)=[0-9]+\])?",
    re.ASCII | re.I,
)


def _safe(name):
    return (
        name.isprintable()
        and name == name.strip()
        and not name.startswith(".")
        and not any(c in name for c in "/\\")
    )


def _folders(primary, show, title, name):
    root = primary.parent.parent
    # Prefer the original paths if a case-insensitive filesystem aliases them.
    yield primary
    yield root / show.title / f"Season {show.season}"
    raw = _TITLE.fullmatch(show.title)
    variants = [show.title, title, name]
    if raw and normalize("NFKC", raw[1]) == name:
        variants.append(raw[1])
    for variant in dict.fromkeys(variants):
        # A compatibility slash, dot or backslash must never become a path.
        if _safe(variant) and _safe(normalize("NFKC", variant)):
            for season in (str(show.season), f"{show.season:02}"):
                yield root / variant / f"Season {season}"


def _files(folder, seen):
    # Pin each component separately. Never follow even a swapped parent link.
    with ExitStack() as stack:
        fd = None
        for name in (folder.parent.parent, folder.parent.name, folder.name):
            try:
                fd = os.open(name, _DIRECTORY, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    return
                raise
            stack.callback(os.close, fd)
        info = os.fstat(fd)
        identity = info.st_dev, info.st_ino
        if identity in seen:
            return
        seen.add(identity)
        with os.scandir(fd) as entries:
            for entry in entries:
                path = folder / entry.name
                if entry.name.startswith(".") or path.suffix.lower() not in VIDEO:
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if S_ISREG(info.st_mode) and info.st_size:
                    yield path


def inventory(primary, show):
    title = normalize("NFKC", show.title)
    match = _TITLE.fullmatch(title)
    name, year, tmdb = match.groups() if match else (title, None, None)
    ids = {"tmdbid": tmdb, "bangumiid": str(show.bgm) if show.bgm else None}
    legacy = primary.parent.parent / show.title / f"Season {show.season}"
    found, seen = {}, set()
    folders = _folders(primary, show, title, name)
    for folder in dict.fromkeys(folders):
        for path in _files(folder, seen):
            stem = normalize("NFKC", path.stem)
            if any(ids[k.lower()] != v for k, v in _ID.findall(stem)):
                continue
            organized = _ORGANIZED.fullmatch(stem)
            work = organized and _TITLE.fullmatch(organized[1])
            same_name = work and work[1] == name
            if same_name and year and work[2] and work[2] != year:
                continue
            if folder in (primary, legacy):
                # Migrated feeds can have arbitrary fansub filenames here.
                part = _EPISODE.search(path.stem) or _EPISODE.search(stem)
                if not part:
                    continue
                season, number = map(int, part.groups())
            else:
                if not same_name or (work[2] and not year):
                    continue
                season, number = int(organized[2]), int(organized[3])
            if season == show.season and number:
                found.setdefault(number, []).append(path)
    return found


def upgradeable(primary, show, number, paths):
    """An upgrade is possible only at the sole original write destination."""
    return len(paths) == 1 and paths[0] == primary / (
        show.target(number) + paths[0].suffix.lower()
    )
