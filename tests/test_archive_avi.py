"""Tail repair requires independent agreement between the header and packets."""

import subprocess
from decimal import Decimal

import pytest

from subscriptions.video import delivery
from subscriptions.video.archive import avi


@pytest.fixture
def evidence(monkeypatch):
    video = {
        "codec_type": "video",
        "nb_frames": "239",
        "start_time": "0",
        "duration": "7.991",
    }
    audio = {
        "codec_type": "audio",
        "codec_name": "ac3",
        "start_time": "0",
        "sample_rate": "48000",
        "bit_rate": "192000",
        "time_base": "1/24000",
        "nb_frames": str(250 * 768 + 63),
    }
    packets = [
        {"pts_time": str(Decimal(i * 32) / 1000), "size": "768" if i < 250 else "63"}
        for i in range(219, 251)
    ]
    expected = [
        {"codec_type": "video", "nb_read_packets": "239"},
        {"codec_type": "audio", "nb_read_packets": "250"},
    ]

    def probe(src, fmt, fields, *options):
        if fmt == "matroska":
            assert "-count_packets" in options
            return {"streams": expected}
        if fields.startswith("packet="):
            assert options[-1] == "7%+#256"
            return {"packets": packets}
        return {"streams": [video, audio]}

    monkeypatch.setattr(avi, "_probe", probe)
    return video, audio, packets, expected


@pytest.fixture
def source(tmp_path):
    path = tmp_path.resolve() / "film.avi"
    path.write_bytes(b"immutable")
    return path


@pytest.mark.parametrize(
    ("stream", "field", "value"),
    [
        (0, "start_time", "1"),
        (0, "duration", "8.001"),
        (0, "duration", "7.967"),
        (0, "duration", "N/A"),
        (0, "duration", "NaN"),
        (0, "nb_frames", "0"),
        (0, "disposition", {"attached_pic": 1}),
        (1, "start_time", "-1"),
        (1, "codec_name", "aac"),
        (1, "sample_rate", "44100"),
        (1, "time_base", "1/48000"),
        (1, "bit_rate", "192001"),
        (1, "nb_frames", str(250 * 768)),
    ],
)
def test_unrelated_or_unproven_input_is_unchanged(
    evidence, source, stream, field, value
):
    evidence[stream][field] = value
    assert avi.playback(source) == source


@pytest.mark.parametrize(
    "fault",
    ["none", "at-limit", "full-size", "missing", "different", "offset", "bad-earlier"],
)
def test_header_alone_never_justifies_trim(evidence, source, fault):
    packets = evidence[2]
    if fault == "none":
        packets.clear()
    elif fault == "at-limit":
        packets[:0] = [{}] * (256 - len(packets))
    elif fault == "full-size":
        packets[-1]["size"] = "768"
    elif fault == "missing":
        del packets[-2]
    elif fault == "different":
        packets[-1]["size"] = "64"
    elif fault == "offset":
        packets[-1]["pts_time"] = "7.999"
    else:
        packets[-3]["size"] = "767"
    assert avi.playback(source) == source


@pytest.mark.parametrize(
    "defect", [None, "missing-video", "missing-audio", "timeout", "changed"]
)
def test_stream_copy_confirms_output_counts_and_preserves_source(
    monkeypatch, source, evidence, defect
):
    target = source.with_suffix(".mkv")

    def run(args, **opts):
        assert args[0] == "ffmpeg" and args[-1] == target
        assert args[args.index("-i") + 1] == source
        assert args[args.index("-frames:a") + 1] == "250"
        assert args[args.index("-c") + 1] == "copy"
        assert args[args.index("-protocol_whitelist") + 1] == "file"
        assert "-n" in args and "-xerror" in args and opts["check"]
        if defect == "timeout":
            raise subprocess.TimeoutExpired(args, opts["timeout"])
        if defect == "changed":
            other = source.with_suffix(".other")
            other.write_bytes(source.read_bytes())
            other.replace(source)
        target.write_bytes(b"remux")

    monkeypatch.setattr(avi.subprocess, "run", run)
    if defect in ("missing-video", "missing-audio"):
        evidence[3][int(defect == "missing-audio")]["nb_read_packets"] = "222"
        with pytest.raises(delivery.UnusableRelease):
            avi.playback(source)
    elif defect == "timeout":
        with pytest.raises(delivery.RetryableError):
            avi.playback(source)
    elif defect == "changed":
        with pytest.raises(ValueError, match="文件发生变化"):
            avi.playback(source)
    else:
        assert avi.playback(source) == target
    assert source.read_bytes() == b"immutable"
