"""Run real scheduler ticks while a gated archive checksum runs in the pool."""

import errno
import hashlib
import json
import os
import subprocess
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from test_archive_flow import ROOT, SHA, fixture_job
from test_recovery import HASHES, Fixture, release

from subscriptions import io, management, transfers
from subscriptions.video import catalogue, delivery, library
from subscriptions.video.archive import episode, intake, preparation
from subscriptions.video.state import public_state


class Archive(Fixture):
    def __init__(self, folder, patch):
        super().__init__(folder, patch)
        self.entered = Event()
        self.release = Event()
        self.exported = []
        self.checks = 0
        patch.setenv("VIDEO_DVD_EPISODES", "1")
        patch.setattr(
            intake,
            "hashlib",
            SimpleNamespace(file_digest=self.check, sha1=hashlib.sha1),
        )
        names = {n: f"示例篇章{n}" for n in range(1, 11)}
        patch.setattr(catalogue, "episode_names", lambda *_: names)
        patch.setattr(episode, "_index", lambda *_: {n: n for n in names})
        patch.setattr(episode, "_export", self.export)
        patch.setattr(io, "probe", lambda path, *, require_audio: 480)

    def check(self, *args):
        self.checks += 1
        self.entered.set()
        assert self.release.wait(5), "the scheduler waited on the checksum"
        return hashlib.file_digest(*args)

    def export(self, source, chapter, target, probe):
        assert source == self.source
        self.exported.append(chapter)
        target.write_bytes(f"episode {chapter}".encode())

    def attach(self, kind="series"):
        self.job = self.submit(kind, count=1)
        self.job.update(fixture_job(), at=self.now)
        self.st = self.worker.state
        self.config = self.st["shows"]["k"]
        if kind == "series":
            self.config["total"] = self.show.total = 10
            self.job.update(
                kind=kind,
                _disc=True,
                title=f"{self.show.target(1)} · Internet Archive DVD（待核对片头）",
            )
            self.job["_file"]["path"] = ROOT + "/disc.iso"
        self.info = self.st["status"]["k"] = dict(
            at=self.now, aired=[1, 2] if kind == "series" else [1], have=[], gaps=[]
        )
        self.source = io.STAGE / self.old / self.job["_file"]["path"]
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"media")
        self.task = self.remote[self.old]
        self.task.update(state="uploading", progress=1, completed=5, amount_left=0)

    def start(self):
        self.sync()
        assert self.entered.wait(5)
        assert not self.worker.archive.future.done()
        assert self.job["state"] == "等待入库"

    def finish_check(self):
        self.worker.wake.clear()
        self.release.set()
        assert self.worker.wake.wait(5)
        assert self.worker.archive.future.done()

    def clean(self):
        assert self.worker.archive.future is None
        assert not list(io.STAGE.glob(".archive-*"))


@pytest.fixture
def box(tmp_path, monkeypatch):
    case = Archive(tmp_path, monkeypatch)
    try:
        yield case
    finally:
        case.release.set()
        case.worker.archive.pool.shutdown(wait=True)
        case.worker.archive.discard()
        case.qb.client.close()


def test_slow_hash_leaves_controls_and_the_next_tick_free_for_a_movie(box):
    box.attach("movie")
    box.start()
    assert box.worker.operations.acquire(blocking=False)
    box.worker.operations.release()
    box.sync()
    assert box.checks == 1 and not box.st["history"]
    box.finish_check()
    assert not library.inventory(box.show)
    box.sync()
    box.clean()
    receipt = box.st["history"]["k"]["1"]
    assert box.job["state"] == "完成" and "disc" not in receipt
    assert Path(receipt["path"]).read_bytes() == box.source.read_bytes() == b"media"
    assert box.info["finished"] and not box.config["enabled"]
    box.sync()
    assert box.checks == 1 and len(box.adds) == 1 and not box.exported


