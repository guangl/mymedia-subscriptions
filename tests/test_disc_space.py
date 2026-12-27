"""Simulate independent volume capacity during a regular scan or a qB handoff."""

from types import SimpleNamespace

import pytest
from test_archive_identity import SERIES, dvd
from test_recovery import HASHES, Fixture, magnet

from subscriptions import io, recovery
from subscriptions.video import (
    archive,
    catalogue,
    library,
    resources,
    selection,
    service,
)

GIB = 1024**3
SIZE = 3 * GIB
STAGE_MIN = 2 * GIB + 3 * SIZE
LIBRARY_MIN = 2 * GIB + SIZE


def disc(size=SIZE):
    data = dvd()
    data["files"][1]["size"] = str(size)
    return archive._item(SERIES, data)


def ordinary(n=1):
    return dict(title=SERIES.target(n), url=magnet(HASHES[n - 1]))


@pytest.fixture
def box(tmp_path, monkeypatch):
    case = Fixture(tmp_path, monkeypatch)
    monkeypatch.setenv("VIDEO_INTERNET_ARCHIVE", "1")
    monkeypatch.setenv("VIDEO_DVD_EPISODES", "1")
    monkeypatch.setenv("MIN_GIB", "2")
    case.worker.state["shows"]["k"] = SERIES.model_dump()
    case.library = library.root("series")
    case.free = {io.STAGE: STAGE_MIN, case.library: LIBRARY_MIN}
    case.rows = [disc()]
    case.sources = []
    case.after_fetch = None

    def usage(path):
        assert not case.worker.lock._is_owned()
        return SimpleNamespace(free=case.free.get(path, 100 * GIB))

    def source(url):
        assert not case.worker.lock._is_owned()
        case.sources.append(url)
        if case.after_fetch:
            case.after_fetch()
        return b"disc", HASHES[2]

    add = io.QB.add

    def submit(qb, job, *, stopped=False, payload=None):
        if job.get("_disc"):
            assert stopped and payload == b"disc" and job["_expected"] == HASHES[2]
            # The existing qB fixture accepts URL-encoded magnet payloads.
            job = dict(job, url=magnet(HASHES[2]))
        return add(qb, job, stopped=stopped)

    monkeypatch.setattr(io.shutil, "disk_usage", usage)
    monkeypatch.setattr(io.QB, "source", staticmethod(source))
    monkeypatch.setattr(io.QB, "add", submit)
    monkeypatch.setattr(selection, "prepare", lambda *_: True)
    monkeypatch.setattr(service, "time", SimpleNamespace(time=lambda: case.now))
    monkeypatch.setattr(catalogue, "season_info", lambda *_: (SERIES.total, [1, 2]))
    monkeypatch.setattr(resources, "releases", lambda *a, **kw: (case.rows, []))
    try:
        yield case
    finally:
        case.qb.client.close()


def test_independent_stage_and_destination_budgets_include_the_floor(box):
    assert not io.disc_issue(SERIES, disc())
    box.free[io.STAGE] -= 1
    assert "暂存目录" in io.disc_issue(SERIES, disc())
    box.free[io.STAGE] += 1
    box.free[box.library] -= 1
    assert "剧集库" in io.disc_issue(SERIES, disc())
    assert not io.disc_issue(SERIES, dict(ordinary(), size=100 * GIB))
    (io.STAGE / io.MARKER).unlink()
    assert "挂载" in io.disc_issue(SERIES, disc())


def test_disc_size_bound_applies_to_discovery_and_submit(box):
    assert disc(9 * GIB) and not disc(9 * GIB + 1)
    for size in (True, 0, -1, "30", 9 * GIB + 1):
        row = disc()
        row.update(n=1, size=size)
        row["_file"]["size"] = size
        assert box.worker.submit("k", SERIES, box.qb, 5, {1: row}, {}) == 5
    assert not box.worker.state["jobs"] and not box.sources and not box.adds


@pytest.mark.parametrize("volume", ["stage", "library"])
def test_full_volume_skips_disc_without_using_the_last_slot_or_blocking_the_next_episode(
    box, volume
):
    path = io.STAGE if volume == "stage" else box.library
    box.free[path] -= 1
    box.rows.append(ordinary(2))
    assert box.worker.scan("k", box.qb, 1) == 0
    [job] = box.active()
    assert job["n"] == 2 and len(box.adds) == 1 and not box.sources
    assert recovery.capacity(box.worker.state) == 4
    assert any("空间不足" in e["text"] for e in box.worker.state["events"])
    box.free[path] += 1
    box.now += box.worker.state["interval"] * 60
    box.worker.cycle()
    assert len(box.adds) == 2 and len(box.sources) == 1
    [new] = [j for j in box.active() if j["n"] == 1]
    assert new["_selecting"] and box.adds[-1] == (new["tag"], HASHES[2], True)


def test_blocked_disc_does_not_hide_a_regular_backup_for_the_same_episode(box):
    box.free[io.STAGE] -= 1
    box.rows[0]["score"] = 1000
    box.rows.append(ordinary())
    assert box.worker.scan("k", box.qb, 1) == 0
    [job] = box.active()
    assert job["url"] == ordinary()["url"] and not box.sources
    assert len(box.adds) == 1 and not box.control
    info = box.worker.state["status"]["k"]
    assert not info["errors"] and info["selected"]
    assert "暂存目录" in info["decisions"][0]["reason"]
    assert info["decisions"][1]["reason"] == "选中"


def test_no_room_explains_the_skip_and_rescans_on_the_regular_schedule(box):
    box.free[io.STAGE] -= 1
    box.worker.cycle()
    info = box.worker.state["status"]["k"]
    assert not info["selected"] and "暂存目录" in info["errors"][0]
    assert info["decisions"][0]["reason"] == info["errors"][0]
    assert not box.worker.state["jobs"] and not box.sources
    box.free[io.STAGE] += 1
    box.now += box.worker.state["interval"] * 60 - 1
    box.worker.cycle()
    assert not box.sources and not box.adds
    box.now += 1
    box.worker.cycle()
    assert not box.worker.state["status"]["k"]["errors"]
    assert len(box.sources) == len(box.adds) == 1


def test_space_lost_during_torrent_fetch_releases_the_reservation_and_quota(box):
    box.after_fetch = lambda: box.free.update({io.STAGE: STAGE_MIN - 1})
    assert box.worker.scan("k", box.qb, 5) == 5
    assert len(box.sources) == 1 and not box.adds and not box.control
    box.restart()
    assert not box.worker.state["jobs"] and recovery.capacity(box.worker.state) == 5


@pytest.mark.parametrize("during_fetch", [False, True])
def test_switch_checks_capacity_before_touching_the_old_download(box, during_fetch):
    box.rows = [ordinary()]
    assert box.worker.scan("k", box.qb, 5) == 4
    [old] = box.active()
    box.sync()
    box.rows.append(disc())
    if during_fetch:
        box.after_fetch = lambda: box.free.update({box.library: LIBRARY_MIN - 1})
    else:
        box.free[box.library] -= 1
    box.sync(10)
    assert len(box.sources) == int(during_fetch)
    assert not box.control and len(box.adds) == 1
    assert box.remote[old["tag"]]["state"] == "stalledDL"
    assert "_swap" not in old and "_switches" not in old
    assert recovery.capacity(box.worker.state) == 4
    box.after_fetch = None
    box.free[box.library] = LIBRARY_MIN
    box.sync(10)
    assert box.control == [("stop", HASHES[0]), ("start", HASHES[2])]
    assert old["state"] == "取消" and len(box.adds) == 2
