"""Exercise the narrow two-MP4 handoff with generated media and an offline qB."""

import json
import logging
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from test_recovery import Fixture

from subscriptions import io
from subscriptions.video.state import public_state

CODE = "ZZZ-005"
NOTICE = "站点导航请认准最新入口www.12345.com以防地址变更"
MIB = 1024**2


def generate(path, duration, *, audio=True):
    # A few solid frames are enough to produce a long, probeable MP4.
    rate = "1/600" if duration >= 600 else "1"
    if isinstance(duration, float):
        rate = "25"
    command = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c=teal:size=64x64:rate={rate}:duration={duration}",
    ]
    if audio:
        command.extend(
            [
                "-f",
                "lavfi",
                "-i",
                f"anullsrc=sample_rate=8000:channel_layout=mono:d={duration}",
                "-c:a",
                "aac",
            ]
        )
    subprocess.run(
        [
            *command,
            "-c:v",
            "mpeg4",
            "-threads",
            "1",
            "-movflags",
            "+faststart",
            str(path),
        ],
        timeout=20,
        check=True,
    )
    return path


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    root = tmp_path_factory.mktemp("generated")
    return (
        generate(root / "long.mp4", 3000),
        generate(root / "short.mp4", 12),
    )


def pad(path, size):
    # Sparse padding exercises the byte thresholds without storing a huge film.
    with path.open("ab") as handle:
        handle.truncate(size)


@pytest.fixture
def release(tmp_path, monkeypatch, media):
    box = Fixture(tmp_path, monkeypatch)
    try:
        box.submit("av", count=1)
        box.remote[box.old].update(state="stalledUP", progress=1, amount_left=0)
        folder = io.STAGE / box.old / f"[fixture] {CODE}-C"
        folder.mkdir(parents=True)
        main = folder / f"{CODE}-C.1080p.mp4"
        clip = folder / f"{NOTICE}.mp4"
        shutil.copyfile(media[0], main)
        shutil.copyfile(media[1], clip)
        pad(main, 768 * MIB)
        pad(clip, 384 * 1024)
        yield SimpleNamespace(box=box, main=main, clip=clip, folder=folder)
    finally:
        box.qb.client.close()


def test_only_feature_and_its_captions_are_published(release, caplog):
    box, main, clip = release.box, release.main, release.clip
    main.with_suffix(".chs.srt").write_text("feature")
    clip.with_suffix(".chs.srt").write_text("notice")
    (release.folder / "English.srt").write_text("ambiguous")
    sources = {p: io.identity(p) for p in release.folder.iterdir()}
    with caplog.at_level(logging.INFO):
        box.sync()
    dest = io.directory(box.show) / f"{CODE}.mp4"
    caption = dest.with_suffix(".chs.srt")
    assert set(dest.parent.iterdir()) == {dest, caption, dest.parent / io.MARKER}
    assert caption.read_text() == "feature"
    assert io.probe(dest, require_audio=True, with_duration=True) == (64, 3000)
    assert box.worker.state["history"]["k"]["1"]["identity"] == io.identity(dest)
    assert box.worker.state["jobs"][box.old]["state"] == "完成"
    assert all(io.identity(p) == identity for p, identity in sources.items())
    assert not box.control and not box.searches
    for compact in (True, False):
        state = public_state(box.worker.state, compact=compact)
        payload = json.dumps(state, ensure_ascii=False)
        assert all(
            token not in payload
            for token in (main.name, NOTICE, str(box.folder), "magnet:")
        )
        assert state["jobs"][box.old]["title"] == "私密视频"
    assert CODE not in caplog.text and NOTICE not in caplog.text


@pytest.mark.parametrize(
    "stem",
    [
        "ZZZ-006",
        "ZZZ-006 ZZZ-007",
        "ZZZ-005.720p",
        "ZZZ-005-CD2",
        "ZZZ-005A",
        "XYZ0001B",
        "disc2",
        "part II",
        "PT-01",
        "第2部",
        "合輯",
        "B",
        "00002",
        "cut_02",
        "alternate.1080p",
        "alternate.4K",
        "alternate.HDR",
        "alternate.FullHD",
        "alternate.BluRayRip",
        "alternate.WEB-DL",
        "version.2",
        "v2",
    ],
)
def test_even_a_tiny_alternate_or_ambiguous_clip_stops_delivery(release, stem):
    release.clip.rename(release.folder / f"{stem}.mp4")
    assert_blocked(release)


