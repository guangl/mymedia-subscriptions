"""Hand off three synthetic subscriptions to MyMedia's isolated scanner test."""

import json
import os
import socket
import sys
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest


def offline(*args, **kwargs):
    raise RuntimeError("External network is disabled in the intake fixture")


def directory(path):
    # macOS aliases /tmp and /var to /private. Reject all other redirects.
    if not path.is_absolute() or ".." in path.parts or not path.is_dir():
        raise ValueError("Expected an absolute directory")
    real = path.resolve(strict=True)
    if real != path and not (
        path.parts[1:2] in (("tmp",), ("var",))
        and real == Path("/private") / path.relative_to("/")
    ):
        raise ValueError("Refusing directory aliases")
    return real


def validate_mounts(media, names, marker):
    if {entry.name for entry in media.iterdir()} != set(names):
        raise ValueError("Expected only the five fixture mounts")
    identities = set()
    for name in names:
        folder = media / name
        info = folder.lstat()
        identity = info.st_dev, info.st_ino
        if not S_ISDIR(info.st_mode) or identity in identities:
            raise ValueError("Expected independent fixture directories")
        identities.add(identity)
        flag = folder / marker
        if list(folder.iterdir()) != [flag]:
            raise ValueError("Expected empty, marked fixture directories")
        info = flag.lstat()
        if not S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size:
            raise ValueError("Expected an empty regular marker")


def deliver(media, scratch, monkeypatch):
    # Import only after isolating STATE. app constructs its engine on import.
    import test_video_delivery as fixture

    from subscriptions import app
    from subscriptions.video import library

    validate_mounts(media, fixture.MOUNTS.values(), library.MARKER)
    sample = fixture.make_sample(scratch / "sample.mkv")
    box = fixture.configure_sandbox(media, sample, monkeypatch, scratch=scratch)
    [private] = app.command("discover", {"kind": "av", "q": fixture.NUMBER})
    for show in (fixture.MOVIE, fixture.SERIES, private):
        if not app.command("save", {"show": show})["ok"]:
            raise RuntimeError("Subscription was not saved")
    app.command("start", {"stopped": True})
    app.engine.cycle()
    jobs = app.st["jobs"]
    if set(jobs) != set(box.tasks) or sorted(
        job["kind"] for job in jobs.values()
    ) != sorted(fixture.DESTINATIONS):
        raise RuntimeError("Expected one scheduled task of each kind")
    sources = [box.stage(tag, fixture.STEMS[job["kind"]]) for tag, job in jobs.items()]
    box.restart(monkeypatch)
    app.engine.cycle()
    for tag, job in jobs.items():
        kind = job["kind"]
        dest = media / fixture.DESTINATIONS[kind]
        subs = dest.parent if kind == "av" else dest.parent / "Subs"
        if (
            app.st["jobs"][tag]["state"] != "完成"
            or dest.read_bytes() != sample.read_bytes()
            or (subs / (dest.stem + ".chs.srt")).read_text() != fixture.CAPTION
        ):
            raise RuntimeError("Incomplete fixture delivery")
    for source in sources:
        source.unlink()
        source.with_suffix(".chs.srt").unlink()
        source.parent.rmdir()
        source.parent.parent.rmdir()
    return fixture.DESTINATIONS


def main():
    if len(sys.argv) != 2:
        raise ValueError("Expected one disposable media directory")
    media = directory(Path(sys.argv[1]))
    state = Path(os.environ.get("STATE", ""))
    if media.name != "media" or not state.is_absolute() or os.path.lexists(state):
        raise ValueError("Expected a disposable media directory and fresh STATE")
    parent = directory(state.parent)
    if parent.is_relative_to(media):
        raise ValueError("STATE must be outside media")
    with TemporaryDirectory(dir=parent, prefix="intake-") as temp:
        scratch = Path(temp)
        env = dict(
            PATH=os.environ["PATH"],
            HOME=temp,
            TMPDIR=temp,
            STATE=str(scratch / "state.json"),
        )
        with (
            patch.dict(os.environ, env, clear=True),
            pytest.MonkeyPatch.context() as mp,
        ):
            mp.chdir(scratch)
            mp.setattr(socket, "getaddrinfo", offline)
            mp.setattr(socket, "create_connection", offline)
            mp.setattr(socket.socket, "connect", offline)
            mp.setattr(socket.socket, "connect_ex", offline)
            print(json.dumps(deliver(media, scratch, mp), ensure_ascii=False))


if __name__ == "__main__":
    main()
