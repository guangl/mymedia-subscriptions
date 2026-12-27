"""Guard library boundaries and fail closed during competing filesystem changes."""

import errno
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_video_publication import deny_links
from test_video_publication import movie as movie

from subscriptions import io
from subscriptions.video import delivery, library, publication


def test_library_boundaries_and_racing_removals(movie, monkeypatch):
    show = SimpleNamespace(kind="movie", name="Demo", marker="")
    root = library.root("movie")
    assert not library.video_file(root / "gone.mkv")
    assert library._season("unknown") is None
    with pytest.raises(ValueError, match="重叠"):
        library.guard(show, root, io.STAGE)
    monkeypatch.setenv("MIN_GIB", "999999999")
    with pytest.raises(ValueError, match="空间"):
        library.guard(show, root.parent / "gone", io.STAGE)
    (root / "Demo").symlink_to(io.STAGE)
    with pytest.raises(ValueError, match="链接"):
        library.directory(show)
    monkeypatch.setenv("MOVIE_LIBRARY", "relative")
    with pytest.raises(ValueError, match="绝对"):
        library.root("movie")
    monkeypatch.setattr(os, "getxattr", Mock(side_effect=OSError()), raising=False)
    assert library.marked_root(root)


def test_ambiguous_captions_and_unverified_anime_upgrades(movie):
    show = SimpleNamespace(kind="anime", locked=[], upgrade=True)
    src = movie.source
    sub = src.with_suffix(".en.srt")
    with pytest.raises(ValueError, match="字幕冲突"):
        delivery._captions(show, src, [sub, sub], movie.target)
    for prior in [
        dict(score=2),
        dict(score=0),
        dict(score=0, identity=io.identity(src)),
    ]:
        with pytest.raises(ValueError, match="质量冲突"):
            delivery._revision(show, movie.job, prior, [src], src, 720, io.probe)


def test_publish_rechecks_directory_before_and_after_staging(movie):
    show = SimpleNamespace(
        kind="anime",
        locked=[],
        upgrade=True,
        automatic=False,
        title="Demo",
        bgm=0,
        season=1,
    )
    for result in [
        [io.STAGE],
        [movie.target.parent, io.STAGE],
        [OSError(errno.ELOOP, "loop")],
    ]:
        with pytest.raises(ValueError, match="目录发生变化|异常交付"):
            delivery.publish(
                show,
                movie.job,
                None,
                movie.source,
                [],
                movie.target,
                io.probe,
                Mock(side_effect=result),
            )
        assert not movie.target.exists()


@pytest.mark.parametrize(
    "platform,method,flag", [("darwin", "renameatx_np", 4), ("linux", "renameat2", 1)]
)
def test_exclusive_publish_requires_platform_support(
    monkeypatch, platform, method, flag
):
    deny_links(monkeypatch)
    libc = SimpleNamespace()
    monkeypatch.setattr(publication, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(publication.ctypes, "CDLL", lambda *a, **k: libc)
    with pytest.raises(ValueError, match="不支持"):
        publication._publish(3, "src", "dst")
    rename = Mock(return_value=0)
    setattr(libc, method, rename)
    publication._publish(3, "src", "dst")
    rename.assert_called_once_with(3, b"src", 3, b"dst", flag)


def test_revision_io_error_and_discard_preserve_racing_writer(movie, monkeypatch):
    src = movie.source
    backup = src.with_suffix(".bak")
    backup.write_bytes(b"other")
    rev = publication.Revision(src, src.stat(), backup)
    with publication._folder(src.parent) as fd:
        publication._discard(fd, backup.name, src.stat())
        assert backup.read_bytes() == b"other"
        deny_links(monkeypatch, errno.EIO)
        with pytest.raises(OSError) as exc:
            rev.reserve(fd)
        assert exc.value.errno == errno.EIO
    with (
        pytest.raises(ValueError, match="文件发生变化"),
        publication.open_source(src, backup.stat()),
    ):
        pytest.fail("opened a different file")


def test_folder_link_and_directory_replacement(movie, monkeypatch):
    src = movie.source
    link = src.parent / "link"
    link.symlink_to(src.parent)
    with pytest.raises(ValueError, match="目录链接"), publication._folder(link):
        pytest.fail("opened a link")
    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", lambda fd: src.stat())
        with (
            pytest.raises(ValueError, match="目录发生变化"),
            publication._folder(src.parent),
        ):
            pytest.fail("opened a replaced folder")
    folder = movie.target.parent
    folder.mkdir()
    with publication.staged([(src, src.stat(), movie.target)]) as actions:
        temp = next(folder.iterdir())
        stale = folder.rename(folder.with_name("stale"))
        folder.mkdir()
        os.link(stale / temp.name, temp)
        with pytest.raises(ValueError, match="目录发生变化"):
            actions[0]()
    assert not movie.target.exists()


def test_changed_hardlink_and_short_copy_never_publish(movie, monkeypatch):
    src = movie.source
    folder = movie.target.parent
    folder.mkdir()
    link = os.link

    def race(path, *a, **k):
        path.write_bytes(b"changed")
        link(path, *a, **k)

    monkeypatch.setattr(os, "link", race)
    with (
        pytest.raises(ValueError, match="文件发生变化"),
        publication.staged([(src, src.stat(), movie.target)]),
    ):
        pytest.fail("accepted modified link")
    deny_links(monkeypatch)
    monkeypatch.setattr(publication.shutil, "copyfileobj", lambda *a: None)
    with (
        pytest.raises(OSError, match="复制未完成"),
        publication.staged([(src, src.stat(), movie.target)]),
    ):
        pytest.fail("accepted short copy")
    assert not list(folder.iterdir())
