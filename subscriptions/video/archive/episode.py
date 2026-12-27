"""Confirm DVD episodes with dated catalogue entries and on-screen titles."""

import errno
import os
import re
import shutil
import subprocess
from collections import defaultdict
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from time import monotonic
from unicodedata import normalize

from ...localization import converter
from .. import catalogue, delivery, dvd, matching

_OPENING_SECONDS = 300
_MAX_READS = 90
_ORDINAL = re.compile(r"第([0-9]{1,4}|[零一二三四五六七八九十百两兩]{1,6})[集话話]")
_BAD = "片头未能确认目标集，保留原始 DVD"


def _text(value):
    return "".join(
        c for c in converter.convert(normalize("NFKC", value)).casefold() if c.isalnum()
    )


def _references(names):
    result = {}
    for n, title in names.items():
        name = _text(title)
        if (
            len(name) < 3
            or len(name) > 80
            or name.isnumeric()
            or _ORDINAL.fullmatch(name)
        ):
            continue
        if name in result:
            result[name] = None
        else:
            result[name] = n
    return {k: v for k, v in result.items() if v}


def _read_card(text, refs):
    clean = _text(text)
    found = {n for title, n in refs.items() if title in clean}
    numbers = set()
    for marker in _ORDINAL.findall("".join(normalize("NFKC", text).split())):
        try:
            numbers.add(matching._number(marker))
        except ValueError:
            return None
    if len(found) != 1 or numbers and found != numbers:
        return None
    number = next(iter(found))
    if not numbers and not any(
        refs.get(_text(line)) == number for line in text.splitlines()
    ):
        # A phrase in ordinary dialogue is not a title card.
        return None
    return number, bool(numbers)


def _run(cmd, timeout):
    return subprocess.run(
        cmd,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
    ).stdout


def _ffmpeg(source):
    return [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-n",
        "-threads",
        "2",
        "-filter_threads",
        "1",
        "-protocol_whitelist",
        "file",
        "-f",
        "mpeg",
        # DVD PES packets may omit PTS between reference frames. Let the
        # demuxer fill only missing timestamps before stream-copying to MKV.
        "-fflags",
        "+genpts",
        "-i",
        source,
    ]


def _interval(region):
    # A brief card can appear several minutes after a cold open.
    return 0.5 if region else 2


def _frames(src, work, region):
    samples = int(_OPENING_SECONDS / _interval(region))
    rate = 1 / _interval(region)
    _run(
        [
            *_ffmpeg(src),
            "-map",
            "0:V:0",
            "-an",
            "-sn",
            "-vf",
            f"fps={rate},scale=864:480,format=gray" + region,
            "-frames:v",
            str(samples),
            "-compression_level",
            "1",
            "-threads",
            "1",
            work / "%03d.png",
        ],
        32,
    )
    # Plain title cards compress well. Check these before busy action scenes.
    return sorted(work.glob("*.png"), key=lambda p: (p.stat().st_size, p.name))[
        :_MAX_READS
    ]


def _identify(src, refs, work, deadline):
    # Restore approximately square glyphs on anamorphic credits, excluding
    # station logos. Fall back to the full frame for off-centre titles.
    seen = {}
    for region in (",crop=iw*0.62:ih*0.4,scale=iw:ih*1.5", ""):
        with TemporaryDirectory(dir=work) as images:
            # Read the centred card as one block, then use sparse text
            # recognition for off-centre credits and fragmented layouts.
            layout = "6" if region else "11"
            for image in _frames(src, Path(images), region):
                if monotonic() > deadline:
                    raise delivery.RetryableError("核对片头超时")
                raw = _run(
                    ["tesseract", image, "stdout", "-l", "chi_sim", "--psm", layout], 8
                )
                card = _read_card(raw.decode("utf-8", "replace"), refs)
                if not card:
                    continue
                n, explicit = card
                if seen.keys() - {n}:
                    return None
                # Dense samples and different crops of a single subtitle
                # must not count as independent confirmations of a title.
                at = (int(image.stem) - 0.5) * _interval(region)
                times = seen.setdefault(n, [])
                if explicit or any(abs(at - previous) >= 2 for previous in times):
                    return n
                times.append(at)
    return None


