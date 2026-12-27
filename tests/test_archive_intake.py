"""Local failures while preparing an authenticated, non-disc archive file."""

import errno
import os
from contextlib import nullcontext

import pytest
from test_archive_flow import fixture_job

from subscriptions.video import publication
from subscriptions.video.archive import intake
from subscriptions.video.model import Video


@pytest.fixture
def item(tmp_path):
    job = fixture_job()
    show = Video(title="Demo Beacon", year=2026, kind="movie", ref="tmdb:26")
    stage = tmp_path.resolve() / "stage"
    src = stage / job["_file"]["path"]
    src.parent.mkdir(parents=True)
    src.write_bytes(b"media")
    yield src, lambda: intake.selected(stage, [src], job, show, None)
    assert not list(stage.parent.glob(".archive-*"))


def deny_links(monkeypatch, error=errno.EXDEV):
    def fail(*args, **kwargs):
        raise OSError(error, "no hardlinks")

    monkeypatch.setattr(os, "link", fail)


@pytest.mark.parametrize("error", [errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP])
def test_selected_file_falls_back_to_a_private_complete_copy(item, monkeypatch, error):
    src, select = item
    original = src.stat()
    deny_links(monkeypatch, error)
    with select() as alias:
        assert alias.name == "Demo Beacon (2026) [tmdbid=26].mp4"
        assert not alias.samefile(src)
        assert alias.read_bytes() == src.read_bytes() == b"media"
        assert list(alias.parent.iterdir()) == [alias]
    assert not alias.parent.exists()
    assert os.path.samestat(src.stat(), original) and src.read_bytes() == b"media"


@pytest.mark.parametrize("when", ["after-checksum", "during-copy"])
def test_replacing_a_verified_file_with_same_size_and_mtime_fails(
    item, monkeypatch, when
):
    src, select = item
    original = src.stat()

    def replace():
        other = src.with_suffix(".other")
        other.write_bytes(b"other")
        os.utime(other, ns=(original.st_atime_ns, original.st_mtime_ns))
        other.replace(src)

    if when == "during-copy":
        deny_links(monkeypatch)
        copy = publication.shutil.copyfileobj

        def substitute(*args):
            copy(*args)
            replace()

        monkeypatch.setattr(publication.shutil, "copyfileobj", substitute)
    else:
        source = intake._source

        def substitute(*args):
            checked = source(*args)
            replace()
            return checked

        monkeypatch.setattr(intake, "_source", substitute)
    with pytest.raises(ValueError, match="变化"), select():
        pytest.fail("a replacement escaped verification")
    assert src.read_bytes() == b"other"


def test_copy_failure_removes_all_staging_files(item, monkeypatch):
    src, select = item
    deny_links(monkeypatch)

    def interrupted(reader, writer, length):
        writer.write(reader.read(1))
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(publication.shutil, "copyfileobj", interrupted)
    with pytest.raises(OSError) as failure, select():
        pytest.fail("partial data was exposed")
    assert failure.value.errno == errno.ENOSPC
    assert src.read_bytes() == b"media"


def test_verified_copy_is_cleaned_up_if_the_consumer_stops(item, monkeypatch):
    src, select = item
    deny_links(monkeypatch)
    with pytest.raises(RuntimeError, match="interrupted"), select() as alias:
        assert alias.read_bytes() == b"media"
        raise RuntimeError("interrupted")
    assert not alias.parent.exists() and src.read_bytes() == b"media"


def test_conflicting_existing_alias_is_never_replaced(item, tmp_path, monkeypatch):
    src, select = item
    work = tmp_path.resolve() / "occupied"
    work.mkdir()
    existing = work / "Demo Beacon (2026) [tmdbid=26].mp4"
    existing.write_bytes(b"owner")
    monkeypatch.setattr(
        intake.tempfile, "TemporaryDirectory", lambda **kw: nullcontext(work)
    )
    with pytest.raises(ValueError, match="冲突"), select():
        pytest.fail("an existing target was replaced")
    assert existing.read_bytes() == b"owner" and src.read_bytes() == b"media"
