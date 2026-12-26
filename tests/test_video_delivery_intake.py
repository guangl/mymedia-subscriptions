"""Check the scanner fixture without using an existing state or real media."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from intake_fixture import directory, validate_mounts
from test_video_delivery import CAPTION, DESTINATIONS, MOUNTS

from subscriptions.video.library import MARKER


@pytest.fixture
def media(tmp_path):
    root = tmp_path.resolve() / "media"
    for name in MOUNTS.values():
        (root / name).mkdir(parents=True)
        (root / name / MARKER).touch()
    return root


def invoke(media, state):
    program = Path(__file__).with_name("intake_fixture.py").resolve()
    return subprocess.run(
        [sys.executable, "-B", str(program), str(media)],
        cwd=media.parent,
        env={
            "STATE": str(state),
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(program.parents[1]),
            "TMPDIR": str(media.parent),
            "HOME": str(media.parent),
        },
        capture_output=True,
        text=True,
        timeout=40,
    )


def test_intake_handoff_emits_only_destinations_and_preserves_markers(media):
    state = media.parent / "isolated.json"
    result = invoke(media, state)
    assert result.returncode == 0, result.stderr
    [line] = result.stdout.splitlines()
    assert json.loads(line) == DESTINATIONS
    expected = {media / name / MARKER for name in MOUNTS.values()}
    for kind, relative in DESTINATIONS.items():
        dest = media / relative
        assert dest.stat().st_size > 0
        parent = dest.parent if kind == "av" else dest.parent / "Subs"
        sub = parent / (dest.stem + ".chs.srt")
        assert sub.read_text() == CAPTION
        expected.update((dest, sub))
    assert {p for p in media.parent.rglob("*") if p.is_file()} == expected
    assert list(media.parent.iterdir()) == [media]
    assert list((media / "stage").iterdir()) == [media / "stage" / MARKER]
    retry = invoke(media, state)
    assert retry.returncode != 0 and not retry.stdout
    assert "empty, marked fixture" in retry.stderr


def test_intake_refuses_state_before_app_import(media):
    state = media.parent / "isolated.json"
    state.write_bytes(b"non-JSON sentinel")
    result = invoke(media, state)
    assert result.returncode != 0 and "fresh STATE" in result.stderr
    assert state.read_bytes() == b"non-JSON sentinel"
    result = invoke(media, media / "stage" / "isolated.json")
    assert result.returncode != 0 and "outside media" in result.stderr
    validate_mounts(media, MOUNTS.values(), MARKER)


@pytest.mark.parametrize(
    "case", ["extra", "missing", "redirect", "link", "hardlink", "occupied"]
)
def test_intake_rejects_unclean_mounts(media, case):
    stage = media / "stage"
    marker = stage / MARKER
    if case == "extra":
        (media / "other").mkdir()
    elif case == "missing":
        marker.unlink()
    elif case == "redirect":
        marker.unlink()
        stage.rmdir()
        stage.symlink_to(media / "anime", target_is_directory=True)
    elif case == "link":
        marker.unlink()
        marker.symlink_to(media / "movie" / MARKER)
    elif case == "hardlink":
        marker.unlink()
        marker.hardlink_to(media / "movie" / MARKER)
    else:
        marker.write_text("occupied")
    with pytest.raises(ValueError):
        validate_mounts(media, MOUNTS.values(), MARKER)


def test_intake_refuses_root_redirect(media):
    alias = media.parent / "alias"
    alias.symlink_to(media, target_is_directory=True)
    with pytest.raises(ValueError):
        directory(alias)
