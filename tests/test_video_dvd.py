"""Offline DVD fixtures, including a real MPEG-PS encoder but no optical drive."""

import json
import subprocess
from dataclasses import replace

import pytest

from subscriptions.video import dvd

B = 2048
VMG, VTS, BODY = 24, 26, 32
TITLE = (VMG + 1) * B
PTT = (VTS + 1) * B
PGCI = (VTS + 2) * B
PGC = PGCI + 16
CELL = PGC + 238
ADT = (VTS + 3) * B
NAV = (VTS + 4) * B
PACK = bytes.fromhex("000001ba4400040004010189c3f8")


def put(data, pos, value, width=4):
    data[pos : pos + width] = value.to_bytes(width, "big")


def both(data, pos, value, width=4):
    data[pos : pos + width] = value.to_bytes(width, "little")
    put(data, pos + width, value, width)


def entry(name, start, count, folder=False):
    row = bytearray(33 + len(name) + (len(name) % 2 == 0))
    row[0] = len(row)
    both(row, 2, start)
    both(row, 10, count * B)
    row[25] = 2 if folder else 0
    both(row, 28, 1, 2)
    row[32] = len(name)
    row[33 : 33 + len(name)] = name
    return row


def clip(color):
    nav = bytearray(B)
    nav[:14] = PACK
    nav[14:20] = b"\0\0\1\xbb\0\x12"
    nav[38:45] = b"\0\0\1\xbf\x03\xd4\0"
    nav[1024:1031] = b"\0\0\1\xbf\x03\xfa\1"

    def pack(stream):
        header = PACK + b"\0\0\1" + bytes([stream]) + b"\x07\xec\x80\0\0\x80"
        return header + color * (B - len(header))

    return bytes(nav) + pack(0xE0) + pack(0xBD)


