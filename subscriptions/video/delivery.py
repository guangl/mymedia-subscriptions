"""Verify a release and complete interrupted video and caption deliveries."""

import errno
import json
import re
import subprocess
from functools import partial
from unicodedata import normalize

from .. import anime_library
from ..model import SUB, VIDEO
from . import av, library, matching, publication

_SAMPLE_TAG = re.compile(r"[ ._-]sample(?=$|-[a-z0-9]+$)", re.I)
_SAMPLE_CAPTION = re.compile(r"(?:^|[ ._-])sample(?:$|[ ._-])", re.I)
_AVERROR_INVALIDDATA = -int.from_bytes(b"INDA", "little")
_AMBIGUOUS_EXTRA = re.compile(
    r"^[\d ._-]+$|(?:^|[ ._-])(?:[ab]|\d{1,3}|cd|dvd|dis[ck]|part|pt|vol)(?:$|[ ._-])|"
    r"(?<![a-z0-9])(?:[a-z]{2,8}[ ._-]*\d{3,6}[ab]|[248]k|[0-9]{3,4}[pi]|[0-9]{3,4}x[0-9]{3,4}|"
    r"[uf]?hd|full[ ._-]?hd|hdr(?:10)?|sd|remux|blu[ ._-]?ray(?:rip)?|(?:bd|dvd|web)[ ._-]?(?:rip|dl)|"
    r"[hx][ ._-]?26[45]|hevc|avc|v(?:er(?:sion)?)?[ ._-]*\d+|"
    r"(?:part|pt|vol|dis[ck]|cd|dvd)[ ._-]*(?:[ivx]+|one|two|three))(?![a-z0-9])|"
    r"高清|画质|畫質|版本|分段|[上下前后後](?:部|篇|半)|第\s*[0-9一二三四五六七八九十]+\s*部",
    re.I,
)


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


def private_bundle(stage, code, videos, files):
    """Never select by size alone or discard a second plausible feature."""
    candidates = [p for p in videos if av.matches(p.stem, code)]
    if len(candidates) != 1 or not 2 <= len(videos) <= 5:
        raise ValueError("需人工确认多文件或空任务")
    main = candidates[0]
    extras = [p for p in videos if p != main]
    if (
        main.parent.parent != stage
        or main.suffix.lower() != ".mp4"
        or not av.matches(main.parent.name, code)
        or av.extract(main.stem) != code
    ):
        raise ValueError("需人工确认多文件或空任务")
    for extra in extras:
        clip = normalize("NFKC", extra.stem)
        if (
            main.parent != extra.parent
            or extra.suffix.lower() != ".mp4"
            or av.extract(clip) is not None
            or not av.matches(f"{code} {clip}", code)
            or _AMBIGUOUS_EXTRA.search(clip)
            or matching.HEIGHT.search(clip)
        ):
            raise ValueError("需人工确认多文件或空任务")
    captions = [
        p
        for p in files
        if p.suffix.lower() in SUB
        and (p.parent == main.parent or p.parent == main.parent / "Subs")
        and (p.stem == main.stem or p.stem.startswith(main.stem + "."))
        and av.matches(p.stem, code)
    ]
    return main, extras, captions


def inspect_media(source, probe, *, require_audio):
    original = publication.regular(source)
    try:
        result = probe(source, require_audio=require_audio)
    except subprocess.CalledProcessError as exc:
        # Only a clear demuxer rejection identifies a bad download. A killed
        # process or inaccessible mount says nothing about the release.
        publication.verify(source, original)
        try:
            code = json.loads(exc.output)["error"]["code"]
        except (ValueError, KeyError, TypeError):
            code = None
        if exc.returncode > 0 and code == _AVERROR_INVALIDDATA:
            if not require_audio:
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
    return publication.verify(source, original), result


def _inspect_bundle(main, extras, probe):
    original = publication.regular(main)
    clips = [(path, publication.regular(path)) for path in extras]
    # Keep the previous single-clip limits. Several bundled advertisements
    # have a separate aggregate budget and must identify themselves as such.
    multiple = len(clips) > 1
    if (
        original.st_size < 512 * 1024**2
        or sum(c.st_size for _, c in clips) * (100 if multiple else 1000)
        > original.st_size
    ):
        raise ValueError("需人工确认多文件或空任务")
    for path, clip in clips:
        if not 0 < clip.st_size <= (32 if multiple else 4) * 1024**2:
            raise ValueError("需人工确认多文件或空任务")
        if multiple and not re.search(
            r"直播|社[区區]|[广廣]告|入口|[导導]航|宣[传傳]|公告|地址|[网網]址|promo|trailer",
            re.sub(r"\s+", "", path.stem),
            re.I,
        ):
            raise ValueError("需人工确认多文件或空任务")
    detailed = partial(probe, with_duration=True)
    for path, _ in clips:
        _, (_, seconds) = inspect_media(path, detailed, require_audio=False)
        # A 90-second promo can include fractional trailing audio frames.
        if seconds <= 0 or (seconds >= 91 if multiple else seconds > 30):
            raise ValueError("需人工确认多文件或空任务")
    _, (height, duration) = inspect_media(main, detailed, require_audio=True)
    if duration < 40 * 60:
        raise ValueError("需人工确认多文件或空任务")
    for path, clip in clips:
        publication.verify(path, clip)
    return publication.verify(main, original), height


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
    _, old_height = inspect_media(dest, probe, require_audio=False)
    if height < old_height:
        raise ValueError("保留已有文件，版本或质量冲突")
    return publication.Revision(dest, prior, dest.with_name("." + job["tag"] + ".bak"))


def publish(show, job, previous, src, files, dest, probe, directory, *, extras=()):
    n = job["n"]
    anime = show.kind == "anime"
    # Recheck the actual file even after a restart, without a live catalogue call.
    if show.kind == "movie" and "_movieLabel" in job:
        ref, year, label = job["_movieLabel"]
        if (ref, year) == (show.ref, show.year):
            show._english = label
    if not anime and matching.match(show, src.stem) != n:
        raise ValueError("视频文件与订阅不匹配，请人工确认")
    try:
        if extras:
            original, height = _inspect_bundle(src, extras, probe)
        else:
            original, height = inspect_media(src, probe, require_audio=not anime)
        if anime and show.automatic and height < 1080:
            raise ValueError("实测视频分辨率不足，已阻止入库")
        current = (
            anime_library.inventory(dest.parent, show)
            if anime
            else library.inventory(show)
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
            if (
                anime
                and anime_library.inventory(dest.parent, show).get(n, []) != current
            ):
                raise ValueError("交付期间同集文件发生变化")
            for commit in commits[:-1]:
                commit()
            return commits[-1](), revision.backup if revision else None
    except FileExistsError:
        raise ValueError("保留已有文件，交付目标冲突") from None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR):
            raise ValueError("拒绝异常交付路径") from None
        raise RetryableError("媒体暂时无法读写") from None