@pytest.mark.parametrize("bad_digest", [False, True])
def test_long_verification_reaches_delivery_or_recovery_once(
    box, monkeypatch, bad_digest
):
    now = 0
    monkeypatch.setattr(preparation, "monotonic", lambda: now)
    box.attach("movie" if bad_digest else "series")
    if bad_digest:
        box.job["_file"]["sha1"] = HASHES[2]
        box.rows.append(release("movie", 1))
    box.start()
    pending = box.worker.archive.future
    now += 1201
    box.worker.cycle()
    assert box.worker.archive.future is pending and not pending.done()
    box.finish_check()
    now += 1
    box.worker.cycle()
    box.clean()
    assert box.checks == 1 and box.source.read_bytes() == b"media"
    if bad_digest:
        assert box.job["_unusable"] and box.job["state"] == "取消"
        assert not box.st["history"] and len(box.adds) == 2
        assert box.control == [("start", HASHES[1])]
    else:
        assert set(box.st["history"]["k"]) == {"1", "2"}
        assert box.job["state"] == "完成" and len(box.adds) == 1


@pytest.mark.parametrize(
    "action", ["stop", "deleteTask", "disabled", "skip", "receipt", "live", "preview"]
)
def test_ineligible_receipt_cannot_publish_or_keep_the_only_slot(
    box, action, monkeypatch
):
    box.attach()
    box.start()
    if action in ("stop", "deleteTask"):
        management.control_task(box.worker, action, box.old, io.QB)
        # Even a stale complete receipt must respect a local stop or cancellation.
        box.task["state"] = "uploading"
    elif action == "disabled":
        box.config["enabled"] = False
    elif action == "skip":
        box.config["skip"] = [1]
    elif action == "receipt":
        box.st["history"]["k"] = {"1": {"path": "already organized"}}
    elif action == "live":
        box.st["live"] = False
    else:
        monkeypatch.setenv("PREVIEW", "1")
    box.finish_check()
    box.worker.cycle()
    box.clean()
    assert not library.inventory(box.show)
    assert box.source.read_bytes() == b"media"
    assert box.st["history"] == (
        {"k": {"1": {"path": "already organized"}}} if action == "receipt" else {}
    )


@pytest.mark.parametrize(
    "change",
    [
        {"hash": HASHES[1]},
        {"save_path": "/other"},
        {"tags": "foreign"},
        {"progress": True},
        {"progress": 2},
        {"progress": 0.9},
        {"state": "checkingUP"},
        "missing",
        "duplicate",
    ],
)
def test_finished_batch_still_requires_one_exact_current_qb_receipt(
    box, change, monkeypatch
):
    now = 0
    monkeypatch.setattr(preparation, "monotonic", lambda: now)
    box.attach()
    box.start()
    box.finish_check()
    if change == "missing":
        box.remote.clear()
    elif change == "duplicate":
        box.remote["duplicate"] = box.task.copy()
    else:
        box.task.update(change)
    box.sync()
    assert not box.st["history"] and not library.inventory(box.show)
    assert box.source.read_bytes() == b"media" and len(box.adds) == 1
    # Transient verification states and missing receipts may keep the batch,
    # but the slot must expire even if no new valid receipt ever arrives.
    now += 1201
    box.remote.clear()
    box.worker.cycle()
    box.clean()


@pytest.mark.parametrize("changed", ["disc", "part"])
def test_changed_disc_or_prepared_version_cannot_be_published(box, changed):
    box.attach()
    box.start()
    box.finish_check()
    path = box.source
    if changed == "part":
        [path] = io.STAGE.glob(".archive-*/*E01*.mkv")
    info = path.stat()
    substitute = path.with_suffix(".other")
    substitute.write_bytes(b"!" * info.st_size)
    os.utime(substitute, ns=(info.st_atime_ns, info.st_mtime_ns))
    substitute.replace(path)
    box.sync()
    box.clean()
    assert box.job["state"] == "异常" and "变化" in box.job["error"]
    assert not box.st["history"] and not library.inventory(box.show)


def test_briefly_missing_qb_receipt_does_not_lose_the_verified_disc(box):
    box.attach()
    box.job["at"] -= 3600
    box.start()
    box.remote.clear()
    box.sync(30)
    assert box.job["state"] == "等待入库"
    box.finish_check()
    box.worker.cycle()
    assert not box.st["history"] and not library.inventory(box.show)
    box.remote[box.old] = box.task
    box.worker.cycle()
    box.clean()
    assert box.checks == 1 and set(box.st["history"]["k"]) == {"1", "2"}
    assert not box.control and len(box.adds) == 1


