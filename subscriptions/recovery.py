"""Find a different, still eligible release only after a sustained failure."""

import os
import time

from . import anime_library, io, torrent_identity, transfers
from .model import SECONDARY
from .video import library, resources, service
from .video.archive import transport
from .video.model import Video

STOPPED = frozenset(("stoppedDL", "pausedDL"))
MAX_SWITCHES = 2
MAX_SAMPLE_GAP = 120


def seconds(key):
    try:
        value = int(os.getenv(key, "900"))
    except ValueError:
        value = 900
    if key == "QB_STALL_SECONDS" and value == 0:
        return 0
    return max(5, min(value, 86400))


def reset(engine, key=None):
    for job in engine.state["jobs"].values():
        if key is None or key == job["key"]:
            job.pop("_watch", None)
            if "_swap" in job:
                job["_swap"]["cancel"] = True


def capacity(state):
    recent = time.time() - 900
    return max(
        0,
        5
        - sum(
            (job["at"] > recent)
            + (job.get("_swap", {}).get("next", {}).get("at", 0) > recent)
            for job in state["jobs"].values()
            if not (job.get("_parentTag") and job["state"] == "完成")
        ),
    )


def preview():
    return os.getenv("PREVIEW") == "1"


def enabled(state, job):
    config = state["shows"].get(job["key"], {})
    return (
        state["live"]
        and not preview()
        and config.get("enabled")
        and job["n"] not in config.get("skip", ())
        and job["n"] not in config.get("locked", ())
        and str(job["n"]) not in state["history"].get(job["key"], {})
        and not job.get("_manual")
        and job["state"] not in ("取消", "完成")
    )


def sample(task):
    return [
        task.get(key) for key in ("progress", "downloaded", "completed", "amount_left")
    ]


def stalled(task):
    return (
        task
        and task.get("state") in transfers.DOWNLOADING
        and task.get("dlspeed") == 0
        and 0 <= task["progress"] < 1
    )


def observe(state, job, task, online):
    """A stale snapshot, a disconnect or any byte of progress starts a new window."""
    now = time.time()
    watch = job.pop("_watch", None)
    window = seconds("QB_STALL_SECONDS")
    if (
        not enabled(state, job)
        or not window
        or not online
        or job.get("_switches", 0) >= MAX_SWITCHES
    ):
        return None
    if job.get("_rejected") and task is None:
        reason = "source"
    elif not task or not torrent_identity.digest(task.get("hash")):
        return None
    elif (
        job.get("_selectionFailed")
        and task["state"] in STOPPED
        and task["progress"] == 0
    ):
        reason = "selection"
    elif (
        job.get("_unusable")
        and task["progress"] == 1
        and task["state"] in transfers.COMPLETED
    ):
        reason = "unusable"
    elif task["state"] == "error" and task["progress"] < 1:
        reason = "error"
    elif stalled(task):
        point = sample(task)
        if (
            not watch
            or watch["point"] != point
            or not 0 <= now - watch["last"] <= MAX_SAMPLE_GAP
        ):
            watch = dict(since=now, point=point)
        watch["last"] = now
        job["_watch"] = watch
        if now - watch["since"] < window:
            return None
        reason = "idle"
    else:
        return None
    if job.get("_retryAfter", 0) > now or not capacity(state):
        return None
    job["_retryAfter"] = now + seconds("QB_RETRY_SECONDS")
    return reason


def unchanged(reason, task, point):
    if reason == "source":
        return task is None
    if not task or sample(task) != point:
        return False
    if reason == "selection":
        return task["state"] in STOPPED and task["progress"] == 0
    if reason == "unusable":
        return task["progress"] == 1 and task["state"] in transfers.COMPLETED
    if reason == "error":
        return task["state"] == "error" and task["progress"] < 1
    return stalled(task)


def missing(show, number, indexes):
    io.guard(show)
    have = (
        library.inventory(show, indexes)
        if isinstance(show, Video)
        else anime_library.inventory(io.directory(show), show)
    )
    return number not in have


def disc_issue(engine, key, show, row):
    issue = io.disc_issue(show, row)
    if issue:
        with engine.lock:
            engine.log(key, f"E{row['n']} {issue}，已跳过该来源")
    return issue


def candidate(engine, job, show, tasks, *, indexes=None):
    """Reuse the normal filters, including aired episodes, groups, offsets and upgrades."""
    number = job["n"]
    key = job["key"]
    io.guard(show)
    if isinstance(show, Video):
        scan = service.Scan(libraries=indexes if indexes is not None else {})
        if show.kind in ("movie", "series"):
            scan.releases = resources.recovery_cache(number)
        else:  # Private video uses exact catalogue numbers and public BT hashes.
            scan.excluded_hashes = (
                tasks.hashes | set(job.get("_tried", [])) | {transfers.identity(job)}
            )
        result = engine.review_video(key, show, scan, replacing=number)
        if result.errors:
            return None
        rows, picks = result.rows, result.picks
    else:
        rows, picks, *_ = engine.evaluate(key, show, replacing=number)
    if number not in picks:
        return None
    others = {row["url"] for row in rows if row["n"] != number}
    rows = [
        row
        for row in rows
        if row["n"] == number
        and row["reason"] in ("", SECONDARY)
        and (row.get("seeders") is None or row["seeders"] > 0)
    ]
    rows.sort(
        key=lambda row: (
            bool(row.get("seeders")),
            row["score"],
            row.get("seeders") or 0,
        ),
        reverse=True,
    )
    with engine.lock:
        used = others.copy()
        discs = (
            transfers.retained_discs(engine.state, key, replacing=number)
            if any(row.get("_disc") for row in rows)
            else set()
        )
        blocked = (
            tasks.hashes
            | set(job.get("_tried", []))
            | {torrent_identity.magnet(url) for url in others}
        )
        for other in engine.state["jobs"].values():
            if (
                other["key"] == key
                and other["n"] == number
                or other["state"] not in ("取消", "完成")
            ):
                used.add(other["url"])
                blocked.add(transfers.identity(other))
                if "_swap" in other:
                    blocked.add(transfers.identity(other["_swap"]["next"]))
    # Bound the cost of unrelated, malformed or duplicate .torrent URLs.
    attempts = 0
    for row in rows:
        url = row["url"]
        if url in used or (
            row.get("_disc") and service.disc_key(row.get("_file")) in discs
        ):
            continue
        if disc_issue(engine, key, show, row):
            continue
        used.add(url)
        payload = None
        if url.startswith("magnet:"):
            identity = torrent_identity.magnet(url)
        else:
            if (
                attempts >= 3
                or isinstance(show, Video)
                and not (
                    show.kind in ("series", "movie")
                    and row.get("_file")
                    and transport.identifier(url)
                )
            ):
                continue
            attempts += 1
            try:
                payload, identity = io.QB.source(url)
            except torrent_identity.Rejected:
                continue
        if identity and identity not in blocked:
            return row, identity, payload
    return None
