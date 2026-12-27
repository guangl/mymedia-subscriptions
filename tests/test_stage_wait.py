"""A completed qB download can precede an atomic publish on the local mirror."""

import shutil
import subprocess
from runpy import run_path

import pytest
from test_recovery import NAMES, Fixture
from test_video_delivery import make_sample

from subscriptions import io, management
from subscriptions.video.state import public_state


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    return make_sample(tmp_path_factory.mktemp("local-stage") / "sample.mkv")


@pytest.fixture
def box(tmp_path, monkeypatch):
    fixture = Fixture(tmp_path, monkeypatch)
    try:
        yield fixture
    finally:
        fixture.qb.client.close()


def complete(box, kind="movie"):
    box.submit(kind)
    task = box.remote[box.old]
    task.update(progress=1, state="stalledUP", amount_left=0, completed=1000)
    return task


@pytest.mark.parametrize("kind", ["movie", "series", "anime", "av"])
def test_completed_transfer_waits_for_atomic_directory_after_restart(box, sample, kind):
    complete(box, kind)
    box.sync(3600)  # Download time does not consume the mirror's window.
    started = box.now
    pending = io.STAGE / (".incoming-" + box.old)
    pending.mkdir()
    shutil.copyfile(sample, pending / (NAMES[kind] + ".mkv"))
    for delta in (30, 90, 600, 1079):
        box.restart()
        box.sync(delta)
        [job] = box.active()
        assert job["state"] == "等待入库" and job["progress"] == 1
        assert job["_stageWaitSince"] == started
        assert "_deliveryRetries" not in job
        assert not box.worker.state["history"] and not box.worker.state["outbox"]
        assert not (io.STAGE / box.old).exists()
        for compact in (False, True):
            visible = public_state(box.worker.state, compact=compact, readiness=True)
            assert "_stageWaitSince" not in visible["jobs"][box.old]
            assert not visible["_deliveries"]

    pending.rename(io.STAGE / box.old)
    box.restart()
    box.sync()
    job = box.worker.state["jobs"][box.old]
    assert job["state"] == "完成" and "_stageWaitSince" not in job
    assert box.worker.state["history"]["k"]["1"]["path"] == job["path"]
    assert not box.searches and not box.control and len(box.adds) == 1


def test_sync_timeout_is_bounded_across_restart_and_manual_retry(box, sample):
    complete(box)
    box.sync()
    box.restart()
    box.sync(1799)
    assert box.active()[0]["state"] == "等待入库"
    box.restart()
    box.sync(1)
    [job] = box.active()
    assert job["state"] == "异常" and "同步超时" in job["error"]
    assert not box.worker.state["history"]
    folder = io.STAGE / box.old
    folder.mkdir()
    shutil.copyfile(sample, folder / (NAMES["movie"] + ".mkv"))
    box.restart()
    box.sync(30)
    assert box.active()[0]["state"] == "异常"
    management.control_task(box.worker, "retry", box.old, io.QB)
    box.sync()
    assert box.worker.state["jobs"][box.old]["state"] == "完成"
    assert not box.control and len(box.adds) == 1


@pytest.mark.parametrize(
    "fault",
    [
        "path",
        "hash",
        "duplicate",
        "file",
        "directory-link",
        "broken-link",
        "marker",
        "marker-link",
        "empty-directory",
        "invalid-progress",
    ],
)
def test_missing_leaf_is_the_only_waitable_handoff_error(box, fault):
    task = complete(box)
    stage = io.STAGE / box.old
    marker = io.STAGE / io.MARKER
    if fault == "path":
        task["save_path"] = io.REMOTE + "/different"
    elif fault == "hash":
        task["hash"] = "e" * 40
    elif fault == "duplicate":
        box.remote["foreign"] = dict(task)
    elif fault == "file":
        stage.write_bytes(b"not a directory")
    elif fault == "directory-link":
        stage.symlink_to(box.folder, target_is_directory=True)
    elif fault == "broken-link":
        stage.symlink_to(box.folder / "missing", target_is_directory=True)
    elif fault == "marker":
        marker.unlink()
    elif fault == "marker-link":
        marker.unlink()
        marker.symlink_to(io.ROOT / io.MARKER)
    elif fault == "empty-directory":
        stage.mkdir()
    elif fault == "invalid-progress":
        task["progress"] = 2
    box.sync()
    [job] = box.active()
    assert job["state"] == "异常" and "_stageWaitSince" not in job
    assert not box.worker.state["history"]
    assert len(box.adds) == 1 and not box.searches and not box.control


