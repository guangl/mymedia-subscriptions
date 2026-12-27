"""Verify a release and complete interrupted video and caption deliveries."""

import errno
import json
import re
import subprocess

from ..model import SUB, VIDEO, inventory
from . import library, matching, publication

_SAMPLE_TAG = re.compile(r"[ ._-]sample(?=$|-[a-z0-9]+$)", re.I)
_SAMPLE_CAPTION = re.compile(r"(?:^|[ ._-])sample(?:$|[ ._-])", re.I)
_AVERROR_INVALIDDATA = -int.from_bytes(b"INDA", "little")


class RetryableError(ValueError):
    """The original payload can be retried after a temporary local failure."""


class UnusableRelease(ValueError):
    """The matching release is unplayable. Another source may be usable."""


def _paired_sample(main, preview):
    # VODO pairs Title.Xvid-VODO.avi with Sample/Title.Xvid.Sample-VODO.avi.
    if (
        preview.parent.parent != main.parent
        or preview.parent.name.casefold() != "sample"
        or preview.suffix.lower() != main.suffix.lower()
    ):
        return False
    stem, tags = _SAMPLE_TAG.subn("", preview.stem)
    if tags != 1 or stem.casefold() != main.stem.casefold():
        return False
    # The verified releases use 2.7–3.7% of the main file. Also cap large encodes.
    size = preview.stat().st_size
    return 0 < size <= 64 * 1024**2 and size * 20 <= main.stat().st_size


def release_files(stage, files):
    """Keep the original single-video and identity checks on the remaining files."""
    videos, samples, captions = [], [], []
    for path in files:
        suffix = path.suffix.lower()
        if suffix not in VIDEO and suffix not in SUB:
            continue
        in_sample = any(
            part.casefold() == "sample" for part in path.parent.relative_to(stage).parts
        )
        if suffix in VIDEO:
            (samples if in_sample else videos).append(path)
        elif not in_sample:
            captions.append(path)
    if samples and (
        len(samples) != 1
        or len(videos) != 1
        or not _paired_sample(videos[0], samples[0])
    ):
        raise ValueError("需人工确认多文件或空任务")
    if len(videos) != 1:
        return videos
    stem = videos[0].stem.casefold()
    return videos + [
        p
        for p in captions
        if not _SAMPLE_CAPTION.search(p.stem.casefold().removeprefix(stem))
    ]


def _inspect(source, probe, *, anime):
    original = publication.regular(source)
    try:
        height = probe(source, require_audio=not anime)
    except subprocess.CalledProcessError as exc:
        # Only a clear demuxer rejection identifies a bad download. A killed
        # process or inaccessible mount says nothing about the release.
        publication.verify(source, original)
        try:
            code = json.loads(exc.output)["error"]["code"]
        except (ValueError, KeyError, TypeError):
            code = None
        if exc.returncode > 0 and code == _AVERROR_INVALIDDATA:
            if anime:
                raise ValueError("视频检测失败") from None
            raise UnusableRelease("视频检测失败") from None
        raise RetryableError("视频检测暂时失败") from None
    except UnusableRelease:
        publication.verify(source, original)
        raise
    except (
        OSError,
        subprocess.TimeoutExpired,
        json.JSONDecodeError,
        KeyError,
        TypeError,
    ):
        raise RetryableError("视频检测暂时失败") from None
    return publication.verify(source, original), height


def _captions(show, src, files, dest):
    folder = dest.parent if show.kind == "av" else dest.parent / "Subs"
    targets = {}
    for sub in files:
        if sub.suffix.lower() not in SUB:
            continue
        tail = sub.name.removeprefix(src.stem)
        target = folder / (dest.stem + (tail if tail.startswith(".") else "." + tail))
        if target in targets:
            raise ValueError("字幕冲突")
        targets[target] = sub
    if targets:
        if folder.resolve() != folder:
            raise ValueError("拒绝字幕目录链接")
        folder.mkdir(exist_ok=True)
    return targets


def _revision(show, job, previous, current, dest, height, probe):
    if not current:
        return None
    anime = show.kind == "anime"
    if current != [dest] or (anime and job["n"] in show.locked):
        raise ValueError("保留已有文件，版本或质量冲突")
    if not anime or not previous:
        return None  # Only exact recovery is permitted, never a replacement.
    if not show.upgrade or previous["score"] >= job["score"]:
        raise ValueError("保留已有文件，版本或质量冲突")
    prior = publication.regular(dest)
    if previous.get("identity") != [
        prior.st_ino,
        prior.st_size,
        prior.st_mtime_ns,
    ] or previous.get("path", str(dest)) != str(dest):
        raise ValueError("保留已有文件，版本或质量冲突")
    _, old_height = _inspect(dest, probe, anime=True)
    if height < old_height:
        raise ValueError("保留已有文件，版本或质量冲突")
    return publication.Revision(dest, prior, dest.with_name("." + job["tag"] + ".bak"))


def publish(show, job, previous, src, files, dest, probe, directory):
    n = job["n"]
    anime = show.kind == "anime"
    if not anime and matching.match(show, src.stem) != n:
        raise ValueError("视频文件与订阅不匹配，请人工确认")
    try:
        original, height = _inspect(src, probe, anime=anime)
        if anime and show.automatic and height < 1080:
            raise ValueError("实测视频分辨率不足，已阻止入库")
        current = (
            inventory(dest.parent, show.season) if anime else library.inventory(show)
        ).get(n, [])
        revision = _revision(show, job, previous, current, dest, height, probe)
        if directory(show) != dest.parent:
            raise ValueError("交付期间目录发生变化")
        dest.parent.mkdir(parents=True, exist_ok=True)
        captions = _captions(show, src, files, dest)
        # Preflight every target before exposing anything. The library
        # watcher should see all captions when the main video arrives.
        targets = [
            (sub, publication.regular(sub), target) for target, sub in captions.items()
        ]
        targets.append((src, original, dest))
        with publication.staged(targets, revision) as commits:
            if directory(show) != dest.parent:
                raise ValueError("交付期间目录发生变化")
            for commit in commits[:-1]:
                commit()
            return commits[-1](), revision.backup if revision else None
    except FileExistsError:
        raise ValueError("保留已有文件，交付目标冲突") from None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR):
            raise ValueError("拒绝异常交付路径") from None
        raise RetryableError("媒体暂时无法读写") from None
