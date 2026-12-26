"""Narrow exception for a single, explicitly marked preview beside a release."""

import re

from ..model import SUB, VIDEO

_SAMPLE_TAG = re.compile(r"[ ._-]sample(?=$|-[a-z0-9]+$)", re.I)
_SAMPLE_CAPTION = re.compile(r"(?:^|[ ._-])sample(?:$|[ ._-])", re.I)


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
