"""Isolated destinations and one top-level inventory per library per scan."""

import os
import re
import shutil
from collections import defaultdict
from pathlib import Path
from stat import S_ISREG
from unicodedata import normalize

from ..model import VIDEO
from . import av
from .matching import (
    EPISODE,
    REFERENCE,
    UNSAFE,
    YEAR,
    canonical,
    episode_number,
    match,
    reference_matches,
    safe_suffix,
    title_prefixes,
    work_names,
)
from .model import KINDS

ENV = {kind: kind.upper() + "_LIBRARY" for kind in KINDS}
MARKER = ".media-subscriptions-root"
PRIVATE = ".private-video"
SEASON = re.compile(r"(?:season[ ._-]*|s|第)0*(\d{1,3})(?:季)?", re.I)
_DISC = re.compile(
    r"(?<![a-z0-9])(?:cd|disc|disk)[ ._-]*0*[1-9][0-9]?(?![a-z0-9])", re.I
)
_PRIVATE_PART = re.compile(r"(?:cd|disc|disk|part|pt)(?:[ ._-]*[0-9]{1,3})?", re.I)
_SEASON_SUFFIX = re.compile(
    r"(?<![a-z0-9])(?:season[ ._-]*[0-9]{1,3}|s[0-9]{1,3}|第\s*[0-9一二三四五六七八九十百零两兩]{1,6}\s*季)$",
    re.I,
)


def configured(kind):
    return bool(os.getenv(ENV[kind]))


def private_enabled():
    return (
        configured("av")
        or os.getenv("PREVIEW") == "1"
        and os.getenv("AV_PREVIEW") == "1"
    )


def _overlap(left, right):
    if left.is_relative_to(right) or right.is_relative_to(left):
        return True
    # Two different container paths can be bind mounts of the same directory.
    try:
        return left.samefile(right)
    except FileNotFoundError:
        return False


