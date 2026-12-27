"""Pause-first qB handoff. The old payload is never moved, overwritten or deleted."""

import time

from . import io, torrent_identity, transfers
from .recovery import (
    STOPPED,
    candidate,
    capacity,
    disc_issue,
    enabled,
    missing,
    sample,
    seconds,
    unchanged,
)
from .video import selection
from .video.model import parse_show

ACTIVE = transfers.DOWNLOADING | {"queuedDL", "allocating"}
GRACE = 180


def replace(engine, qb, tasks, job, reason, point):
    """Never hold either state lock while discovering a fallback."""

    with engine.lock:
        saved = engine.state["shows"].get(job["key"])
        if not saved or not enabled(engine.state, job):
            return
        if reason == "source" and transfers.identity(job) in tasks.hashes:
            # A duplicate rejection is not evidence the release failed.
            return
        show = parse_show(saved)
    # A single handoff probes presence at several boundaries. Reuse only
    # the top-level directory index, whose mount identity and times are checked.
    indexes = {}
    result = candidate(engine, job, show, tasks, indexes=indexes)
    if not result:
        return
    _, identity, _ = result
    with engine.operations:
        with engine.lock:
            state = engine.state
            if (
                not enabled(state, job)
                or state["shows"].get(job["key"]) != show.model_dump()
                or not capacity(state)
                or "_swap" in job
                or (reason == "idle" and "_watch" not in job)
                or transfers.taken(engine, identity)
            ):
                return
        if not missing(show, job["n"], indexes):
            return
        current = transfers.Tasks(qb.tasks())
        task = current.get(job, io.REMOTE)
        if (
            identity in current.hashes
            or (reason == "source" and transfers.identity(job) in current.hashes)
            or not current.online(qb)
            or not unchanged(reason, task, point)
        ):
            with engine.lock:
                job.pop("_watch", None)
            return
        if not disc_issue(engine, job["key"], show, result[0]):
            begin(engine, qb, job, show, reason, point, result, indexes)


def begin(engine, qb, job, show, reason, point, result, indexes):
    row, identity, payload = result
    new = transfers.new_job(job["key"], show, row)
    with engine.lock:
        job.pop("_watch", None)
        job["_switches"] = job.get("_switches", 0) + 1
        job.setdefault("_tried", []).append(identity)
        new.update(
            _expected=identity, _switches=job["_switches"], _tried=list(job["_tried"])
        )
        job["_swap"] = dict(
            next=new, phase="offer", at=time.time(), point=point, reason=reason
        )
        # Write the new tag, expected hash and directory before the only POST.
        engine.save()
    try:
        qb.add(new, stopped=True, payload=payload)
    except torrent_identity.Rejected:
        close(engine, job, False)
        return
    except Exception:
        # The server may have accepted the body. Only reconcile by tag on restart.
        return
    reconcile(engine, qb, job, transfers.Tasks(qb.tasks()), indexes=indexes)


def close(engine, job, changed):
    with engine.lock:
        new = job.pop("_swap")["next"]
        new["_retryAfter"] = job["_retryAfter"] = time.time() + seconds(
            "QB_RETRY_SECONDS"
        )
        if changed:
            job.update(state="取消", speed=0, _replaced=new["tag"])
            job.pop("error", None)
            new.update(state="等待下载器", hash=new["_expected"])
            engine.downloads.add(new["_expected"])
            engine.log(job["key"], f"E{job['n']} 已切换同集来源，原件保留", True)
        else:
            new.update(state="取消", speed=0)
            engine.log(job["key"], f"E{job['n']} 备选任务未启动，保留原任务")
        engine.state["jobs"][new["tag"]] = new
        engine.save()


def phase(engine, job, name):
    with engine.lock:
        job["_swap"].update(phase=name, at=time.time())
        engine.save()


def park(qb, job, tasks):
    """Verify the standby is stopped before releasing the former download."""
    new = tasks.get(job["_swap"]["next"], io.REMOTE)
    if new and new["state"] not in STOPPED | transfers.COMPLETED:
        qb.action("stop", new["hash"])
        new = transfers.Tasks(qb.tasks()).get(job["_swap"]["next"], io.REMOTE)
        if new and new["state"] not in STOPPED | transfers.COMPLETED:
            raise ValueError("正在暂停备选任务，请稍后重试")


def cancel(engine, qb, job, tasks):
    """User controls supersede an in-flight handoff. Never resume either task here."""
    park(qb, job, tasks)
    close(engine, job, False)


