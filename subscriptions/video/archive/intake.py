"""Authenticate a selected Archive payload before giving it a library name."""

import hashlib
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from os import stat_result
from pathlib import Path

from ... import torrent_identity
from ...model import VIDEO
from .. import delivery, matching, publication
from . import avi, episode, transport


def _source(stage, files, job, show):
    entry = job["_file"]
    root = transport.identifier(job.get("url"))
    if (
        not root
        or not isinstance(entry, dict)
        or not isinstance(entry.get("path"), str)
    ):
        raise ValueError("缺少公开档案文件信息")
    parts = entry["path"].split("/")
    if (
        len(parts) != 2
        or parts[0] != root
        or not parts[1].isprintable()
        or parts[1].startswith(".")
        or not parts[1].strip()
        or "\\" in parts[1]
        or type(entry.get("size")) is not int
        or entry["size"] <= 0
        or not torrent_identity.digest(entry.get("sha1"))
    ):
        raise ValueError("无效档案文件信息")
    path = stage.joinpath(*parts)
    disc = bool(job.get("_disc"))
    if (
        show.kind not in ("series", "movie")
        or job["kind"] != show.kind
        or matching.match(show, job["title"]) != job["n"]
        or not torrent_identity.digest(job.get("_expected"))
        or job["hash"] != job["_expected"]
        or path not in files
        or (disc and (show.kind != "series" or path.suffix.lower() != ".iso"))
        or (not disc and path.suffix.lower() not in VIDEO)
    ):
        raise ValueError("下载内容和订阅不符")
    original = publication.regular(path)
    if original.st_size != entry["size"]:
        raise delivery.UnusableRelease("下载文件大小与档案目录不符")
    with publication.open_source(path, original) as f:
        digest = hashlib.file_digest(
            f, lambda: hashlib.sha1(usedforsecurity=False)
        ).hexdigest()
    publication.verify(path, original)
    if digest != entry["sha1"]:
        raise delivery.UnusableRelease("下载文件摘要与档案目录不符")
    return path, original


@dataclass
class Batch:
    source: Path
    original: stat_result
    parts: dict[int, tuple[Path, stat_result]]
    heights: dict[Path, tuple[stat_result, int]]

    def measured(self, path, *, require_audio):
        if not require_audio or path not in self.heights:
            raise ValueError("缺少已核验的音视频信息")
        version, height = self.heights[path]
        publication.verify(self.source, self.original)
        publication.verify(path, version)
        return height

    def checked(self, number):
        publication.verify(self.source, self.original)
        path, version = self.parts[number]
        publication.verify(path, version)
        return path


@contextmanager
def verified(stage, files, job, show, probe, extra=()):
    src, original = _source(stage, files, job, show)
    heights = {}

    def detailed(path, *, require_audio, with_duration):
        version = publication.regular(path)
        height, seconds = probe(
            path, require_audio=require_audio, with_duration=with_duration
        )
        if require_audio:
            heights[path] = publication.verify(path, version), height
        return height, seconds

    with tempfile.TemporaryDirectory(prefix=".archive-", dir=stage.parent) as temp:
        work = Path(temp)
        if job.get("_disc"):
            media = episode.prepare(src, show, job["n"], work, detailed, extra=extra)
        else:
            # Alias the authenticated file without modifying the download.
            target = work / (show.target(job["n"]) + src.suffix.lower())
            with publication.staged([(src, original, target)]) as (commit,):
                commit()
            media = {job["n"]: avi.playback(target)}
        # Cache only for the lifetime of this batch. Playback probes and
        # waiting for FFmpeg must not block unrelated qB controls.
        if probe is not None:
            for path in media.values():
                if path not in heights:
                    heights[path] = delivery.inspect_media(
                        path, probe, require_audio=True
                    )
        publication.verify(src, original)
        yield Batch(
            src,
            original,
            {n: (p, publication.regular(p)) for n, p in media.items()},
            heights,
        )


@contextmanager
def selected(stage, files, job, show, probe):
    with verified(stage, files, job, show, probe) as batch:
        yield batch.checked(job["n"])
