"""Read a bounded ISO9660 primary directory. No mounts, paths or UDF traversal."""

import re
from collections.abc import Callable
from dataclasses import dataclass

BLOCK = 2048
Reader = Callable[[int, int], bytes]
_NAME = re.compile(rb"[A-Z0-9_]{1,31}(?:\.[A-Z0-9_]{1,15})?(?:;1)?")


def require(condition):
    if not condition:
        raise ValueError("DVD 结构异常或不支持")


def read(reader, offset, length):
    data = reader(offset, length)
    require(isinstance(data, bytes) and len(data) == length)
    return data


@dataclass(frozen=True, slots=True)
class Extent:
    start: int
    blocks: int
    directory: bool = False

    @property
    def end(self):
        return self.start + self.blocks


def _both(data, offset, width):
    a = int.from_bytes(data[offset : offset + width], "little")
    b = int.from_bytes(data[offset + width : offset + 2 * width], "big")
    require(a == b)
    return a


def _record(data, sectors, sequence):
    require(len(data) >= 34 and data[0] == len(data) and data[1] == 0)
    start = _both(data, 2, 4)
    size = _both(data, 10, 4)
    require(size and size % BLOCK == 0 and 16 < start < sectors)
    require(data[25] in (0, 2) and not any(data[26:28]))
    require(_both(data, 28, 2) == sequence)
    # Do not interpret system-use extensions such as Rock Ridge symlinks.
    length = data[32]
    require(length and 33 + length + (length % 2 == 0) == len(data))
    name = data[33 : 33 + length]
    entry = Extent(start, size // BLOCK, data[25] == 2)
    require(entry.end <= sectors)
    return name, entry


def _directory(reader, folder, parent, sectors, sequence):
    require(folder.directory and folder.blocks <= 128)
    data = read(reader, folder.start * BLOCK, folder.blocks * BLOCK)
    entries = {}
    for base in range(0, len(data), BLOCK):
        pos, end = base, base + BLOCK
        while pos < end and data[pos]:
            stop = pos + data[pos]
            require(stop <= end)
            raw, extent = _record(data[pos:stop], sectors, sequence)
            pos = stop
            if raw in (b"\0", b"\1"):
                name = raw.decode("ascii")
            else:
                require(_NAME.fullmatch(raw))
                name = raw.removesuffix(b";1").decode("ascii")
            require(name not in entries)
            entries[name] = extent
        require(not any(data[pos:end]))
    # A few authored discs point both special records at the same directory.
    # Neither special entry is traversed.
    require(entries.pop("\0", None) == folder)
    require(entries.pop("\1", None) in (parent, folder))
    return entries


def _disjoint(descriptor_end, extents):
    last = descriptor_end
    for extent in sorted(extents, key=lambda entry: entry.start):
        require(extent.start >= last)
        last = extent.end


def catalogue(reader: Reader, size: int) -> dict[str, Extent]:
    require(
        type(size) is int and 20 * BLOCK <= size <= 9 * 1024**3 and size % BLOCK == 0
    )
    sectors = size // BLOCK
    # Only the primary ISO tree is authoritative. Never switch to a different
    # filesystem or continue looking for a damaged volume descriptor.
    primary = read(reader, 16 * BLOCK, BLOCK)
    require(primary[:7] == b"\1CD001\1")
    require(_both(primary, 80, 4) == sectors and _both(primary, 128, 2) == BLOCK)
    sequence = _both(primary, 124, 2)
    require(_both(primary, 120, 2) == 1 and sequence in (0, 1))
    name, root = _record(primary[156:190], sectors, sequence)
    require(name == b"\0" and root.directory)
    for block in range(17, min(root.start, 32)):
        descriptor = read(reader, block * BLOCK, BLOCK)
        require(descriptor[1:6] == b"CD001")
        if descriptor[0] == 255:
            # Some ISO mastering tools leave the end record's version zero.
            require(descriptor[6] in (0, 1))
            break
        require(descriptor[0] == 2 and descriptor[6] == 1)
    else:
        raise ValueError("DVD 卷描述符不完整")
    entries = _directory(reader, root, root, sectors, sequence)
    require("VIDEO_TS" in entries and entries.keys() <= {"VIDEO_TS", "AUDIO_TS"})
    require(all(entry.directory for entry in entries.values()))
    _disjoint(block + 1, [root, *entries.values()])
    files = _directory(reader, entries["VIDEO_TS"], root, sectors, sequence)
    require(all(not entry.directory for entry in files.values()))
    _disjoint(block + 1, [root, *entries.values(), *files.values()])
    require({"VIDEO_TS.IFO", "VTS_01_0.IFO", "VTS_01_1.VOB"} <= files.keys())
    require(
        all(
            re.fullmatch(
                r"(?:VIDEO_TS|VTS_01_0)\.(?:IFO|BUP|VOB)|VTS_01_[1-9]\.VOB", name
            )
            for name in files
        )
    )
    for prefix in ("VIDEO_TS", "VTS_01_0"):
        length = files[prefix + ".IFO"].blocks
        require(length <= 1024)
        if prefix + ".BUP" in files:
            require(files[prefix + ".BUP"].blocks == length)
    return files
