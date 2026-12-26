"""Optional peer discovery for public movies and episodes, only at submission."""

import os
import re
from urllib.parse import urlencode

_MAGNET = re.compile(r"magnet:\?xt=urn:btih:[a-f0-9]{40}")
_TRACKER = re.compile(
    r"(udp|https)://((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})"
    r"(?::([1-9][0-9]{0,4}))?/announce",
    re.ASCII | re.IGNORECASE,
)
_ERROR = "请检查 VIDEO_PUBLIC_TRACKERS，仅支持公开 UDP 或 HTTPS announce 地址"


def submission_url(job):
    link = job["url"]
    if job.get("kind") not in ("movie", "series"):
        return link
    config = os.getenv("VIDEO_PUBLIC_TRACKERS", "").strip()
    if not config:
        return link
    # Never use URLs from the index. Only the operator's public announce
    # endpoints may accompany a bare hash. Keep the stored job unchanged.
    if len(config) > 2048 or not _MAGNET.fullmatch(link):
        raise ValueError(_ERROR)
    trackers = list(dict.fromkeys(config.split()))
    if len(trackers) > 8:
        raise ValueError(_ERROR)
    for tracker in trackers:
        m = _TRACKER.fullmatch(tracker)
        if (
            not m
            or len(m[2]) > 253
            or m[2].lower().endswith((".local", ".localhost", ".internal"))
            or (m[1].lower() == "udp" and not m[3])
            or int(m[3] or 443) > 65535
        ):
            raise ValueError(_ERROR)
    return link + "&" + urlencode({"tr": trackers}, doseq=True)
