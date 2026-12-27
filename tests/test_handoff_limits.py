"""Check restart boundaries with isolated downloader receipts."""

from concurrent.futures import Future
from unittest.mock import Mock

import pytest
from test_recovery import HASHES, Fixture, release

from subscriptions import (
    io,
    management,
    monitor,
    recovery,
    switching,
    torrent_identity,
    torrents,
    transfers,
)
from subscriptions.video.archive import handoff


@pytest.fixture
def box(tmp_path, monkeypatch):
    b = Fixture(tmp_path, monkeypatch)
    try:
        yield b
    finally:
        b.qb.client.close()


def swap(box, phase, old="stoppedDL", new="stoppedDL", expired=False):
    job = box.submit()
    box.remote[box.old]["state"] = old
    standby = transfers.new_job(
        "k", box.show, dict(release("movie", 1), n=1, _expected=HASHES[1])
    )
    if new:
        box.remote[standby["tag"]] = dict(
            box.remote[box.old],
            state=new,
            hash=HASHES[1],
            tags=standby["tag"],
            save_path=io.REMOTE + "/" + standby["tag"],
        )
    job["_swap"] = dict(
        reason="idle",
        point=recovery.sample(box.remote[box.old]),
        next=standby,
        at=box.now - (200 if expired else 0),
        phase=phase,
    )
    return job, transfers.Tasks(box.qb.tasks())


@pytest.mark.parametrize(
    "phase,old,new,expired,pending",
    [
        ("offer", "stalledDL", None, True, False),
        ("offer", "stalledDL", None, False, True),
        ("offer", "stalledDL", "checkingDL", False, True),
        ("stop", "stalledDL", "stoppedDL", False, True),
        ("stop", "stalledDL", "stoppedDL", True, False),
        ("start", "stalledDL", "downloading", False, False),
        ("start", "stoppedDL", "stoppedDL", False, True),
        ("restore", "downloading", "stoppedDL", False, False),
        ("restoring", "pausedDL", "pausedDL", False, True),
        ("restoring", "pausedDL", "pausedDL", True, False),
        ("unknown", "pausedDL", "pausedDL", True, True),
    ],
)
def test_saved_phases_never_replay_uncertain_start(
    box, phase, old, new, expired, pending
):
    job, tasks = swap(box, phase, old, new, expired)
    switching.reconcile(box.worker, box.qb, job, tasks)
    assert ("_swap" in job) == pending
    assert box.control == ([("stop", HASHES[1])] if new == "downloading" else [])
    assert job["state"] != "取消"


@pytest.mark.parametrize(
    "phase,result,expired",
    [
        ("offer", "invalid", False),
        ("offer", False, False),
        ("offer", False, True),
        ("offer", True, False),
        ("stop", "invalid", False),
        ("stop", False, False),
        ("stop", "offline", False),
    ],
)
def test_selection_timeout_or_invalidation_restores_original(
    box, monkeypatch, phase, result, expired
):
    job, tasks = swap(box, phase, expired=expired)
    job["_swap"]["next"]["_file"] = {}
    box.connection = "offline" if result == "offline" else "connected"

    def select(*args):
        if result == "invalid":
            raise ValueError()
        if result:
            del box.remote[job["_swap"]["next"]["tag"]]
        return result

    monkeypatch.setattr(switching.selection, "prepare", select)
    switching.reconcile(box.worker, box.qb, job, tasks)
    assert ("_swap" in job) == (phase == "offer" and result is False and not expired)
    assert box.control == ([("start", HASHES[0])] if phase == "stop" else [])


def test_unconfirmed_pause_does_not_release_old_job(box, monkeypatch):
    job, tasks = swap(box, "stop", new="downloading")
    monkeypatch.setattr(box.qb, "action", Mock())
    with pytest.raises(ValueError, match="正在暂停"):
        switching.park(box.qb, job, tasks)
    box.qb.action.assert_called_once_with("stop", HASHES[1])
    monkeypatch.setattr(tasks, "get", Mock(side_effect=ValueError()))
    monitor.poll(box.worker, box.qb, tasks, job)
    assert "_swap" in job
    box.worker.state["live"] = False
    box.qb.action.reset_mock()
    box.remote.pop(job["_swap"]["next"]["tag"])
    switching.reconcile(box.worker, box.qb, job, transfers.Tasks(box.qb.tasks()))
    assert "_swap" not in job
    box.qb.action.assert_not_called()