def eligible(engine, job, indexes):
    if job["_swap"].get("cancel") or not enabled(engine.state, job):
        return False
    try:
        return missing(parse_show(engine.state["shows"][job["key"]]), job["n"], indexes)
    except (OSError, ValueError):
        return False


def reconcile(engine, qb, job, tasks, *, indexes=None):
    """Resume a saved handoff. Confirm each command before touching the other task."""
    swap = job["_swap"]
    indexes = {} if indexes is None else indexes
    paused_by_us = swap["reason"] in ("idle", "error")
    # A synchronous qB can finish in one tick. Asynchronous commands wait
    # for the next snapshot. No control command is replayed on a lost response.
    for _ in range(5):
        step = swap["phase"]
        try:
            old = tasks.get(job, io.REMOTE)
            new = tasks.get(swap["next"], io.REMOTE)
        except ValueError:
            if step == "offer":
                # No command has touched the original. Do not control a foreign task.
                return close(engine, job, False)
            raise
        expired = time.time() - swap["at"] >= GRACE
        live = enabled(engine.state, job)
        if step == "offer":
            if not new:
                if expired:
                    close(engine, job, False)
                return
            if new["state"] not in STOPPED:
                if new["state"] in ACTIVE or expired:
                    cancel(engine, qb, job, tasks)
                return
            if "_file" in swap["next"]:
                try:
                    ready = selection.prepare(qb, swap["next"], new)
                except ValueError:
                    return close(engine, job, False)
                if not ready:
                    if expired:
                        close(engine, job, False)
                    return
                # Selection can require several network round trips. Re-check
                # ownership and progress immediately before stopping the old task.
                tasks = transfers.Tasks(qb.tasks())
                old = tasks.get(job, io.REMOTE)
                new = tasks.get(swap["next"], io.REMOTE)
                if not new or new["state"] not in STOPPED:
                    return cancel(engine, qb, job, tasks)
            if not unchanged(swap["reason"], old, swap["point"]) or not eligible(
                engine, job, indexes
            ):
                return close(engine, job, False)
            if not tasks.online(qb):
                return close(engine, job, False)
            if paused_by_us:
                phase(engine, job, "stop")
                qb.action("stop", old["hash"])
                tasks = transfers.Tasks(qb.tasks())
                continue
            step = "stop"
        if step == "stop":
            if paused_by_us and (not old or old["state"] not in STOPPED):
                if expired or (old and old["progress"] >= 1):
                    cancel(engine, qb, job, tasks)
                return
            if not live:
                return cancel(engine, qb, job, tasks)
            if (
                not new
                or new["state"] not in STOPPED
                or (
                    paused_by_us
                    and (
                        sample(old) != swap["point"]
                        or not eligible(engine, job, indexes)
                    )
                )
            ):
                phase(engine, job, "restore")
                continue
            if not tasks.online(qb):
                phase(engine, job, "restore")
                continue
            if "_file" in swap["next"]:
                # A restart or an operator changing priorities during the stop
                # handshake invalidates the previous file-list confirmation.
                try:
                    confirmed = selection.prepare(qb, swap["next"], new)
                except ValueError:
                    confirmed = False
                if not confirmed:
                    phase(engine, job, "restore")
                    continue
            phase(engine, job, "start")
            try:
                qb.action("start", new["hash"])
            except Exception:
                # Check for a successful start despite a missing HTTP response.
                phase(engine, job, "check")
            tasks = transfers.Tasks(qb.tasks())
            continue
        if step in ("start", "check"):
            if new and (
                new["state"] in ACTIVE
                or (new["progress"] == 1 and new["state"] in transfers.COMPLETED)
            ):
                if not live or (paused_by_us and old and old["state"] not in STOPPED):
                    return cancel(engine, qb, job, tasks)
                return close(engine, job, True)
            if (
                step == "start"
                and not expired
                and (not new or new["state"] not in ("error", "missingFiles"))
            ):
                return
            phase(engine, job, "restore")
            continue
        if step == "restore":
            park(qb, job, tasks)
            if live and paused_by_us and old and old["state"] in STOPPED:
                phase(engine, job, "restoring")
                qb.action("start", old["hash"])
                tasks = transfers.Tasks(qb.tasks())
                continue
            return close(engine, job, False)
        if step == "restoring":
            if old and old["state"] not in STOPPED or expired:
                close(engine, job, False)
            return
