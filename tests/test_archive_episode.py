"""DVD labels, duplicate editions and timestamp recovery at the delivery boundary."""

import shutil
import subprocess
from time import monotonic
from types import SimpleNamespace

import pytest

from subscriptions import io
from subscriptions.video import delivery, dvd
from subscriptions.video.archive import episode

REFS = {"归来的故人": 1, "等待曙光": 2}


def test_title_must_be_standalone_or_have_the_matching_number():
    assert episode._read_card("不要再等待曙光了", REFS) is None
    assert episode._read_card("第 1 集  等待曙光", REFS) is None
    assert episode._read_card("第二集\n等 待 曙 光", REFS) == (2, True)
    assert episode._read_card("導演\n等待曙光", REFS) == (2, False)


@pytest.mark.parametrize(
    "frames,expected",
    [
        ([("001", "归来的故人"), ("001", "归来的故人")], None),
        ([("001", "归来的故人"), ("002", "归来的故人")], 1),
        ([("001", "归来的故人"), ("002", "第二集 等待曙光")], None),
        ([("001", "第二集 等待曙光")], 2),
    ],
)
def test_another_crop_is_not_another_instant(monkeypatch, tmp_path, frames, expected):
    def capture(src, path, region):
        key, value = frames[0 if region else -1]
        img = path / (key + ".png")
        img.write_text(value)
        return [img]

    monkeypatch.setattr(episode, "_frames", capture)
    monkeypatch.setattr(episode, "_run", lambda cmd, timeout: cmd[1].read_bytes())
    assert episode._identify(None, REFS, tmp_path, monotonic() + 20) == expected
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "second,expected",
    [("002", None), ("004", None), ("005", 2)],
)
def test_dense_frames_do_not_inflate_a_single_title(
    tmp_path, monkeypatch, second, expected
):
    def capture(src, path, region):
        if not region:
            return []
        return [path / "001.png", path / (second + ".png")]

    monkeypatch.setattr(episode, "_frames", capture)
    monkeypatch.setattr(episode, "_run", lambda *_: "等待曙光".encode())
    assert episode._identify(None, REFS, tmp_path, monotonic() + 20) == expected


@pytest.mark.parametrize("region,rate,count", [("crop", "2.0", 600), ("", "0.5", 150)])
def test_late_title_cards_keep_a_fixed_ocr_budget(
    monkeypatch, tmp_path, region, rate, count
):
    def sample(cmd, timeout):
        assert cmd[cmd.index("-vf") + 1].startswith(f"fps={rate},")
        assert cmd[cmd.index("-frames:v") + 1] == str(count)
        assert "-xerror" in cmd
        for i in range(1, count + 1):
            (tmp_path / f"{i:03d}.png").write_bytes(b"x" * (count - i + 1))

    monkeypatch.setattr(episode, "_run", sample)
    frames = episode._frames(tmp_path / "opening.mpg", tmp_path, region)
    assert len(frames) == 90
    assert int(frames[0].stem) == count


def test_does_not_guess_by_position_or_choose_duplicate_titles(tmp_path, monkeypatch):
    chapters = [SimpleNamespace(number=i, duration=1800) for i in (1, 2, 3, 4)]
    monkeypatch.setattr(dvd, "chapters", lambda _: chapters)
    monkeypatch.setattr(
        dvd, "opening", lambda iso, ch, file: file.write_text(str(ch.number))
    )
    monkeypatch.setattr(
        episode,
        "_identify",
        lambda path, *_: {1: 2, 2: 1, 3: 2, 4: None}[int(path.read_text())],
    )
    result = episode._index(tmp_path / "disc.iso", REFS, tmp_path)
    assert result == {1: chapters[1]}
    assert not list(tmp_path.iterdir())


def test_wrong_duration_cannot_authorize_publication(tmp_path, monkeypatch):
    monkeypatch.setattr(dvd, "extract", lambda *_: None)
    monkeypatch.setattr(episode, "_remux", lambda *_: None)
    with pytest.raises(delivery.UnusableRelease, match="时长"):
        episode._export(
            None,
            SimpleNamespace(duration=2400),
            tmp_path / "test.mkv",
            lambda *a, **kw: (480, 1200),
        )
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required"
)
def test_mux_rebuilds_missing_timestamps_and_is_reproducible(tmp_path):
    source = tmp_path / "chapter.vob"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=720x576:rate=25:duration=3",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=sample_rate=48000:channel_layout=stereo:d=3",
            "-target",
            "pal-dvd",
            "-bf",
            "2",
            "-c:a",
            "mp2",
            "-b:a",
            "192k",
            "-threads",
            "1",
            "-shortest",
            source,
        ],
        check=True,
        timeout=20,
    )
    left, right = tmp_path / "a.mkv", tmp_path / "b.mkv"
    episode._remux(source, left)
    episode._remux(source, right)
    assert left.read_bytes() == right.read_bytes()
    height, duration = io.probe(left, require_audio=True, with_duration=True)
    assert height == 576 and abs(duration - 3) < 0.15
    for stream in ("0:V:0", "0:a:0"):

        def digest(media):
            return subprocess.check_output(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-fflags",
                    "+genpts",
                    "-i",
                    media,
                    "-map",
                    stream,
                    "-c",
                    "copy",
                    "-f",
                    "hash",
                    "-hash",
                    "sha256",
                    "-",
                ],
                timeout=10,
            )

        assert digest(source) == digest(left)
