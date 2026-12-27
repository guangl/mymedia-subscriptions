"""Join completed downloader receipts to independently verified library files."""

from ... import io, recovery, transfers
from .. import library
from . import episode


def _extras(engine, show, job):
    if not job.get("_disc"):
        return set()
    state = engine.state
    key = job["key"]
    info = state["status"].get(key, {})
    return (
        set(info.get("aired", []))
        - set(info.get("have", []))
        - set(show.skip)
        - engine.busy(key)
        - {int(n) for n in state["history"].get(key, {})}
    )


def _child(show, parent, n):
    release = dict(
        n=n,
        title=f"{show.target(n)} · Internet Archive DVD",
        url=parent["url"],
        score=parent["score"],
    )
    job = transfers.new_job(parent["key"], show, release)
    job.update(progress=1, _parentTag=parent["tag"])
    return job


def _publish(show, parent, job, stage, batch):
    io.guard(show)
    try:
        path = batch.checked(job["n"])
    except OSError as exc:
        if job is parent or not episode.transient(exc):
            raise
        # Retry only the metadata check. Never replay a potentially large
        # cross-volume copy while holding the scheduler's operation lock.
        path = batch.checked(job["n"])
    receipt = io.publish_selected(
        show, job, None, stage, [path], measured=batch.measured
    )
    if parent.get("_disc"):
        receipt["disc"] = {k: parent["_file"][k] for k in ("sha1", "size")}
    return receipt


def deliver(engine, show, job):
    # Called under the operation lock, on a fresh, complete qB snapshot.
    with engine.lock:
        enabled = recovery.enabled(engine.state, job)
        extra = _extras(engine, show, job) if enabled else set()
    if not enabled:
        if engine.archive.tag == job["tag"]:
            engine.archive.discard()
        return None
    io.guard(show)
    stage = io.stage_directory(job["tag"])
    if extra:
        extra.difference_update(library.inventory(show))
    with engine.archive.poll(stage, job, show, io.probe, extra) as batch:
        with engine.lock:
            job.pop("_stageWaitSince", None)
            if not batch:
                job.update(state="等待入库", speed=0)
                return None
        receipt = _publish(show, job, job, stage, batch)
        # Each other chapter needs its own valid card, file and receipt, with
        # no separate qB task. Save each before advancing to the next one.
        for n in sorted(extra & batch.parts.keys()):
            child = _child(show, job, n)
            try:
                delivered = _publish(show, job, child, stage, batch)
            except (ValueError, OSError):
                with engine.lock:
                    engine.log(job["key"], f"E{n} 未能交付，保留原盘和已有文件")
                continue
            with engine.lock:
                engine.state["jobs"][child["tag"]] = child
                transfers.complete(engine, show, child, delivered)
                try:
                    engine.save()
                except OSError:
                    # Keep the completed child in memory. The scheduler saves
                    # the entire state again when recording the main episode.
                    engine.log(job["key"], f"E{n} 交付记录将随主集保存")
        return receipt
