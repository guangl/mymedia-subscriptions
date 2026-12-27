"""Reconcile saved transfer intent with one qB snapshot, then look for replacements."""

from . import io, recovery, switching, transfers
from .video import delivery
from .video.state import SUBMIT_ERROR

# Only a matching downloader receipt may recover an ambiguous submission.
# Local conflicts (wrong episode, unsafe path, existing file) require a user.
RECOVERABLE = ("_swap", "_rejected", "_uncertain", "_unusable", "_downloadFailed")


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


def poll(engine, qb, tasks, job):
    if "_swap" in job:
        try:
            switching.reconcile(engine, qb, job, tasks)
        except Exception:
            with engine.lock:
                engine.log(job["key"], "换源状态待确认，已保留原任务")
        return None
    try:
        task = tasks.get(job, io.REMOTE)
        if (
            not task
            and job["state"] == "异常"
            and not job.get("_rejected")
            and (job.get("_uncertain") or late_receipt(job))
        ):
            return None
        if not job.get("_unusable") and not (job.get("_rejected") and not task):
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
        or (task and (task["state"] == "error" or recovery.stalled(task)))
    )
    online = needs_check and recovery.enabled(engine.state, job) and tasks.online(qb)
    with engine.lock:
        reason = recovery.observe(engine.state, job, task, online)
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
        if request:
            try:
                switching.replace(engine, qb, tasks, job, *request)
            except Exception:
                with engine.lock:
                    engine.log(job["key"], "未确认安全备选，保留原任务")
    if tags:
        with engine.lock:
            engine.save()
