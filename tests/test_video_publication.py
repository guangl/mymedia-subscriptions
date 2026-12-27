"""Fault injection around the video install boundary. No downloader or network."""

import errno
import os
import subprocess
from types import SimpleNamespace

import pytest

from subscriptions import io
from subscriptions.video import delivery, library, publication
from subscriptions.video.model import Video


@pytest.fixture()
def movie(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    for key in ("LIBRARY", "STAGE", "MOVIE_LIBRARY"):
        path = root / key.lower()
        path.mkdir()
        (path / library.MARKER).touch()
        monkeypatch.setenv(key, str(path))
    monkeypatch.setenv("MIN_GIB", "0")
    monkeypatch.setattr(io, "STAGE", root / "stage")
    monkeypatch.setattr(io, "ROOT", root / "library")
    monkeypatch.setattr(io, "probe", lambda path, *, require_audio: 1080)
    show = Video(kind="movie", title="Demo", year=2026, ref="tmdb:8")
    job = dict(n=1, tag="one", score=1, url="https://index.invalid/example")
    source = io.STAGE / "one" / "Demo.2026.1080p.mkv"
    source.parent.mkdir()
    source.write_bytes(b"verified video")
    source.with_suffix(".en.srt").write_bytes(b"original caption")
    target = io.directory(show) / (show.target(1) + ".mkv")
    return SimpleNamespace(
        install=lambda: io.install(show, job, None),
        job=job,
        source=source,
        target=target,
        caption=target.parent / "Subs" / (target.stem + ".en.srt"),
    )


def deny_links(monkeypatch, code=errno.EXDEV):
    def unsupported(*args, **kwargs):
        raise OSError(code, "simulated mount")

    monkeypatch.setattr(os, "link", unsupported)


@pytest.mark.parametrize(
    "code", [errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP, errno.EMLINK]
)
def test_forbidden_links_copy_and_restore_missing_caption_without_replacing_video(
    movie, monkeypatch, code
):
    deny_links(monkeypatch, code)
    receipt = movie.install()
    assert movie.source.read_bytes() == movie.target.read_bytes() == b"verified video"
    assert not movie.target.samefile(movie.source)
    assert movie.caption.read_bytes() == b"original caption"
    assert receipt["identity"] == io.identity(movie.target)
    assert receipt["device"] == movie.target.stat().st_dev
    movie.caption.unlink()
    assert movie.install() == receipt
    before = io.identity(movie.caption)
    assert movie.install() == receipt
    assert io.identity(movie.caption) == before
    assert movie.caption.read_bytes() == b"original caption"
    assert not list(movie.target.parent.rglob("*.part"))


def test_failed_cross_volume_copy_never_exposes_a_partial_file(movie, monkeypatch):
    deny_links(monkeypatch)
    original = publication.shutil.copyfileobj

    def fail_copy(reader, output, length):
        if os.fstat(reader.fileno()).st_size != movie.source.stat().st_size:
            return original(reader, output, length)
        output.write(reader.read(5))
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(publication.shutil, "copyfileobj", fail_copy)
    with pytest.raises(delivery.RetryableError):
        movie.install()
    assert not movie.target.exists() and not movie.caption.exists()
    assert not list(movie.target.parent.rglob("*.part"))
    assert movie.source.read_bytes() == b"verified video"
    monkeypatch.setattr(publication.shutil, "copyfileobj", original)
    assert movie.install()["identity"] == io.identity(movie.target)


def test_copy_never_broadens_private_read_permissions(movie, monkeypatch):
    deny_links(monkeypatch)
    movie.source.chmod(0o600)
    movie.source.with_suffix(".en.srt").chmod(0o600)
    movie.install()
    assert not movie.target.stat().st_mode & 0o077
    assert not movie.caption.stat().st_mode & 0o077


def test_mount_removed_during_copy_cannot_publish_pending_files(movie, monkeypatch):
    deny_links(monkeypatch)
    original = publication.shutil.copyfileobj
    marker = movie.target.parent.parent / library.MARKER

    def lose_mount(reader, output, length):
        original(reader, output, length)
        marker.unlink(missing_ok=True)

    monkeypatch.setattr(publication.shutil, "copyfileobj", lose_mount)
    with pytest.raises(ValueError, match="挂载标记"):
        movie.install()
    assert not movie.target.exists() and not movie.caption.exists()
    assert not list(movie.target.parent.rglob("*.part"))


@pytest.mark.parametrize("copied", [True, False])
def test_scratch_name_collision_cannot_unlink_an_unowned_file(
    movie, monkeypatch, copied
):
    if copied:
        deny_links(monkeypatch)
    monkeypatch.setattr(publication, "token_hex", lambda n: "fixed")
    movie.target.parent.mkdir(parents=True)
    unrelated = movie.target.parent / ".delivery-fixed.part"
    unrelated.write_bytes(b"another writer")
    with pytest.raises(ValueError, match="冲突"):
        movie.install()
    assert unrelated.read_bytes() == b"another writer"
    assert not movie.target.exists() and not movie.caption.exists()


@pytest.mark.parametrize("copied", [True, False])
def test_restart_after_caption_publication_finishes_same_release(
    movie, monkeypatch, copied
):
    if copied:
        deny_links(monkeypatch)
    original = publication._publish

    def stop_before_video(fd, temp, name):
        if name == movie.target.name:
            raise OSError(errno.EIO, "offline")
        original(fd, temp, name)

    monkeypatch.setattr(publication, "_publish", stop_before_video)
    with pytest.raises(delivery.RetryableError):
        movie.install()
    assert movie.caption.read_bytes() == b"original caption"
    before = io.identity(movie.caption)
    assert not movie.target.exists()
    monkeypatch.setattr(publication, "_publish", original)
    assert movie.install()["identity"] == io.identity(movie.target)
    assert before == io.identity(movie.caption)
    assert movie.target.samefile(movie.source) != copied


@pytest.mark.parametrize("sidecar", [True, False])
def test_equal_size_and_timestamp_do_not_prove_ownership(movie, sidecar):
    source = movie.source.with_suffix(".en.srt") if sidecar else movie.source
    target = movie.caption if sidecar else movie.target
    target.parent.mkdir(parents=True)
    size = source.stat().st_size
    target.write_bytes(b"X" * size)
    stamp = source.stat().st_mtime_ns
    os.utime(target, ns=(stamp, stamp))
    with pytest.raises(ValueError, match="冲突"):
        movie.install()
    assert target.read_bytes() == b"X" * size
    assert not (movie.target if sidecar else movie.caption).exists()


@pytest.mark.parametrize("copied", [True, False])
def test_concurrent_destination_is_never_replaced(movie, monkeypatch, copied):
    if copied:
        deny_links(monkeypatch)
    original = publication._publish

    def race(fd, temp, name):
        if name == movie.target.name:
            movie.target.write_bytes(b"other arrival")
        original(fd, temp, name)

    monkeypatch.setattr(publication, "_publish", race)
    with pytest.raises(ValueError, match="冲突"):
        movie.install()
    assert movie.target.read_bytes() == b"other arrival"
    assert movie.source.read_bytes() == b"verified video"
    assert not list(movie.target.parent.rglob("*.part"))


@pytest.mark.parametrize("sidecar", [True, False])
def test_link_to_identical_original_is_not_a_receipt(movie, sidecar):
    source = movie.source.with_suffix(".en.srt") if sidecar else movie.source
    target = movie.caption if sidecar else movie.target
    target.parent.mkdir(parents=True)
    target.symlink_to(source)
    with pytest.raises(ValueError, match="符号链接"):
        movie.install()
    assert target.is_symlink()
    assert not (movie.target if sidecar else movie.caption).exists()


@pytest.mark.parametrize("tag", ["one/../one", "../stage/one", "one/more", "absolute"])
def test_job_is_scoped_to_one_download_directory(movie, tag):
    movie.job["tag"] = str(movie.source.parent) if tag == "absolute" else tag
    with pytest.raises(ValueError, match="下载目录"):
        movie.install()
    assert not movie.target.exists()


def test_changed_source_after_probe_cannot_be_published(movie, monkeypatch):
    def changed(path, *, require_audio):
        assert require_audio
        path.unlink()
        path.write_bytes(b"new video")
        return 1080

    monkeypatch.setattr(io, "probe", changed)
    with pytest.raises(ValueError, match="发生变化"):
        movie.install()
    assert not movie.target.exists() and not movie.caption.exists()


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.TimeoutExpired("ffprobe", 40),
        FileNotFoundError("ffprobe"),
        subprocess.CalledProcessError(1, "ffprobe", output=b'{"error":{"code":-5}}'),
        subprocess.CalledProcessError(-9, "ffprobe"),
        subprocess.CalledProcessError(
            1, "ffprobe", stderr=b"Invalid data found when processing input"
        ),
    ],
)
def test_transient_or_unknown_probe_errors_never_trigger_replacement(
    movie, monkeypatch, failure
):
    def temporary(path, *, require_audio):
        raise failure

    monkeypatch.setattr(io, "probe", temporary)
    with pytest.raises(delivery.RetryableError, match="暂时失败"):
        movie.install()
    assert not movie.target.exists() and not movie.caption.exists()
