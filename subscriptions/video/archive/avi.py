"""Keep a partial AC-3 packet past the video end out of the playback file."""

import json
import subprocess
from decimal import Decimal, InvalidOperation

from .. import delivery, publication

_FILE = ("-v", "error", "-protocol_whitelist", "file")
_HEADER = (
    "stream=codec_name,codec_type,start_time,bit_rate,sample_rate,duration,"
    "time_base,nb_frames:stream_disposition=attached_pic"
)


def _probe(src, fmt, fields, *options):
    response = subprocess.run(
        [
            "ffprobe",
            *_FILE,
            "-f",
            fmt,
            *options,
            "-show_entries",
            fields,
            "-of",
            "json",
            src,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=120,
        check=True,
    )
    return json.loads(response.stdout)


def _boundary(streams):
    # Some CBR AVI headers count audio bytes in units of 1 / bytes-per-second.
    # At 48 kHz an AC-3 frame is exactly 1536 samples (32 ms).
    video, audio = streams
    if (
        video["codec_type"] != "video"
        or video.get("disposition", {}).get("attached_pic")
        or audio["codec_type"] != "audio"
        or audio["codec_name"] != "ac3"
        or audio["sample_rate"] != "48000"
        or any(Decimal(row["start_time"]) != 0 for row in streams)
    ):
        return None
    rate = int(audio["bit_rate"])
    if (
        not 32000 <= rate <= 640000
        or rate % 1000
        or audio["time_base"] != f"1/{rate // 8}"
    ):
        return None
    size = rate // 250
    count, tail = divmod(int(audio["nb_frames"]), size)
    duration = Decimal(video["duration"])
    frames = int(video["nb_frames"])
    if (
        not tail
        or frames < 1
        or not 2 < duration <= 24 * 3600
        or not (count - 1) * 32 < duration * 1000 <= count * 32
    ):
        return None
    return frames, count, size, tail


def _confirmed(src):
    try:
        boundary = _boundary(_probe(src, "avi", _HEADER)["streams"])
        if not boundary:
            return None
        frames, count, size, tail = boundary
        # Header counts alone are insufficient. Check actual demuxed timestamps
        # and packet sizes, including the last complete frame covering the video.
        packets = _probe(
            src,
            "avi",
            "packet=pts_time,size",
            "-select_streams",
            "a:0",
            "-read_intervals",
            f"{count * 32 // 1000 - 1}%+#256",
        )["packets"]
        if len(packets) >= 256:
            return None
        for i, expected in enumerate((tail, size, size, size)):
            packet = packets[-1 - i]
            if (
                int(packet["size"]) != expected
                or Decimal(packet["pts_time"]) * 1000 != (count - i) * 32
            ):
                return None
        return frames, count
    except (
        KeyError,
        IndexError,
        TypeError,
        ValueError,
        InvalidOperation,
        subprocess.CalledProcessError,
    ):
        # Unsupported format. Leave it to the regular release probe.
        return None


def playback(src):
    if src.suffix != ".avi":
        return src
    original = publication.regular(src)
    try:
        expected = _confirmed(src)
        publication.verify(src, original)
        if not expected:
            return src
        target = src.with_suffix(".mkv")
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-n",
                "-xerror",
                *_FILE,
                "-f",
                "avi",
                "-fflags",
                "+genpts",
                "-i",
                src,
                "-map",
                "0",
                "-frames:a",
                str(expected[1]),
                "-c",
                "copy",
                "-fflags",
                "+bitexact",
                target,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=240,
            check=True,
        )
        version = publication.regular(target)
        tracks = _probe(
            target, "matroska", "stream=codec_type,nb_read_packets", "-count_packets"
        )["streams"]
        publication.verify(src, original)
        publication.verify(target, version)
        if [(row["codec_type"], row["nb_read_packets"]) for row in tracks] != [
            ("video", str(expected[0])),
            ("audio", str(expected[1])),
        ]:
            raise delivery.UnusableRelease("封装后音视频包数量不符，保留原始文件")
        return target
    except (
        OSError,
        subprocess.SubprocessError,
        KeyError,
        TypeError,
        json.JSONDecodeError,
    ) as exc:
        raise delivery.RetryableError("暂时无法验证 AVI 尾包，保留原始文件") from exc
