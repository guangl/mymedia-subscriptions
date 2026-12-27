"""Reconcile saved transfer intent with one qB snapshot, then look for replacements."""

import time

from . import io, recovery, switching, transfers
from .video import delivery, selection
from .video.archive import mirrors
from .video.state import SUBMIT_ERROR

# Only a matching downloader receipt may recover an ambiguous submission.
# Local conflicts (wrong episode, unsafe path, existing file) require a user.
RECOVERABLE = (
    "_swap",
    "_rejected",
    "_uncertain",
    "_unusable",
    "_downloadFailed",
    "_selectionFailed",
    "_starting",
    "_missingReceipt",
)


def late_receipt(job):
    # Older releases recorded a lost response as a terminal error. Only
    # reconcile an exact receipt. Do not retry the POST or a local conflict.
    return (
        not job.get("hash")
        and job.get("error")
        in {"ReadTimeout", "WriteTimeout", "RemoteProtocolError", SUBMIT_ERROR}
        and bool(transfers.identity(job))
    )


def active(job):
    state = job["state"]
    if state == "异常":
        return any(job.get(flag) for flag in RECOVERABLE) or late_receipt(job)
    return state not in ("完成", "取消")


def prepare(engine, qb, task, job):
    # Persist the initial choice across a restart or a lost add receipt. The
    # job was submitted stopped; no bytes may be requested before selection.
    with engine.lock:
        if not recovery.enabled(engine.state, job):
            return
        job.pop("_uncertain", None)
        job.pop("_rejected", None)
        job.update(hash=task["hash"], state="等待下载器核对文件", speed=0)
        first = job.setdefault("_selectionSince", time.time())
    checking = task["state"] in ("checkingDL", "checkingResumeData", "allocating")
    if not checking and task["state"] not in recovery.STOPPED:
        raise ValueError("未核实选片前任务已启动")
    try:
        ready = not checking and selection.prepare(qb, job, task)
        if not ready:
            if time.time() - first < switching.GRACE:
                return
            raise ValueError("下载器核对文件超时")
    except ValueError as exc:
        with engine.lock:
            job.pop("_selecting")
            job["_selectionFailed"] = True
            engine.failed(job, exc)
        return
    with engine.lock:
        if not recovery.enabled(engine.state, job):
            return
        job.pop("_selecting")
        job.pop("_selectionSince", None)
        job.update(_starting=time.time(), state="等待下载器启动")
        engine.save()
    try:
        qb.action("start", task["hash"])
    except Exception:
        # A lost response is not proof of failure. Reconcile the exact receipt
        # on the next snapshot, without a second start command.
        with engine.lock:
            engine.log(job["key"], "启动结果待下载器确认")


def poll(engine, qb, tasks, job):
    if "_swap" in job:
        try:
            switching.reconcile(engine, qb, job, tasks)
        except Exception:
            with engine.lock:
                engine.log(job["key"], "换源状态待确认，已保留原任务")
        return None
    try:
        missing = "_missingReceipt" in job
        if missing and not recovery.enabled(engine.state, job):
            return None
        task = tasks.get(job, io.REMOTE)
        if missing or (
            job["state"] == "等待入库"
            and (not task or task["state"] in transfers.RECHECKING)
        ):
            with engine.lock:
                if not recovery.enabled(
                    engine.state, job
                ) or transfers.waiting_for_receipt(engine, job, task, io.REMOTE):
                    return None
        if task and "_starting" in job:
            with engine.lock:
                if (
                    task["state"] in recovery.STOPPED
                    and time.time() - job["_starting"] < switching.GRACE
                ):
                    return None
                job.pop("_starting", None)
                if task["state"] in recovery.STOPPED:
                    engine.failed(job, ValueError("下载器未确认启动，保留已暂停任务"))
                    return None
        if task and job.get("_selecting"):
            return prepare(engine, qb, task, job)
        if (
            not task
            and job["state"] == "异常"
            and not job.get("_rejected")
            and (job.get("_uncertain") or late_receipt(job))
        ):
            return None
        if (
            not job.get("_unusable")
            and not job.get("_selectionFailed")
            and not (job.get("_rejected") and not task)
        ):
            engine.sync_task(qb, job, task)
        if task and task["state"] in ("error", "missingFiles"):
            with engine.lock:
                job.update(state="异常", _downloadFailed=True, error="下载器报告错误")
    except delivery.UnusableRelease as exc:
        with engine.lock:
            job["_unusable"] = True
            engine.failed(job, exc)
    except Exception as exc:
        with engine.lock:
            job.pop("_missingReceipt", None)
            job.pop("_watch", None)
            if (
                isinstance(exc, delivery.RetryableError)
                and job.get("_deliveryRetries", 0) < 2
            ):
                job["_deliveryRetries"] = job.get("_deliveryRetries", 0) + 1
                job.update(state="等待入库", speed=0)
            else:
                if not job.get("hash") and job["state"] in ("提交中", "等待下载器"):
                    job["_uncertain"] = True
                engine.failed(job, exc)
        return None
    needs_check = (
        job.get("_rejected")
        or job.get("_unusable")
        or job.get("_selectionFailed")
        or (task and (task["state"] == "error" or recovery.stalled(task)))
    )
    online = needs_check and recovery.enabled(engine.state, job) and tasks.online(qb)
    with engine.lock:
        reason = recovery.observe(engine.state, job, task, online)
        if (
            not reason
            and recovery.enabled(engine.state, job)
            and mirrors.due(job, task)
        ):
            job["_mirrorChecked"] = True
            return "mirror", None
    return (reason, recovery.sample(task) if task else None) if reason else None


def sync(engine, qb, rows):
    if not engine.state["live"] or recovery.preview():
        return
    tasks = transfers.Tasks(rows)
    with engine.lock:
        engine.downloads = set(tasks.hashes)
        tags = [tag for tag, job in engine.state["jobs"].items() if active(job)]
    for tag in tags:
        # Serialize each receipt with task controls. A slow source lookup
        # must not block pause/cancel or hold the state lock.
        with engine.operations:
            with engine.lock:
                if not engine.state["live"]:
                    break
                job = engine.state["jobs"].get(tag)
                if not job or not active(job):
                    continue
            request = poll(engine, qb, tasks, job)
        if request and request[0] == "mirror":
            mirrors.supplement(engine, qb, job)
        elif request:
            try:
                switching.replace(engine, qb, tasks, job, *request)
            except Exception:
                with engine.lock:
                    engine.log(job["key"], "未确认安全备选，保留原任务")
    if tags:
        with engine.lock:
            engine.save()