def test_wrong_movie_digest_never_gets_a_delivery_receipt(box):
    box.attach("movie")
    box.job["_file"]["sha1"] = HASHES[1]
    box.connection = "offline"
    box.start()
    box.finish_check()
    box.sync()
    box.clean()
    assert box.job.get("_unusable") and box.job["state"] == "异常"
    assert not box.st["history"] and not library.inventory(box.show)
    assert box.source.read_bytes() == b"media"


def test_preparation_cannot_be_reused_after_the_selection_changes(box):
    box.attach()
    box.connection = "offline"
    box.start()
    box.job["_file"]["sha1"] = HASHES[1]
    box.finish_check()
    # The first run owns a snapshot. Its valid result is now obsolete.
    assert box.exported == [1, 2]
    [obsolete] = io.STAGE.glob(".archive-*")
    box.entered.clear()
    box.release.clear()
    box.start()
    assert box.checks == 2 and not obsolete.exists()
    assert not box.st["history"] and not library.inventory(box.show)
    box.finish_check()
    box.sync()
    box.clean()
    assert box.job["state"] == "异常" and box.job.get("_unusable")
    assert not box.st["history"] and not library.inventory(box.show)


def test_missing_bonus_file_keeps_other_valid_episodes_and_leaves_a_gap(box):
    box.attach()
    box.info.update(aired=[1, 2, 3], gaps=[1, 2, 3])
    box.start()
    box.finish_check()
    [missing] = io.STAGE.glob(".archive-*/.part-*/*E02*.mkv")
    missing.unlink()
    box.sync()
    box.clean()
    assert box.job["state"] == "完成" and box.info["gaps"] == [2]
    assert set(box.st["history"]["k"]) == {"1", "3"}
    assert set(library.inventory(box.show)) == {1, 3}
    assert {job["n"] for job in box.st["jobs"].values()} == {1, 3}
    assert box.source.read_bytes() == b"media" and len(box.adds) == 1


@pytest.mark.parametrize(
    "failure,failures,attempts",
    [
        (OSError(errno.EIO, "transient read"), 1, 2),
        (subprocess.TimeoutExpired("ffmpeg", 90), 1, 2),
        (delivery.RetryableError("temporary probe error"), 1, 2),
        (OSError("persistent read"), 2, 2),
        (delivery.UnusableRelease("missing audio"), 1, 1),
        (KeyError("streams"), 1, 1),
        (TypeError("bad format"), 1, 1),
        (ValueError("source changed"), 1, 1),
        (subprocess.CalledProcessError(1, "ffmpeg"), 1, 1),
        (FileExistsError("collision"), 1, 1),
    ],
)
def test_failed_extra_never_restarts_the_disc_or_loses_a_verified_sibling(
    box, monkeypatch, failure, failures, attempts
):
    box.attach()
    box.info.update(aired=[1, 2, 3], gaps=[1, 2, 3])
    owner = box.folder / "owner.mkv"
    owner.write_bytes(b"original")
    failed = []

    def export(source, chapter, target, probe):
        assert not box.worker.operations.locked()
        assert all(not p.exists() for p in failed)
        assert not target.exists()
        box.export(source, chapter, target, probe)
        if chapter == 2 and len(failed) < failures:
            failed.append(target.parent)
            target.write_bytes(b"incomplete")
            (target.parent / "other").symlink_to(owner)
            raise failure

    monkeypatch.setattr(episode, "_export", export)
    box.start()
    box.finish_check()
    assert all(not p.exists() for p in failed)
    box.sync()
    box.clean()
    assert box.exported == [1, *([2] * attempts), 3]
    assert box.checks == len(box.adds) == 1 and box.job["state"] == "完成"
    assert "_deliveryRetries" not in box.job
    expected = {1, 2, 3} if attempts > failures else {1, 3}
    assert set(library.inventory(box.show)) == expected
    assert box.info["gaps"] == ([] if 2 in expected else [2])
    receipts = box.st["history"]["k"]
    assert set(map(int, receipts)) == expected
    for n, receipt in receipts.items():
        assert Path(receipt["path"]).read_bytes() == f"episode {n}".encode()
    assert owner.read_bytes() == b"original" and box.source.read_bytes() == b"media"


