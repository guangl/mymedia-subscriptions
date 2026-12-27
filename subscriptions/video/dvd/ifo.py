"""Accept a single linear DVD-Video title with one PGC and explicit PTTs."""

from bisect import bisect_left
from dataclasses import dataclass, field
from hashlib import sha256
from struct import iter_unpack

from .iso import BLOCK, Extent, Reader, catalogue, read, require


@dataclass(frozen=True, slots=True)
class Chapter:
    """A one-based DVD chapter, never an inferred episode number."""

    number: int
    duration: float
    first_sector: int
    last_sector: int
    _layout: bytes = field(repr=False)
    _source: tuple | None = field(default=None, compare=False, repr=False)

    @property
    def size(self):
        return (self.last_sector - self.first_sector + 1) * BLOCK


@dataclass(frozen=True, slots=True)
class Disc:
    chapters: tuple[Chapter, ...]
    parts: tuple[Extent, ...]
    navigation: frozenset[int]

    def ranges(self, chapter):
        # IFO sectors count only title content. ISO gaps, IFOs and menu VOBs
        # never contribute bytes to this address space.
        base = 0
        for part in self.parts:
            start = max(chapter.first_sector, base)
            end = min(chapter.last_sector + 1, base + part.blocks)
            if start < end:
                yield start, part.start + start - base, end - start
            base += part.blocks


def _u(data, offset, width=4):
    require(0 <= offset <= len(data) - width)
    return int.from_bytes(data[offset : offset + width], "big")


def _table(data, pointer, *, map_only=False):
    offset = _u(data, pointer) * BLOCK
    size = _u(data, offset if map_only else offset + 4) + 1
    require(BLOCK <= offset and 8 <= size <= len(data) - offset)
    return data[offset : offset + size]


def _decimal(value):
    hi, lo = divmod(value, 16)
    require(hi < 10 and lo < 10)
    return hi * 10 + lo


def _ticks(time):
    hours, minutes, seconds = map(_decimal, time[:3])
    rate, digits = divmod(time[3], 64)
    frame = _decimal(digits)
    require(minutes < 60 and seconds < 60 and rate in (1, 3))
    require(frame < (25 if rate == 1 else 30))
    # PAL is 25 fps, NTSC is 30000/1001 fps. Avoid accumulating float error.
    return ((hours * 60 + minutes) * 60 + seconds) * 90000 + frame * (
        3600 if rate == 1 else 3003
    )


def _programs(vmg, vts):
    titles = _table(vmg, 196)
    require(_u(vmg, 62, 2) == 1 and _u(titles, 0, 2) == 1 and len(titles) == 20)
    # No random/multi-PGC titles, cell commands, alternate angles or titles.
    require(not titles[8] & 0xE0 and titles[9] == 1 and titles[14:16] == b"\1\1")
    require(_u(titles, 16) == _u(vmg, 12) + 1)
    count = _u(titles, 10, 2)
    require(1 <= count <= 99)
    ptt = _table(vts, 200)
    require(_u(ptt, 0, 2) == 1 and _u(ptt, 8) == 12 and len(ptt) == 12 + 4 * count)
    for i in range(count):
        require(_u(ptt, 12 + i * 4, 2) == 1 and _u(ptt, 14 + i * 4, 2) == i + 1)
    pgci = _table(vts, 204)
    require(_u(pgci, 0, 2) == 1 and len(pgci) >= 16 + 236)
    require(pgci[8] in (1, 129) and pgci[9] == 0 and _u(pgci, 12) == 16)
    pgc = pgci[16:]
    require(pgc[2] == count <= pgc[3] and not any(pgc[156:164]))
    cmds, programs, cells, positions = (_u(pgc, i, 2) for i in range(228, 236, 2))
    require(236 <= programs and programs + count <= cells)
    require(cells + pgc[3] * 24 <= positions and positions + pgc[3] * 4 <= len(pgc))
    if cmds:
        require(236 <= cmds <= programs - 8 and not _u(pgc, cmds + 4, 2))
        # Only check bounds. No DVD virtual-machine instruction is executed.
        command_bytes = 8 * (1 + _u(pgc, cmds, 2) + _u(pgc, cmds + 2, 2))
        require(command_bytes == _u(pgc, cmds + 6, 2) + 1)
        require(cmds + command_bytes <= programs)
    starts = list(pgc[programs : programs + count]) + [pgc[3] + 1]
    require(starts[0] == 1 and all(a < b for a, b in zip(starts, starts[1:])))
    return pgc, starts, cells, positions