def test_disabled_selection_and_failed_archive_discard(box, monkeypatch):
    job = box.submit()
    engine = box.worker
    task = box.remote[box.old]
    engine.state["live"] = False
    engine.archive.tag = job["tag"]
    engine.archive.future = Future()
    engine.archive.future.set_exception(ValueError())
    assert handoff.deliver(engine, box.show, job) is None
    assert engine.archive.future is None
    switching.replace(engine, box.qb, None, job, "idle", None)
    monitor.prepare(engine, box.qb, task, job)
    assert "_selectionSince" not in job
    engine.state["live"] = True
    with pytest.raises(ValueError, match="核实选片"):
        monitor.prepare(engine, box.qb, task, job)
    task["state"] = "stoppedDL"

    def disable(*args):
        engine.state["live"] = False
        return True

    monkeypatch.setattr(monitor.selection, "prepare", disable)
    monitor.prepare(engine, box.qb, task, job)
    assert not box.control
    tasks = transfers.Tasks([task])
    job["_starting"] = monitor.time.time()
    monitor.poll(engine, box.qb, tasks, job)
    assert "_starting" in job
    job["_starting"] = 0
    monitor.poll(engine, box.qb, tasks, job)
    assert "_starting" not in job and job["state"] == "异常"


@pytest.mark.parametrize("pause", [True, False])
def test_mirror_rechecks_snapshot_after_concurrent_control(box, monkeypatch, pause):
    job = box.submit()
    engine = box.worker
    jobs = engine.state["jobs"]
    jobs["second"] = dict(job, tag="second")

    def supplement(worker, qb, current):
        assert current["_mirrorChecked"]
        if pause:
            worker.state["live"] = False
        else:
            del jobs["second"]

    fn = Mock(side_effect=supplement)
    monkeypatch.setattr(monitor.mirrors, "due", lambda *a: True)
    monkeypatch.setattr(monitor.mirrors, "supplement", fn)
    box.sync()
    fn.assert_called_once_with(engine, box.qb, job)


def test_invalid_observations_and_duplicate_reservations(box, monkeypatch):
    job = box.submit()
    engine = box.worker
    monkeypatch.setenv("QB_STALL_SECONDS", "invalid")
    assert recovery.seconds("QB_STALL_SECONDS") == 900
    for task in (None, {}, dict(hash=HASHES[1], state="pausedDL")):
        assert recovery.observe(engine.state, job, task, True) is None
    job["_watch"] = {}
    recovery.reset(engine, "other")
    assert "_watch" in job
    assert not transfers.tags(dict(tags=None))
    engine.downloads.add(HASHES[1])
    assert transfers.reserve(engine, "k", box.show, 2, release("movie", 1), {}) is None
    job["url"] = torrents.torrent_url("rel_abc")
    assert transfers.advance(engine, job, box.remote[box.old], io.REMOTE) == "tracker"
    with pytest.raises(ValueError, match="未知任务操作"):
        management.control_task(engine, "bad", job["tag"], box.forbid)


def test_skip_invalid_or_rejected_recovery_payloads(box, monkeypatch):
    job, tasks = swap(box, "offer")
    engine = box.worker
    engine.state["jobs"]["closed"] = dict(job, key="other", state="完成")
    review = Mock()
    monkeypatch.setattr(engine, "review_video", review)
    assert recovery.candidate(engine, job, box.show, tasks) is None
    result = review.return_value
    result.errors = []
    result.picks = {1: True}
    result.rows = [dict(job, reason="", url="https://invalid.test/x")]
    assert recovery.candidate(engine, job, box.show, tasks) is None
    result.rows[0].update(_file={"path": "x"})
    monkeypatch.setattr(recovery.transport, "identifier", lambda url: "abc")
    source = Mock(side_effect=torrent_identity.Rejected("invalid"))
    monkeypatch.setattr(io.QB, "source", source)
    assert recovery.candidate(engine, job, box.show, tasks) is None
    source.assert_called_once()
