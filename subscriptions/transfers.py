"""Queue transitions shared by anime and video. Callers hold the state lock."""

import time
from uuid import uuid4

from . import torrents
from .video import service as video
from .video.model import Video

COMPLETED = {"uploading", "stalledUP", "pausedUP", "stoppedUP", "forcedUP", "queuedUP"}


def reserve(engine, key, show, number, release, have):
    if number in engine.busy(key) or (
        number in have and not getattr(show, "upgrade", False)
    ):
        return None
    jobs = engine.state["jobs"]
    if any(
        j["url"] == release["url"] and j["state"] not in ("完成", "取消")
        for j in jobs.values()
    ):
        return None
    tag = "af-" + uuid4().hex
    job = dict(**release, key=key, tag=tag, state="提交中", at=time.time(), progress=0)
    if isinstance(show, Video):
        job["kind"] = show.kind
    jobs[tag] = job
    # A crash after submission must leave a tag that can be reconciled on restart.
    engine.save()
    return job


def advance(engine, job, task, stage):
    if task is None:
        if time.time() - job["at"] > 180:
            raise ValueError("未找到对应任务，请检查重复种子或下载器")
        return None
    if task["save_path"].rstrip("/") != stage + "/" + job["tag"]:
        raise ValueError("保存路径不符")
    job.update(
        progress=task["progress"],
        speed=task.get("dlspeed", 0),
        eta=task.get("eta", 0),
        hash=task["hash"],
        state=task["state"],
    )
    if task["state"] in ("error", "missingFiles"):
        raise ValueError("下载器报告错误")
    if task["progress"] < 1:
        if time.time() - max(task.get("last_activity", 0), job["at"]) > 86400:
            engine.log(job["key"], f"E{job['n']} 下载停滞", True)
        if torrents.release_id(job.get("url", "")) and not job.get("trackerChecked"):
            return "tracker"
        return None
    return "install" if task["state"] in COMPLETED else None


def complete(engine, show, job, receipt):
    state = engine.state
    key = job["key"]
    state["history"].setdefault(key, {})[str(job["n"])] = receipt
    state["shows"][key]["updated"] = time.time()
    job.update(state="完成", path=receipt["path"])
    if isinstance(show, Video):
        video.delivered(
            state["shows"][key],
            state["status"].setdefault(key, {}),
            job["n"],
            engine.busy(key),
        )
    engine.log(key, f"E{job['n']} 已入库", True)