def _cells(vts, pgc, cells, positions, sectors):
    addresses = _table(vts, 224)
    require(len(addresses) == 8 + pgc[3] * 12)
    nav = _table(vts, 228, map_only=True)
    require(len(nav) % 4 == 0 and len(nav) <= 1024**2)
    marks = [n for (n,) in iter_unpack(">I", nav[4:])]
    require(marks[0] == 0 and marks[-1] < sectors)
    require(all(a < b for a, b in zip(marks, marks[1:])))
    offsets, elapsed = [0], [0]
    identifiers = set()
    for i in range(pgc[3]):
        pos = positions + 4 * i
        key = (_u(pgc, pos, 2), pgc[pos + 3])
        require(key not in identifiers and all(key) and not pgc[pos + 2])
        identifiers.add(key)
        record = 8 + 12 * i
        require(key == (_u(addresses, record, 2), addresses[record + 2]))
        cell = pgc[cells + i * 24 : cells + (i + 1) * 24]
        # Permit ordinary seamless playback and clock resets, never interleaved
        # angle blocks, still frames, restricted cells or cell commands.
        require(not cell[0] & ~0x0A and not any(cell[1:4]) and not _u(cell, 12))
        first, last_nav, last = (_u(cell, j) for j in (8, 16, 20))
        require(first == offsets[-1] and first <= last_nav <= last < sectors)
        require(
            first == _u(addresses, record + 4) and last == _u(addresses, record + 8)
        )
        index = bisect_left(marks, first)
        require(index < len(marks) and marks[index] == first)
        require(marks[bisect_left(marks, last + 1) - 1] == last_nav)
        ticks = _ticks(cell[4:8])
        require(ticks > 0 and cell[7] >> 6 == pgc[7] >> 6)
        offsets.append(last + 1)
        elapsed.append(elapsed[-1] + ticks)
    require(_u(addresses, 0, 2) == len({vob for vob, _ in identifiers}))
    require(offsets[-1] == sectors and abs(_ticks(pgc[4:8]) - elapsed[-1]) <= 3600)
    return offsets, elapsed, frozenset(marks)


def parse(reader: Reader, size: int) -> Disc:
    files = catalogue(reader, size)
    names = sorted(
        n
        for n in files
        if n.startswith("VTS_01_") and n.endswith(".VOB") and n != "VTS_01_0.VOB"
    )
    require(names == [f"VTS_01_{i}.VOB" for i in range(1, len(names) + 1)])
    parts = tuple(files[n] for n in names)
    sectors = sum(part.blocks for part in parts)

    def metadata(name, signature):
        extent = files[name + ".IFO"]
        data = read(reader, extent.start * BLOCK, extent.blocks * BLOCK)
        require(data[:12] == signature and _u(data, 28) + 1 == extent.blocks)
        return data

    vmg = metadata("VIDEO_TS", b"DVDVIDEO-VMG")
    vts = metadata("VTS_01_0", b"DVDVIDEO-VTS")
    manager_menu = files.get("VIDEO_TS.VOB")
    manager_size = len(vmg) // BLOCK * 2 + (manager_menu.blocks if manager_menu else 0)
    require(_u(vmg, 12) + 1 == manager_size)
    require(0 < _u(vts, 200) < _u(vts, 204) < _u(vts, 224) < _u(vts, 228))
    require(1 <= _u(vts, 514, 2) <= 8)
    menu = files.get("VTS_01_0.VOB")
    require(_u(vts, 196) == len(vts) // BLOCK + (menu.blocks if menu else 0))
    require(_u(vts, 12) + 1 == _u(vts, 196) + sectors + len(vts) // BLOCK)
    pgc, starts, cells, positions = _programs(vmg, vts)
    offsets, elapsed, marks = _cells(vts, pgc, cells, positions, sectors)
    fingerprint = sha256(vmg + vts)
    fingerprint.update(size.to_bytes(8, "big"))
    for part in parts:
        fingerprint.update(
            part.start.to_bytes(4, "big") + part.blocks.to_bytes(4, "big")
        )
    layout = fingerprint.digest()
    chapters = tuple(
        Chapter(
            i,
            (elapsed[stop - 1] - elapsed[start - 1]) / 90000,
            offsets[start - 1],
            offsets[stop - 1] - 1,
            layout,
        )
        for i, (start, stop) in enumerate(zip(starts, starts[1:]), 1)
    )
    return Disc(chapters, parts, marks)


def inspect(read_at: Reader, size: int) -> list[Chapter]:
    """Return metadata candidates only. No VOB content is read or certified."""
    return list(parse(read_at, size).chapters)