def _index(path, refs, work):
    chapters = dvd.chapters(path)
    if not 1 <= len(chapters) <= 24:
        raise delivery.UnusableRelease(_BAD)
    deadline = monotonic() + min(600, 60 * len(chapters) + 60)
    matches = defaultdict(list)
    for ch in chapters:
        if not 5 * 60 <= ch.duration <= 2 * 3600:
            continue
        with TemporaryDirectory(prefix=".check-", dir=work) as tmp:
            source = Path(tmp) / "opening.mpg"
            dvd.opening(path, ch, source)
            number = _identify(source, refs, tmp, deadline)
            if number is not None:
                matches[number].append(ch)
    # A repeated title can be a recap, special or alternative cut. Never
    # choose between ambiguous editions based on their order on the disc.
    return {n: found[0] for n, found in matches.items() if len(found) == 1}


def _remux(source, target):
    _run(
        [
            *_ffmpeg(source),
            "-map",
            "0:V:0",
            "-map",
            "0:a:0",
            "-map_metadata",
            "-1",
            "-c",
            "copy",
            "-fflags",
            "+bitexact",
            "-avoid_negative_ts",
            "make_zero",
            target,
        ],
        90,
    )


def _export(path, chapter, target, probe):
    with TemporaryDirectory(prefix=".copy-", dir=target.parent) as temp:
        source = Path(temp) / "chapter.mpg"
        dvd.extract(path, chapter, source)
        _remux(source, target)
        _, seconds = probe(target, require_audio=True, with_duration=True)
        if abs(seconds - chapter.duration) > 2:
            raise delivery.UnusableRelease("实测时长与节目章节不符")


def transient(error):
    if isinstance(
        error, (delivery.RetryableError, subprocess.TimeoutExpired, TimeoutError)
    ):
        return True
    return isinstance(error, OSError) and (
        (type(error) is OSError and error.errno is None)
        or error.errno
        in (errno.EAGAIN, errno.EBUSY, errno.EINTR, errno.EIO, errno.ESTALE)
    )


def _extra(path, chapter, target, probe):
    # Each attempt owns a new private directory. FFmpeg may leave a partial
    # file on timeout; never unlink a path shared with another episode.
    for _ in range(2):
        try:
            with ExitStack() as failed:
                folder = Path(mkdtemp(prefix=".part-", dir=target.parent))
                failed.callback(shutil.rmtree, folder, ignore_errors=True)
                part = folder / target.name
                _export(path, chapter, part, probe)
                failed.pop_all()  # The enclosing archive batch owns this output.
                return part
        except (KeyError, TypeError):
            # A malformed stream table cannot establish the required tracks.
            break
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            if not transient(exc):
                break
    return None


def prepare(path, show, number, work, probe, *, extra=()):
    if os.getenv("VIDEO_DVD_EPISODES") != "1" or show.kind != "series":
        raise ValueError("未启用 DVD 片头识别")
    try:
        refs = _references(catalogue.episode_names(show.ref, show.season))
    except (OSError, ValueError) as e:
        raise delivery.RetryableError("分集目录暂时不可用") from e
    if number not in refs.values():
        raise delivery.UnusableRelease("没有可靠的分集标题，保留原始 DVD")
    try:
        index = _index(path, refs, work)
        if number not in index:
            raise delivery.UnusableRelease(_BAD)
        main = work / (show.target(number) + ".mkv")
        _export(path, index[number], main, probe)
        files = {number: main}
        others = (index.keys() & set(extra)) - {number}
        for n in sorted(others):
            target = work / (show.target(n) + ".mkv")
            if part := _extra(path, index[n], target, probe):
                files[n] = part
        return files
    except (OSError, subprocess.TimeoutExpired) as e:
        raise delivery.RetryableError("片头检测或媒体工具暂时不可用") from e
    except (ValueError, subprocess.CalledProcessError) as e:
        if isinstance(e, (delivery.RetryableError, delivery.UnusableRelease)):
            raise
        raise delivery.UnusableRelease("DVD 结构、音轨或片头无法核验") from e