def marked_root(path):
    if hasattr(os, "getxattr"):
        try:
            if (
                os.getxattr(
                    path, "user.media-subscriptions-root", follow_symlinks=False
                )
                == b"1"
            ):
                return True
        except OSError:
            pass
    try:
        return S_ISREG((path / MARKER).lstat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def root(kind):
    name = ENV[kind]
    if not configured(kind):
        raise ValueError(f"未配置 {name}，已停止该类型的自动下载")
    target = Path(os.environ[name])
    if not target.is_absolute() or target.resolve() != target:
        raise ValueError(f"请为 {name} 配置独立的绝对路径")
    if (kind == "av" and target.name != PRIVATE) or (
        kind != "av" and any(part.casefold() == PRIVATE for part in target.parts)
    ):
        raise ValueError("私密媒体库与普通媒体库必须分开")
    for other in ("LIBRARY", "STAGE", *ENV.values()):
        if other == name or not os.getenv(other):
            continue
        path = Path(os.environ[other])
        # The common parent was just resolved with target. For adjacent
        # mounts only the last component can still be a link.
        if path.parent != target.parent or path.name == ".." or path.is_symlink():
            path = path.resolve()
        if _overlap(target, path):
            raise ValueError(f"{name} 与 {other} 必须相互独立")
    if not marked_root(target):
        raise ValueError(f"{name} 挂载标记缺失")
    return target


def guard(show, anime, stage):
    path = root(show.kind)
    for other in (anime, stage):
        if _overlap(path, other):
            raise ValueError("视频库和暂存目录或番剧库重叠")
    if shutil.disk_usage(path).free < int(os.getenv("MIN_GIB", "5")) * 2**30:
        raise ValueError("磁盘空间不足")


def directory(show):
    path = root(show.kind)
    if show.kind != "av":
        path = path / (show.name + show.marker)
    if show.kind == "series":
        path /= f"Season {show.season:02}"
    if path.resolve() != path:
        raise ValueError("拒绝符号链接")
    return path


def video_file(path):
    if path.name.startswith(".") or path.suffix.lower() not in VIDEO:
        return False
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return S_ISREG(info.st_mode) and info.st_size > 0


def _stored_stem(stem):
    # Local discs count toward an existing copy. Do not strip a word from
    # the work title or relax the remote single-release policy.
    if (disc := _DISC.search(stem)) and (
        YEAR.search(stem, 0, disc.start()) or EPISODE.search(stem, 0, disc.start())
    ):
        return stem[: disc.start()] + stem[disc.end() :]
    return stem


def folder_keys(name):
    # These are index candidates, never proof of identity. Normalize before
    # looking for dates and episodes, just like the actual release matcher.
    text = normalize("NFKC", name)
    keys = {m[1].lower() + ":" + m[2].upper() for m in REFERENCE.finditer(text)}
    if keys:
        text = REFERENCE.sub(" ", text).rstrip(" []{}()")
    if episode := EPISODE.search(text):
        text = text[: episode.start()]
    for part in title_prefixes(text):
        keys.add(canonical(part))
        if suffix := _SEASON_SUFFIX.search(part):
            keys.add(canonical(part[: suffix.start()]))
        keys.update(canonical(part[: year.start()]) for year in YEAR.finditer(part))
    keys.discard("")
    return keys


def _local_identity(show, name, names):
    """Folders may omit the year. Explicit dates and identifiers must agree."""
    text = normalize("NFKC", name)
    tagged = reference_matches(show, text)
    if tagged is None or not text.isprintable() or EPISODE.search(text):
        return False
    clean = REFERENCE.sub(" ", text).rstrip(" []{}()")
    for part in title_prefixes(clean):
        if canonical(part) in names:
            return True
        if show.kind == "series" and (suffix := _SEASON_SUFFIX.search(part)):
            if _season(suffix[0]) != show.season:
                return False
            part = part[: suffix.start()]
            if canonical(part) in names:
                return True
        for year in YEAR.finditer(part):
            if canonical(part[: year.start()]) in names:
                return (not show.year or int(year[1]) == show.year) and safe_suffix(
                    show, part[year.end() :]
                )
    # A known local ID can survive a translation or an organizer rename.
    # It must not make a trailer or a differently dated film count as present.
    return (
        tagged
        and not UNSAFE.search(clean)
        and (
            not show.year
            or all(int(y[1]) in (show.year, 2160) for y in YEAR.finditer(clean))
        )
    )


def _local_episode(show, stem):
    if n := match(show, stem):
        return n
    # Season folders commonly contain just S02E03. Supply the already verified
    # folder's title only when the file does not claim a different work.
    text = normalize("NFKC", stem)
    if reference_matches(show, text) is None:
        return None
    for part in title_prefixes(REFERENCE.sub(" ", text)):
        token = EPISODE.search(part)
        if token and not canonical(part[: token.start()]):
            return match(show, f"{show.title} {part}")
    return None


def _season(name):
    text = normalize("NFKC", name)
    if label := SEASON.fullmatch(text):
        return int(label[1])
    if number := EPISODE.fullmatch(text + "第1集"):
        return episode_number(number)[0]
    return None


def series_files(folder, season):
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.name.startswith(".") or entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                if _season(entry.name) == season:
                    yield from Path(entry.path).iterdir()
            else:
                yield Path(entry.path)


def _series_inventory(show, folder, names):
    # Some releases are kept in an episode-specific folder. Its episode
    # must agree with the file as well as the subscription's season.
    expected = match(show, folder.name)
    if not expected and not _local_identity(show, folder.name, names):
        return
    for file in series_files(folder, show.season):
        if video_file(file) and (n := _local_episode(show, _stored_stem(file.stem))):
            if not expected or n == expected:
                yield n, file


_PRIVATE_EXTRA = re.compile(
    r"(?<![a-z0-9])(?:sample|extras?|trailer|teaser|preview|bonus|featurettes?)(?![a-z0-9])"
    r"|(?<![a-z0-9])(?:bangumi|bgm)(?:id)?[ :=_-]+\d+|预告|預告|予告|样片|樣片|花絮|特典",
    re.I,
)


def _private_number(name):
    # Preserve existing CD1/CD2 files. New download candidates have a stricter
    # single-release check in av.matches, but an existing split copy is not missing.
    text = normalize("NFKC", name)
    if _PRIVATE_EXTRA.search(text) or EPISODE.search(text) or REFERENCE.search(text):
        return None
    return av.extract(text)


def _revision(path):
    # A remounted or replaced directory can retain the same modification time.
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns


class LibraryIndex:
    def __init__(self, kind, path):
        self.entries = defaultdict(list)
        self.kind = kind
        self.revision = _revision(path)
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.name.startswith(".") or entry.is_symlink():
                    continue
                item = Path(entry.path)
                folder = entry.is_dir(follow_symlinks=False)
                if not folder and item.suffix.lower() not in VIDEO:
                    continue
                name = item.name if folder else item.stem
                if kind == "av":
                    if number := _private_number(name):
                        self.entries[number].append(item)
                else:
                    for key in folder_keys(name):
                        self.entries[key].append(item)

    def files(self, show):
        names = work_names(show) if show.kind != "av" else {show.title}
        keys = names | {show.ref}
        paths = {p for key in keys for p in self.entries.get(key, [])}
        for path in paths:
            # Recheck at use time: a cached directory can have become a link.
            if path.is_symlink():
                continue
            if show.kind == "av":
                for file in path.iterdir() if path.is_dir() else (path,):
                    if video_file(file) and (
                        _private_number(file.stem) == show.title
                        or _PRIVATE_PART.fullmatch(file.stem)
                    ):
                        yield 1, file
            elif not path.is_dir():
                if video_file(path) and (n := match(show, _stored_stem(path.stem))):
                    yield n, path
            elif show.kind == "series":
                yield from _series_inventory(show, path, names)
            elif _local_identity(show, path.name, names):
                for file in path.iterdir():
                    if video_file(file) and _local_identity(
                        show, _stored_stem(file.stem), names
                    ):
                        yield 1, file


def inventory(show, indexes=None):
    path = root(show.kind)
    indexes = {} if indexes is None else indexes
    cached = indexes.get(path)
    if not cached or cached.kind != show.kind or cached.revision != _revision(path):
        indexes[path] = LibraryIndex(show.kind, path)
    found = {}
    for n, file in indexes[path].files(show):
        found.setdefault(n, []).append(file)
    return found