def test_each_waiting_poll_rechecks_the_task_and_mapping(box):
    task = complete(box)
    box.sync()
    assert box.active()[0]["state"] == "等待入库"
    task["save_path"] = "/mismatched"
    box.restart()
    box.sync(30)
    assert box.active()[0]["state"] == "异常"
    assert not box.control and len(box.adds) == 1


@pytest.mark.parametrize("kind", ["movie", "series", "av", "anime"])
def test_old_download_can_rejoin_one_complete_receipt_after_qb_restart(
    box, kind, sample
):
    task = complete(box, kind)
    box.sync(3600)
    started = box.now
    box.remote.clear()
    box.sync(30)
    assert box.active()[0]["state"] == "等待入库"
    box.restart()
    box.sync(179)
    assert box.active()[0]["state"] == "等待入库"
    box.sync(1)
    [job] = box.active()
    assert job["state"] == "异常" and job["_stageWaitSince"] == started
    events = box.worker.state["events"].copy()
    folder = io.STAGE / box.old
    folder.mkdir()
    shutil.copyfile(sample, folder / (NAMES[kind] + ".mkv"))
    box.restart()
    box.sync(30)
    assert box.worker.state["events"] == events
    box.remote[box.old] = dict(task, state="checkingResumeData", progress=0)
    box.sync(30)
    assert not box.worker.state["history"]
    box.restart()
    box.remote[box.old] = task
    box.sync(30)
    job = box.worker.state["jobs"][box.old]
    assert job["state"] == "完成" and "_missingReceipt" not in job
    assert box.worker.state["history"]["k"]["1"]["path"] == job["path"]
    assert not box.control and not box.searches and len(box.adds) == 1


@pytest.mark.parametrize(
    "fault", ["hash", "path", "duplicate", "tag", "progress", "state"]
)
def test_conflicting_returned_receipt_needs_manual_review(box, fault, sample):
    task = complete(box)
    box.sync(3600)
    box.remote.clear()
    box.sync(1)
    box.sync(181)
    folder = io.STAGE / box.old
    folder.mkdir()
    shutil.copyfile(sample, folder / (NAMES["movie"] + ".mkv"))
    row = box.remote[box.old] = task.copy()
    if fault == "hash":
        row["hash"] = "f" * 40
    elif fault == "path":
        row["save_path"] = "/other"
    elif fault == "duplicate":
        box.remote["other"] = task.copy()
    elif fault == "tag":
        row["tags"] = "foreign"
    elif fault == "progress":
        row["progress"] = True
    else:
        row.update(state="stalledDL", progress=0.2)
    box.restart()
    box.sync(1)
    box.remote = {box.old: task}
    box.restart()
    box.sync(30)
    [job] = box.active()
    assert job["state"] == "异常" and "_missingReceipt" not in job
    assert not box.worker.state["history"] and not box.control and len(box.adds) == 1


@pytest.mark.parametrize("action", ["stop", "deleteTask", "skip", "disable"])
def test_restored_receipt_cannot_override_a_user_decision(box, action, sample):
    task = complete(box)
    box.sync(3600)
    box.remote.clear()
    box.sync(30)
    if action in ("stop", "deleteTask"):
        management.control_task(box.worker, action, box.old, io.QB)
    elif action == "skip":
        box.worker.state["shows"]["k"]["skip"] = [1]
    else:
        box.worker.state["shows"]["k"]["enabled"] = False
    box.worker.save()
    folder = io.STAGE / box.old
    folder.mkdir()
    shutil.copyfile(sample, folder / (NAMES["movie"] + ".mkv"))
    box.restart()
    box.remote[box.old] = task
    box.sync(30)
    assert not box.worker.state["history"] and not box.control and len(box.adds) == 1
    if action == "deleteTask":
        assert box.worker.state["jobs"][box.old]["state"] == "取消"


