"""Bounded optical media reads and safe cleanup of failed exports."""

from types import SimpleNamespace

import pytest
from test_video_dvd import PGC, PGCI, B, clip, entry, image, put

from subscriptions.video import dvd
from subscriptions.video.dvd import iso, stream


def test_descriptor_terminator_and_matching_ifo_backup():
    data = bytearray(image())

    def catalogue():
        return iso.catalogue(
            lambda offset, size: bytes(data[offset : offset + size]), len(data)
        )

    pos = 21 * B
    while data[pos]:
        pos += data[pos]
    backup = entry(b"VIDEO_TS.BUP;1", 22, 2)
    data[pos : pos + len(backup)] = backup
    assert catalogue()["VIDEO_TS.BUP"].blocks == 2
    for block in range(17, 20):
        data[block * B : block * B + 7] = b"\2CD001\1"
    with pytest.raises(ValueError, match="卷描述符"):
        catalogue()


def test_command_table_header_cannot_overlap_programs():
    data = bytearray(image())
    data[PGC + 244 : PGC + 330] = data[PGC + 236 : PGC + 322]
    data[PGC + 236 : PGC + 244] = bytes(7) + b"\7"
    put(data, PGCI + 4, 345)
    for offset, value in [(228, 236), (230, 244), (232, 246), (234, 318)]:
        put(data, PGC + offset, value, 2)

    def inspect():
        return dvd.inspect(
            lambda offset, size: bytes(data[offset : offset + size]), len(data)
        )

    assert len(inspect()) == 2
    data[PGC + 243] = 15
    with pytest.raises(ValueError):
        inspect()


def test_audio_and_subpicture_streams_and_empty_probe_limit():
    pack = bytearray(clip(b"A")[2 * B :])
    pack[17] = 0xC1
    assert stream._pack(pack, False) == stream._AUDIO
    pack[17] = 0xBD
    pack[23] = 0x20
    assert stream._pack(pack, False) == 0
    disc = SimpleNamespace(ranges=lambda chapter: [(0, 0, 512)], navigation=set())
    calls = []

    def read(offset, size):
        calls.append(offset)
        return bytes(pack) * (size // B)

    with pytest.raises(ValueError):
        stream.transfer(read, disc, None)
    assert len(calls) == 8


def test_missing_incomplete_export_does_not_mask_error(tmp_path):
    target = tmp_path.resolve() / "demo.mpg"
    with pytest.raises(RuntimeError, match="interrupted"), dvd._exclusive(target):
        target.unlink()
        raise RuntimeError("interrupted")
    assert not target.exists()