def image(first=None):
    # The second PTT combines two cells across a gap between physical VOBs.
    cells = [first or clip(b"A"), clip(b"B"), clip(b"C")]
    data = b"".join(cells)
    count = len(data) // B
    split = len(cells[0]) // B + 2
    iso = bytearray((BODY + count + 1) * B)
    header = memoryview(iso)[16 * B : 17 * B]
    header[:7] = b"\1CD001\1"
    both(header, 80, len(iso) // B)
    for pos, value in ((120, 1), (124, 1), (128, B)):
        both(header, pos, value, 2)
    header[156:190] = entry(b"\0", 20, 1, True)
    iso[17 * B : 17 * B + 7] = b"\xffCD001\1"

    def directory(block, *files):
        rows = entry(b"\0", block, 1, True) + entry(b"\1", 20, 1, True)
        rows += b"".join(files)
        iso[block * B : block * B + len(rows)] = rows

    directory(20, entry(b"VIDEO_TS", 21, 1, True))
    directory(
        21,
        entry(b"VIDEO_TS.IFO;1", VMG, 2),
        entry(b"VTS_01_0.IFO;1", VTS, 5),
        entry(b"VTS_01_1.VOB;1", BODY, split),
        entry(b"VTS_01_2.VOB;1", BODY + split + 1, count - split),
    )
    iso[BODY * B : (BODY + split) * B] = data[: split * B]
    iso[(BODY + split) * B : (BODY + split + 1) * B] = b"!" * B
    iso[(BODY + split + 1) * B :] = data[split * B :]

    vmg = memoryview(iso)[VMG * B : VTS * B]
    vmg[:12] = b"DVDVIDEO-VMG"
    put(vmg, 12, 3)
    put(vmg, 28, 1)
    put(vmg, 62, 1, 2)
    put(vmg, 196, 1)
    put(iso, TITLE, 1, 2)
    put(iso, TITLE + 4, 19)
    iso[TITLE + 9] = 1
    put(iso, TITLE + 10, 2, 2)
    iso[TITLE + 14 : TITLE + 16] = b"\1\1"
    put(iso, TITLE + 16, 4)
    vts = memoryview(iso)[VTS * B : (VTS + 5) * B]
    vts[:12] = b"DVDVIDEO-VTS"
    put(vts, 12, count + 9)
    put(vts, 28, 4)
    put(vts, 514, 1, 2)
    for pos, value in ((196, 5), (200, 1), (204, 2), (224, 3), (228, 4)):
        put(vts, pos, value)
    for pos, length in ((PTT, 20), (PGCI, 338), (ADT, 44)):
        put(iso, pos, 1, 2)
        put(iso, pos + 4, length - 1)
    put(iso, PTT + 8, 12)
    put(iso, PTT + 12, 0x00010001)
    put(iso, PTT + 16, 0x00010002)
    iso[PGCI + 8] = 0x81
    put(iso, PGCI + 12, 16)
    iso[PGC + 2 : PGC + 8] = b"\2\3\0\0\6\x40"
    for pos, value in ((230, 236), (232, 238), (234, 310)):
        put(iso, PGC + pos, value, 2)
    iso[PGC + 236 : PGC + 238] = b"\1\2"

    marks, start = [], 0
    for i, content in enumerate(cells):
        end = start + len(content) // B
        marks.extend(n for n in range(start, end) if data[n * B + 17] == 0xBB)
        offset = CELL + i * 24
        iso[offset + 4 : offset + 8] = b"\0\0\2\x40"
        put(iso, offset + 8, start)
        put(iso, offset + 16, marks[-1])
        put(iso, offset + 20, end - 1)
        put(iso, PGC + 310 + i * 4, 0x10001 + i)
        put(iso, ADT + 8 + i * 12, 0x10100 + 256 * i)
        put(iso, ADT + 12 + i * 12, start)
        put(iso, ADT + 16 + i * 12, end - 1)
        start = end
    put(iso, NAV, 4 * len(marks) + 3)
    for i, sector in enumerate(marks):
        put(iso, NAV + 4 + i * 4, sector)
    return bytes(iso)


def test_inspect_reads_only_the_catalogue_and_ifos_and_extract_skips_physical_gaps(
    tmp_path,
):
    data = image()
    calls = []

    def metadata(offset, length):
        assert 0 <= offset < offset + length <= BODY * B
        calls.append((offset, length))
        return data[offset : offset + length]

    candidates = dvd.inspect(metadata, len(data))
    assert len(calls) == 6
    assert [(c.number, c.duration, c.size) for c in candidates] == [
        (1, 2.0, 3 * B),
        (2, 4.0, 6 * B),
    ]
    src, out = tmp_path / "input.iso", tmp_path / "exclusive.mpg"
    src.write_bytes(data)
    assert candidates == dvd.chapters(src)
    dvd.extract(src, candidates[1], out)
    assert out.read_bytes() == clip(b"B") + clip(b"C")
    assert out.stat().st_mode & 0o777 == 0o600
    assert src.read_bytes() == data


def test_opening_rejects_a_budget_smaller_than_one_video_unit(tmp_path, monkeypatch):
    src, out = tmp_path / "input.iso", tmp_path / "opening.mpg"
    src.write_bytes(image())
    chapter = dvd.chapters(src)[1]
    monkeypatch.setattr(dvd, "_OPENING_SECTORS", 2)
    with pytest.raises(ValueError):
        dvd.opening(src, chapter, out)
    assert not out.exists()


def test_opening_ends_on_a_navigation_boundary_across_vobs(tmp_path, monkeypatch):
    src, out = tmp_path / "input.iso", tmp_path / "opening.mpg"
    data = bytearray(image())
    # The second chapter starts at logical sector 3 and spans a physical gap.
    # Keep its final protected audio pack outside the reduced preview budget.
    data[-B + 20] |= 0x30
    src.write_bytes(data)
    chapter = dvd.inspect(lambda n, k: bytes(data[n : n + k]), len(data))[1]
    assert dvd._OPENING_SECTORS * B == 160 * 1024**2
    monkeypatch.setattr(dvd, "_OPENING_SECTORS", 5)
    pread = dvd.os.pread
    reads = []

    def track(fd, length, offset):
        if offset >= BODY * B:
            reads.append((offset // B, length // B))
        return pread(fd, length, offset)

    monkeypatch.setattr(dvd.os, "pread", track)
    dvd.opening(src, chapter, out)
    assert reads == [(BODY + 3, 2), (BODY + 6, 1)]
    assert out.read_bytes() == clip(b"B")
    assert out.stat().st_mode & 0o777 == 0o600
    assert chapter.size == 6 * B
    full = tmp_path / "chapter.mpg"
    with pytest.raises(ValueError, match="加密"):
        dvd.extract(src, chapter, full)
    assert not full.exists() and src.read_bytes() == data


def test_ntsc_frame_durations_accumulate_as_rationals():
    data = bytearray(image())
    for i in range(3):
        data[CELL + i * 24 + 7] = 0xC1
    data[PGC + 7] = 0xC3
    parts = dvd.inspect(lambda n, k: bytes(data[n : n + k]), len(data))
    assert parts[0].duration == pytest.approx(2 + 1001 / 30000)
    assert parts[1].duration == pytest.approx(4 + 2002 / 30000)


@pytest.mark.parametrize(
    "pos,value",
    [
        (16 * B + 1, 0),
        (16 * B + 84, 1),  # conflicting endian copies
        (16 * B + 128, 1),
        (17 * B, 1),  # conflicting primary volumes
        (20 * B + 68, 255),
        (21 * B + 68 + 25, 0x80),  # multi-extent record
        (VMG * B, 0),
        (VMG * B + 63, 2),
        (TITLE + 1, 2),
        (TITLE + 8, 0x40),
        (TITLE + 9, 2),
        (TITLE + 15, 2),
        (VTS * B + 200, 0xFF),
        (VTS * B + 515, 0),
        (PTT + 19, 1),
        (PGCI + 1, 2),
        (PGCI + 9, 0x10),
        (PGCI + 15, 0xFF),
        (PGC + 3, 2),
        (PGC + 6, 0x42),
        (PGC + 162, 1),
        (PGC + 229, 236),  # command table overlaps the program map
        (PGC + 230, 0xFF),
        (PGC + 237, 1),
        (CELL, 0x10),  # angle
        (CELL, 4),  # interleaved
        (CELL + 3, 1),  # VM cell command
        (CELL + 4, 0xFA),
        (CELL + 5, 0x60),
        (CELL + 7, 0x65),
        (CELL + 11, 1),
        (CELL + 23, 3),
        (ADT + 19, 9),
        (NAV + 11, 0),
    ],
)
def test_reject_inconsistent_bounds_and_non_linear_titles(pos, value):
    data = bytearray(image())
    data[pos] = value
    with pytest.raises(ValueError):
        dvd.inspect(lambda n, k: bytes(data[n : n + k]), len(data))


@pytest.mark.parametrize(
    "new", [b"VTS_01_1.VOB;1", b"VTS_01_3.VOB;1", b"VTS_02_1.VOB;1"]
)
def test_duplicate_missing_and_additional_sets_are_rejected(new):
    data = image().replace(b"VTS_01_2.VOB;1", new)
    with pytest.raises(ValueError):
        dvd.inspect(lambda n, k: data[n : n + k], len(data))


def test_short_or_excessive_reads_fail_closed():
    data = image()
    for size in (0, True, len(data) - 1, len(data) + B, 10 * 1024**3):
        with pytest.raises(ValueError):
            dvd.inspect(lambda n, k: data[n : n + k], size)
    for delta in (-1, 1):
        with pytest.raises(ValueError):
            dvd.inspect(lambda n, k: data[n : n + k + delta], len(data))


@pytest.mark.parametrize("copy", [dvd.extract, dvd.opening])
def test_reject_scrambled_and_malformed_packs_even_after_the_initial_probe(
    tmp_path, copy
):
    src, out = tmp_path / "input.iso", tmp_path / "temporary.mpg"
    data = bytearray(image(clip(b"X") * 190))
    # A protected PES appears only after the first batch was written.
    data[(BODY + 550) * B + 20] |= 0x30
    src.write_bytes(data)
    chapter = dvd.chapters(src)[0]
    with pytest.raises(ValueError, match="加密"):
        copy(src, chapter, out)
    assert not out.exists() and src.read_bytes() == data


@pytest.mark.parametrize(
    "pos,value", [(0, 1), (38, 1), (B + 19, 255), (B + 20, 0x90), (B + 22, 0)]
)
def test_probe_rejects_bad_ps_packs(tmp_path, pos, value):
    data = bytearray(image())
    data[BODY * B + pos] = value
    if pos == B + 22:
        data[(BODY + 1) * B + 21] = 0x80
    src = tmp_path / "input.iso"
    src.write_bytes(data)
    with pytest.raises(ValueError):
        dvd.chapters(src)


@pytest.mark.parametrize("copy", [dvd.extract, dvd.opening])
def test_extract_does_not_follow_links_overwrite_or_trust_foreign_chapters(
    tmp_path, copy
):
    data = image()
    src, out = tmp_path / "input.iso", tmp_path / "temporary.mpg"
    src.write_bytes(data)
    chapter = dvd.chapters(src)[0]
    link = tmp_path / "link.iso"
    link.symlink_to(src)
    with pytest.raises(ValueError):
        dvd.chapters(link)
    with pytest.raises(FileExistsError):
        copy(src, chapter, link)
    assert link.is_symlink()
    out.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        copy(src, chapter, out)
    assert out.read_bytes() == b"existing"
    out.unlink()
    for changed in (replace(chapter, number=2), replace(chapter, last_sector=500)):
        with pytest.raises(ValueError):
            copy(src, changed, out)
        assert not out.exists()
    replacement = tmp_path / "second.iso"
    replacement.write_bytes(data)
    with pytest.raises(ValueError):
        copy(replacement, chapter, out)
    assert not out.exists() and src.read_bytes() == data


def test_failed_export_never_unlinks_a_concurrent_replacement(tmp_path, monkeypatch):
    src, out = tmp_path / "input.iso", tmp_path / "temporary.mpg"
    src.write_bytes(image())
    chapter = dvd.chapters(src)[0]

    def swap(*args):
        out.unlink()
        out.write_bytes(b"existing")
        raise ValueError("interrupted")

    monkeypatch.setattr(dvd, "transfer", swap)
    with pytest.raises(ValueError, match="interrupted"):
        dvd.extract(src, chapter, out)
    assert out.read_bytes() == b"existing"


@pytest.mark.parametrize("copy", [dvd.extract, dvd.opening])
def test_changing_the_source_during_copy_removes_only_the_incomplete_output(
    tmp_path, monkeypatch, copy
):
    src, out = tmp_path / "input.iso", tmp_path / "temporary.mpg"
    src.write_bytes(image())
    chapter = dvd.chapters(src)[0]
    original = dvd.transfer

    def swap(*args):
        original(*args)
        newer = tmp_path / "replacement.iso"
        newer.write_bytes(b"other")
        newer.replace(src)

    monkeypatch.setattr(dvd, "transfer", swap)
    with pytest.raises(ValueError):
        copy(src, chapter, out)
    assert src.read_bytes() == b"other" and not out.exists()


def test_parent_links_never_redirect_an_image_or_output(tmp_path):
    src = tmp_path / "input.iso"
    src.write_bytes(image())
    linked = tmp_path / "linked"
    linked.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(OSError):
        dvd.chapters(linked / src.name)
    with pytest.raises(OSError):
        dvd.extract(src, dvd.chapters(src)[0], linked / "tmp.mpg")
    assert not (tmp_path / "tmp.mpg").exists()


@pytest.mark.parametrize("copy", [dvd.extract, dvd.opening])
def test_missing_audio_blocks_extraction(tmp_path, copy):
    src, out = tmp_path / "input.iso", tmp_path / "temporary.mpg"
    data = bytearray(image())
    data[(BODY + 2) * B + 17] = 0xBE
    src.write_bytes(data)
    with pytest.raises(ValueError):
        copy(src, dvd.chapters(src)[0], out)
    assert not out.exists()


def test_native_mpeg_ps_round_trip_preserves_playable_audio_video(tmp_path):
    raw, src, out = (
        tmp_path / "raw.vob",
        tmp_path / "input.iso",
        tmp_path / "chapter.mpg",
    )
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=teal:size=720x576:rate=25:duration=2",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=sample_rate=48000:channel_layout=stereo:d=2",
            "-target",
            "pal-dvd",
            "-threads",
            "1",
            "-shortest",
            str(raw),
        ],
        timeout=20,
        check=True,
    )
    src.write_bytes(image(raw.read_bytes()))
    chapter = dvd.chapters(src)[0]
    opening = tmp_path / "opening.mpg"
    dvd.opening(src, chapter, opening)
    dvd.extract(src, chapter, out)
    assert opening.read_bytes() == out.read_bytes()
    assert out.read_bytes() == raw.read_bytes()
    info = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-of",
            "json",
            "-show_entries",
            "stream=codec_type",
            str(out),
        ],
        timeout=15,
    )
    assert {s["codec_type"] for s in json.loads(info)["streams"]} >= {"video", "audio"}