def test_retry_after_corrected_mapping_starts_a_new_mirror_window(box, sample):
    task = complete(box)
    box.sync()
    original = task["save_path"]
    task["save_path"] = "/mismatched"
    box.sync(30)
    assert box.active()[0]["state"] == "异常"
    task["save_path"] = original
    box.now += 1800
    box.restart()
    management.control_task(box.worker, "retry", box.old, io.QB)
    box.restart()
    assert "_stageWaitSince" not in box.active()[0]
    box.sync()
    assert box.active()[0]["_stageWaitSince"] == box.now
    box.sync(1799)
    assert box.active()[0]["state"] == "等待入库"
    folder = io.STAGE / box.old
    folder.mkdir()
    shutil.copyfile(sample, folder / (NAMES["movie"] + ".mkv"))
    box.sync()
    assert box.worker.state["jobs"][box.old]["state"] == "完成"
    assert not box.searches and not box.control and len(box.adds) == 1


@pytest.mark.parametrize("root", ["ROOT", "STAGE"])
@pytest.mark.parametrize("fault", ["linked-marker", "linked-root"])
def test_mirror_arrival_rejects_replaced_mount_or_marker_links(
    box, sample, root, fault
):
    complete(box)
    box.sync()
    assert box.active()[0]["state"] == "等待入库"
    folder = io.STAGE / box.old
    folder.mkdir()
    shutil.copyfile(sample, folder / (NAMES["movie"] + ".mkv"))
    path = getattr(io, root)
    if fault == "linked-marker":
        path = path / io.MARKER
    original = path.rename(box.folder / "original")
    path.symlink_to(original, target_is_directory=original.is_dir())
    box.restart()
    box.sync(30)
    assert box.worker.state["jobs"][box.old]["state"] == "异常"
    assert not box.worker.state["history"]
    assert not box.searches and not box.control and len(box.adds) == 1


@pytest.mark.parametrize("setting", ["LIBRARY", "STAGE"])
def test_startup_does_not_resolve_away_a_configured_mount_link(
    box, monkeypatch, setting
):
    root = io.ROOT if setting == "LIBRARY" else io.STAGE
    link = box.folder / "mount-link"
    link.symlink_to(root, target_is_directory=True)
    monkeypatch.setenv(setting, str(link))
    # Read startup settings again without changing the running module.
    isolated = run_path(io.__file__, run_name="subscriptions._stage_io")
    with pytest.raises(ValueError, match=setting):
        isolated["guard"]()


@pytest.mark.parametrize("progress", [True, 2, 1.01])
def test_mirror_arrival_requires_a_numeric_complete_receipt(box, sample, progress):
    task = complete(box)
    box.sync()
    assert box.active()[0]["state"] == "等待入库"
    folder = io.STAGE / box.old
    folder.mkdir()
    shutil.copyfile(sample, folder / (NAMES["movie"] + ".mkv"))
    task["progress"] = progress
    box.restart()
    box.sync(30)
    [job] = box.active()
    assert job["state"] == "异常" and "核实下载任务" in job["error"]
    assert not box.worker.state["history"]
    assert not box.searches and not box.control and len(box.adds) == 1


def test_mirror_wait_never_consumes_probe_retries(box, monkeypatch):
    complete(box)
    for _ in range(5):
        box.sync(30)
    stage = io.STAGE / box.old
    stage.mkdir()
    (stage / (NAMES["movie"] + ".mkv")).write_bytes(b"fixture")

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("ffprobe", 40)

    monkeypatch.setattr(io, "probe", timeout)
    for expected in ("等待入库", "等待入库", "异常"):
        box.restart()
        box.sync(30)
        assert box.active()[0]["state"] == expected
    assert len(box.adds) == 1 and not box.searches and not box.control
