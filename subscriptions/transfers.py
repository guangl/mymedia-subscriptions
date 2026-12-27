"""Queue transitions shared by anime and video. Callers hold the state lock."""

import time
from uuid import uuid4

from . import torrent_identity, torrents
from .video import service as video
from .video.model import Video

DOWNLOADING = frozenset(
    ("downloading", "stalledDL", "forcedDL", "metaDL", "forcedMetaDL")
)
COMPLETED = {"uploading", "stalledUP", "pausedUP", "stoppedUP", "forcedUP", "queuedUP"}


def tags(task):
    value = task.get("tags", "")
    if not isinstance(value, str):
        return set()
    return {tag.strip() for tag in value.split(",") if tag.strip()}


def owned_tags(jobs):
    return set(jobs) | {
        job["_swap"]["next"]["tag"] for job in jobs.values() if "_swap" in job
    }


class Tasks:
    """A tag is useful only when it identifies exactly one task."""

    def __init__(self, rows):
        self.by_tag = {}
        self.hashes = set()
        self.connected = None
        for task in rows:
            self.hashes.add(torrent_identity.digest(task.get("hash")))
            for tag in tags(task):
                self.by_tag.setdefault(tag, []).append(task)
        self.hashes.discard("")

    def get(self, job, stage):
        matches = self.by_tag.get(job["tag"], [])
        if len(matches) > 1:
            raise ValueError("下载任务标记重复，请核实下载器")
        if matches:
            task = matches[0]
            verify(job, task, stage)
            return task
        return None

    def online(self, qb):
        if self.connected is None:
            try:
                self.connected = qb.connected() is True
            except Exception:
                self.connected = False
        return self.connected


def verify(job, task, stage):
    if task["save_path"].rstrip("/") != stage + "/" + job["tag"]:
        raise ValueError("保存路径不符")
    expected = job.get("_expected") or torrent_identity.magnet(job.get("url", ""))
    if (expected and expected != torrent_identity.digest(task["hash"])) or (
        job.get("hash") and job["hash"].lower() != task["hash"].lower()
    ):
        raise ValueError("下载任务标识不符")


def identity(job):
    return (
        torrent_identity.digest(job.get("hash"))
        or job.get("_expected")
        or torrent_identity.magnet(job.get("url", ""))
    )


def taken(engine, digest, *, except_tag=None):
    if not digest:
        return False
    if digest in engine.downloads:
        return True
    return any(
        job["tag"] != except_tag
        and job["state"] not in ("完成", "取消")
        and (
            identity(job) == digest
            or identity(job.get("_swap", {}).get("next", {})) == digest
        )
        for job in engine.state["jobs"].values()
    )


def new_job(key, show, release):
    tag = "af-" + uuid4().hex
    job = dict(**release, key=key, tag=tag, state="提交中", at=time.time(), progress=0)
    if isinstance(show, Video):
        job["kind"] = show.kind
    return job


def reserve(engine, key, show, number, release, have):
    if number in engine.busy(key) or (
        number in have and not getattr(show, "upgrade", False)
    ):
        return None
    jobs = engine.state["jobs"]
    candidate = torrent_identity.magnet(release["url"])
    if taken(engine, candidate) or any(
        j["url"] == release["url"] and j["state"] not in ("完成", "取消")
        for j in jobs.values()
    ):
        return None
    job = new_job(key, show, release)
    jobs[job["tag"]] = job
    # A crash after submission must leave a tag that can be reconciled on restart.
    engine.save()
    return job


def advance(engine, job, task, stage):
    if task is None:
        if time.time() - job["at"] > 180:
            raise ValueError("未找到对应任务，请检查重复种子或下载器")
        return None
    verify(job, task, stage)
    job.pop("_uncertain", None)
    job.pop("_rejected", None)
    job.pop("_downloadFailed", None)
    job.pop("error", None)
    job.update(
        progress=task["progress"],
        speed=task.get("dlspeed", 0),
        eta=task.get("eta", 0),
        hash=task["hash"],
        state=task["state"],
    )
    if task["progress"] < 1:
        if task["state"] not in DOWNLOADING:
            return None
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