@pytest.mark.parametrize("failure", ["check", "publish", "save"])
def test_extra_commit_failure_never_repeats_a_copy_or_loses_the_parent_receipt(
    box, monkeypatch, failure
):
    box.attach()
    box.start()
    box.finish_check()
    checked, publish, save = intake.Batch.checked, io.publish_selected, box.worker.save
    checks, copies, failed = [], [], []

    def verify(batch, n):
        checks.append(n)
        if failure == "check" and n == 2 and not failed:
            failed.append(n)
            raise OSError("temporary stat failure")
        return checked(batch, n)

    def deliver(show, job, *args, **kwargs):
        copies.append(job["n"])
        if failure == "publish" and job["n"] == 2:
            failed.append(job["n"])
            raise delivery.RetryableError("temporary destination failure")
        return publish(show, job, *args, **kwargs)

    def persist():
        if failure == "save" and "2" in box.st["history"].get("k", {}) and not failed:
            failed.append(2)
            raise OSError("temporary write failure")
        save()

    monkeypatch.setattr(intake.Batch, "checked", verify)
    monkeypatch.setattr(io, "publish_selected", deliver)
    monkeypatch.setattr(box.worker, "save", persist)
    box.sync()
    box.clean()
    assert failed == [2] and copies == [1, 2]
    assert checks == ([1, 2, 2] if failure == "check" else [1, 2])
    stored = json.loads(box.worker.file.read_text())
    expected = {"1"} if failure == "publish" else {"1", "2"}
    assert set(stored["history"]["k"]) == expected
    assert stored["jobs"][box.old]["state"] == "完成"
    assert box.checks == len(box.adds) == 1


def test_one_disc_publishes_only_still_missing_aired_episodes_and_visible_receipts(box):
    box.attach()
    box.info.update(aired=list(range(1, 10)), have=[4])
    box.config["skip"] = [3]
    history = box.st["history"]["k"] = {"5": {"path": "moved"}}
    local = library.directory(box.show) / (box.show.target(6) + ".mkv")
    local.parent.mkdir(parents=True)
    local.write_bytes(b"owner")
    box.st["jobs"]["busy"] = dict(
        key="k", kind="series", n=7, tag="busy", state="异常", url="other"
    )
    box.start()
    box.finish_check()
    assert box.exported == [1, 2, 8, 9]
    box.config["skip"].append(8)
    history["9"] = {"path": "another receipt"}
    box.sync()
    box.clean()
    assert set(history) == {"1", "2", "5", "9"}
    assert history["5"]["path"] == "moved" and history["9"]["path"] == "another receipt"
    assert set(library.inventory(box.show)) == {1, 2, 6}
    assert local.read_bytes() == b"owner" and box.source.read_bytes() == b"media"
    assert len(box.adds) == 1 and not box.control
    stored = json.loads(box.worker.file.read_text())
    completed = {j["n"]: j for j in stored["jobs"].values() if j["state"] == "完成"}
    assert set(completed) == {1, 2}
    assert completed[2]["_parentTag"] == box.old and "hash" not in completed[2]
    assert transfers.retained_discs(stored, "k") == {(SHA, 5)}
    for compact in (True, False):
        view = public_state(stored, compact=compact, readiness=True)
        assert set(view["_deliveries"]) == {box.old, completed[2]["tag"]}
        for n, job in completed.items():
            receipt = stored["history"]["k"][str(n)]
            assert receipt["disc"] == {"sha1": SHA, "size": 5}
            assert Path(receipt["path"]).read_bytes() == f"episode {n}".encode()
            tag = job["tag"]
            assert view["_deliveries"][tag] == [receipt["device"], *receipt["identity"]]
            public = view["jobs"][tag]
            assert public["n"] == n and public["progress"] == 1
            assert not set(public) & {"_parentTag", "_disc", "_file", "url", "hash"}