@pytest.mark.parametrize(
    "fault",
    [
        "folder-number",
        "folder-pack",
        "main-number",
        "main-part",
        "different-parent",
        "different-format",
        "third",
        "feature-size",
        "relative-size",
        "clip-size",
        "feature-duration",
        "clip-duration",
        "invalid-clip",
        "silent-feature",
    ],
)
def test_unverified_private_pairs_are_not_published(release, fault, monkeypatch):
    main, clip, folder = release.main, release.clip, release.folder
    if fault == "folder-number":
        folder.rename(folder.with_name("ZZZ-006"))
    elif fault == "folder-pack":
        folder.rename(folder.with_name(CODE + " Collection"))
    elif fault == "main-number":
        main.rename(folder / "ZZZ-006.mp4")
    elif fault == "main-part":
        main.rename(folder / f"{CODE}-CD1.mp4")
    elif fault == "different-parent":
        clip.rename(folder.parent / clip.name)
    elif fault == "different-format":
        clip.rename(clip.with_suffix(".mkv"))
    elif fault == "third":
        shutil.copyfile(clip, folder / "other.mp4")
    elif fault == "feature-size":
        pad(main, 384 * MIB)
    elif fault == "relative-size":
        pad(clip, main.stat().st_size // 1000 + 1)
    elif fault == "clip-size":
        pad(main, 5 * 1024 * MIB)
        pad(clip, 4 * MIB + 1)
    elif fault == "feature-duration":
        shutil.copyfile(clip, main)
        pad(main, 768 * MIB)
    elif fault == "clip-duration":
        clip.unlink()
        generate(clip, 31)
    elif fault == "invalid-clip":
        clip.write_bytes(b"not a video")
    elif fault == "silent-feature":
        main.unlink()
        generate(main, 3000, audio=False)
        pad(main, 768 * MIB)
    if fault.endswith("-size"):
        monkeypatch.setattr(
            io, "probe", lambda *args, **kwargs: pytest.fail("unexpected probe")
        )
    assert_blocked(release)


def assert_blocked(release):
    box = release.box
    parent = io.STAGE / box.old
    before = {p: io.identity(p) for p in parent.rglob("*") if p.is_file()}
    box.sync()
    job = box.worker.state["jobs"][box.old]
    assert job["state"] == "异常" and not box.worker.state["history"]
    assert set(io.directory(box.show).iterdir()) == {io.directory(box.show) / io.MARKER}
    assert all(io.identity(p) == identity for p, identity in before.items())
    assert not box.control and len(box.adds) == 1
    assert not box.worker.state["events"] and not box.worker.state["outbox"]
    assert CODE not in job["error"] and NOTICE not in job["error"]


@pytest.mark.parametrize("fault", ["", "long", "number", "part", "large"])
def test_multiple_short_promos_never_replace_the_feature(release, fault):
    other = release.folder / "社 區 最 新 情 報.mp4"
    generate(other, 90.605)
    pad(release.main, 7 * 1024 * MIB)
    pad(release.clip, 14 * MIB)
    pad(other, 15 * MIB)
    if fault == "long":
        other.unlink()
        generate(other, 91)
    elif fault == "number":
        other.rename(other.with_name("直播 ZZZ-006.mp4"))
    elif fault == "part":
        other.rename(other.with_name("直播 CD2.mp4"))
    elif fault == "large":
        pad(other, 33 * MIB)
    if fault:
        assert_blocked(release)
        return
    release.box.sync()
    dest = io.directory(release.box.show) / f"{CODE}.mp4"
    assert dest.stat().st_size == release.main.stat().st_size
    assert other.exists() and release.clip.exists()
    assert [dest] == list(dest.parent.glob("*.mp4"))
