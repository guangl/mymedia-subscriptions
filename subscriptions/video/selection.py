"""Choose one verified Archive file while the downloader is still stopped."""

import re
from pathlib import PurePosixPath
from unicodedata import normalize

import httpx

from .. import io, torrent_identity, transfers
from ..model import VIDEO
from .archive import transport

_INVALID = "无法核实下载文件清单"


def _safe(path, root):
    return (
        isinstance(path, str)
        and path.startswith(root + "/")
        and path.isprintable()
        and not any(c in path for c in "\\:")
        and all(p not in ("", ".", "..") for p in path.split("/"))
    )


def _target(job):
    item = job["_file"]
    url = job.get("url")
    root = transport.identifier(url)
    if not root or not isinstance(item, dict):
        raise ValueError(_INVALID)
    path, size = item.get("path"), item.get("size")
    if not _safe(path, root):
        raise ValueError(_INVALID)
    suffix = PurePosixPath(path).suffix.lower()
    disc = suffix == ".iso" and job.get("kind") == "series" and job.get("_disc")
    if (
        (suffix not in VIDEO and not disc)
        or type(size) is not int
        or not 0 < size < 2**63
        or not torrent_identity.digest(item.get("sha1"))
    ):
        raise ValueError(_INVALID)
    return root, (path, size)


def _receipt(job, task):
    # Tasks.get checks uniqueness in the caller's snapshot. Bind this mutation
    # to that exact receipt, including the original, pre-submission BT hash.
    if not isinstance(task, dict):
        raise ValueError("无法核实下载任务")
    tag = job.get("tag")
    key = torrent_identity.digest(task.get("hash"))
    if (
        not key
        or key != torrent_identity.digest(job.get("_expected") or job.get("hash"))
        or (job.get("hash") and key != torrent_identity.digest(job["hash"]))
        or not isinstance(tag, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", tag)
        or tag not in transfers.tags(task)
        or not isinstance(task.get("save_path"), str)
        or task.get("state") not in ("stoppedDL", "pausedDL")
        or type(task.get("progress")) not in (int, float)
        or task["progress"] != 0
        or any(
            type(task.get(field, 0)) is not int or task.get(field, 0) != 0
            for field in ("completed", "downloaded", "downloaded_session", "dlspeed")
        )
    ):
        raise ValueError("下载任务未停止、已有进度或无法核实")
    transfers.verify(job, task, io.REMOTE)
    return key


def _files(qb, key, root):
    reply = qb.client.get(qb.url + "torrents/files", params={"hash": key})
    if reply.status_code in (204, 404, 409):
        return {}, set()
    try:
        rows = reply.raise_for_status().json()
    except ValueError:
        raise ValueError(_INVALID) from None
    if not isinstance(rows, list):
        raise ValueError(_INVALID)
    names, files, enabled = set(), {}, set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(_INVALID)
        index, path, size = row.get("index"), row.get("name"), row.get("size")
        priority, progress = row.get("priority"), row.get("progress")
        if (
            type(index) is not int
            or not 0 <= index < 2**31
            or index in files
            or not _safe(path, root)
            or type(size) is not int
            or not 0 <= size < 2**63
            or type(priority) is not int
            or priority not in (0, 1, 6, 7)
            or type(progress) not in (int, float)
            or progress != 0
        ):
            raise ValueError(_INVALID)
        # Reject filesystem aliases, but require the exact source spelling to select.
        name = normalize("NFC", path).casefold()
        if name in names:
            raise ValueError(_INVALID)
        names.add(name)
        files[index] = (path, size)
        if priority:
            enabled.add(index)
    return files, enabled


def _change(qb, key, root, files, indices, priority):
    ids = "|".join(str(i) for i in sorted(indices))
    reply = qb.client.post(
        qb.url + "torrents/filePrio",
        data={"hash": key, "id": ids, "priority": priority},
    )
    if reply.status_code in (404, 409):
        return set()
    reply.raise_for_status()
    current, enabled = _files(qb, key, root)
    if current and current != files:
        raise ValueError(_INVALID)
    return enabled


def prepare(qb, job, task) -> bool:
    """Return True only once the intended file is the sole enabled file."""
    if "_file" not in job:
        return True
    root, wanted = _target(job)
    key = _receipt(job, task)
    try:
        files, enabled = _files(qb, key, root)
        if not files:
            return False
        selected = {i for i, file in files.items() if file == wanted}
        if len(selected) != 1:
            raise ValueError(_INVALID)
        # Never transiently deselect everything. qB may apply changes asynchronously.
        if not selected <= enabled:
            enabled = _change(qb, key, root, files, selected, 1)
            if not selected <= enabled:
                return False
        if others := enabled - selected:
            enabled = _change(qb, key, root, files, others, 0)
        return enabled == selected
    except httpx.TransportError:
        # The write may have succeeded. The next attempt first rereads all priorities.
        return False
    except httpx.HTTPError:
        raise ValueError("下载器无法核实文件优先级") from None
