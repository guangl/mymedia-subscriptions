"""Read one clear DVD title from a regular local ISO, without mounting it."""

import os
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from stat import S_ISREG

from .ifo import Chapter, inspect, parse
from .iso import BLOCK, require
from .stream import transfer

__all__ = ("Chapter", "chapters", "extract", "inspect", "opening")

_OPENING_SECTORS = 160 * 1024**2 // BLOCK


def _identity(info):
    require(S_ISREG(info.st_mode))
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def _parent(path):
    # Keep the directory pinned through the operation, including cleanup.
    require(path.name and ".." not in path.parts)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags)
    try:
        for name in path.parts[1:-1]:
            child = os.open(name, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory
    finally:
        os.close(directory)


@contextmanager
def _image(path):
    path = Path(path).absolute()
    with _parent(path) as directory:
        original = _identity(
            os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        )
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(path.name, flags, dir_fd=directory)
        try:
            require(_identity(os.fstat(fd)) == original)

            def reader(offset, length):
                return os.pread(fd, length, offset)

            yield reader, parse(reader, original[2]), original
            require(_identity(os.fstat(fd)) == original == _identity(path.lstat()))
        finally:
            os.close(fd)


@contextmanager
def _exclusive(path):
    path = Path(path).absolute()
    with _parent(path) as directory:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(path.name, flags, 0o600, dir_fd=directory)
        created = os.fstat(fd)
        try:
            with os.fdopen(fd, "wb", closefd=False) as target:
                yield target
                target.flush()
                require(os.path.samestat(created, path.lstat()))
                current = os.fstat(fd)
                require(current.st_nlink == 1 and current.st_size == target.tell())
        except BaseException:
            try:
                current = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                if os.path.samestat(created, current):
                    os.unlink(path.name, dir_fd=directory)
            except FileNotFoundError:
                pass
            raise
        finally:
            os.close(fd)


def chapters(path: Path) -> list[Chapter]:
    """Read the title map and check the initial packs of each chapter."""
    with _image(path) as (reader, disc, original):
        for chapter in disc.chapters:
            transfer(reader, disc, chapter)
        return [replace(chapter, _source=original) for chapter in disc.chapters]


def _copy(path, chapter, target, *, preview):
    require(type(chapter) is Chapter and type(chapter.number) is int)
    with _exclusive(target) as output, _image(path) as (reader, disc, original):
        require(chapter._source in (None, original))
        require(1 <= chapter.number <= len(disc.chapters))
        current = disc.chapters[chapter.number - 1]
        require(chapter == current)
        # Bound the logical range only after verifying the complete chapter.
        if preview and current.size > _OPENING_SECTORS * BLOCK:
            # A sector boundary can bisect a video frame. End the preview
            # just before a navigation pack, at a complete video object unit.
            first = current.first_sector
            limit = first + _OPENING_SECTORS
            stop = max((n for n in disc.navigation if first < n <= limit), default=0)
            require(stop > first)
            current = replace(current, last_sector=stop - 1)
        transfer(reader, disc, current, output)


def extract(path: Path, chapter: Chapter, target: Path) -> None:
    """Copy one revalidated chapter to a new private temporary file, or remove it."""
    _copy(path, chapter, target, preview=False)


def opening(path: Path, chapter: Chapter, target: Path) -> None:
    """Verify and copy up to 160 MiB for identification. Delivery requires extract()."""
    _copy(path, chapter, target, preview=True)
