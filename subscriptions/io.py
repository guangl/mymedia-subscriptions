import ipaddress
import json
import math
import os
import re
import shutil
import socket
import subprocess
import unicodedata
from pathlib import Path
from stat import S_ISDIR
from urllib.parse import urlsplit

import httpx

from . import torrent_identity, torrents
from .model import VIDEO
from .video import archive, delivery, library, trackers
from .video.archive import intake, transport
from .video.model import Video

# Preserve the configured path so guard() can detect links even at startup.
ROOT = Path(os.getenv("LIBRARY", "library")).absolute()
STAGE = Path(os.getenv("STAGE", "downloads")).absolute()
REMOTE = os.getenv("QB_STAGE", "/downloads/media-subscriptions").rstrip("/")
MARKER = ".media-subscriptions-root"
UA = {"User-Agent": "MediaSubscriptions/0.1 (personal anime calendar)"}


def fetch(url, *, timeout=12, **kw):
    u = urlsplit(url)
    if u.scheme != "https" or not u.hostname or u.username or u.port not in (None, 443):
        raise ValueError("仅支持公网 HTTPS")
    if any(
        not ipaddress.ip_address(a[4][0]).is_global
        for a in socket.getaddrinfo(u.hostname, 443)
    ):
        raise ValueError("拒绝非公网来源")
    data = bytearray()
    with httpx.stream("GET", url, headers=UA, timeout=timeout, **kw) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes(65536):
            data.extend(chunk)
            if len(data) > 8388608:
                raise ValueError("响应超限")
    return bytes(data)


def _mounted(path):
    try:
        return (
            S_ISDIR(path.lstat().st_mode)
            and path.resolve(strict=True) == path
            and library.marked_root(path)
        )
    except (OSError, RuntimeError):
        return False


def guard(show=None):
    if isinstance(show, Video):
        library.guard(show, ROOT, STAGE)
    if ROOT in STAGE.parents or STAGE in ROOT.parents or STAGE == ROOT:
        raise ValueError("下载目录和媒体库必须相互独立")
    for name, path in (("LIBRARY", ROOT), ("STAGE", STAGE)):
        if not _mounted(path):
            raise ValueError(f"{name} 挂载标记缺失或目录无效")
        if shutil.disk_usage(path).free < int(os.getenv("MIN_GIB", "5")) * 2**30:
            raise ValueError("磁盘空间不足")


def disc_issue(show, release):
    """Check the original ISO, extracted stream and remux before starting qB."""
    if not release.get("_disc"):
        return ""
    entry = release.get("_file")
    size = entry.get("size") if isinstance(entry, dict) else None
    if (
        show.kind != "series"
        or type(size) is not int
        or not 0 < size <= archive.MAX_DVD_BYTES
        or release.get("size", size) != size
    ):
        return "DVD 大小无效或超过 9 GiB"
    try:
        guard(show)
        reserve = max(0, int(os.getenv("MIN_GIB", "5"))) * 1024**3
        for label, folder, needed in (
            ("暂存目录", STAGE, reserve + 3 * size),
            ("剧集库", library.root("series"), reserve + size),
        ):
            if shutil.disk_usage(folder).free < needed:
                return f"DVD {label}空间不足，至少需要 {math.ceil(needed / 1024**2)} MiB 可用空间"
    except (OSError, ValueError):
        return "无法核实 DVD 挂载或可用空间"
    return ""


def directory(show):
    if isinstance(show, Video):
        return library.directory(show)
    title = re.sub(
        r"(?<=\S)(?:\s*[（(]\d{4}[）)]|\s*[［\[]tmdbid[=＝]\d+[］\]])+$",
        "",
        show.title,
        flags=re.I,
    )
    folder = ROOT / title / f"Season {show.season}"
    if show.automatic:
        name = unicodedata.normalize("NFKC", title)
        if not name.startswith(".") and not any(c in name for c in "/\\"):
            canonical = ROOT / name / f"Season {show.season:02}"
            if canonical.exists() or not folder.exists():
                folder = canonical
    if folder.resolve() != folder:
        raise ValueError("拒绝符号链接")
    return folder


def probe(path, *, require_audio=False, with_duration=False):
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-show_entries",
            "stream=codec_type,codec_name,width,height:stream_disposition=attached_pic:format=duration:error=code",
            "-of",
            "json",
            path,
        ],
        capture_output=True,
        timeout=40,
        check=True,
    )
    info = json.loads(out.stdout)
    streams = info["streams"]
    videos = [
        x
        for x in streams
        if x["codec_type"] == "video"
        and not x.get("disposition", {}).get("attached_pic")
    ]
    duration = float(info["format"].get("duration", 0))
    if not videos or not math.isfinite(duration) or duration <= 0:
        if require_audio:
            raise delivery.UnusableRelease("视频检测失败")
        raise ValueError("视频检测失败")
    # MyMedia rejects ordinary video containers without an audio track. Do not
    # record a successful receipt for a file its scanner cannot play.
    if require_audio and not any(
        stream["codec_type"] == "audio" and stream.get("codec_name")
        for stream in streams
    ):
        raise delivery.UnusableRelease("缺少音频轨，已阻止入库")
    height = videos[0]["height"]
    return (height, duration) if with_duration else height


class PendingStage(ValueError):
    """The downloader may be done before the local mirror publishes its folder."""


def stage_directory(tag):
    stage = STAGE / tag
    if stage.name != tag or stage.parent != STAGE:
        raise ValueError("下载目录映射错误")
    try:
        info = stage.lstat()
    except FileNotFoundError:
        # Only a missing final component can mean an atomic handoff is pending.
        # Recheck the mounts in case one disappeared after guard().
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", tag) or not all(
            _mounted(root) for root in (ROOT, STAGE)
        ):
            raise ValueError("下载目录映射错误") from None
        raise PendingStage("下载目录尚未同步") from None
    if not S_ISDIR(info.st_mode) or stage.resolve(strict=True) != stage:
        raise ValueError("下载目录映射错误")
    return stage


def install(s, j, previous):
    guard(s)
    stage = stage_directory(j["tag"])
    files = [p for p in stage.rglob("*") if p.is_file() and p.resolve() == p]
    if isinstance(s, Video) and s.kind in ("movie", "series"):
        if "_file" in j:
            with intake.selected(stage, files, j, s, probe) as path:
                return publish_selected(s, j, previous, stage, [path])
        files = delivery.release_files(stage, files)
    return publish_selected(s, j, previous, stage, files)


def publish_selected(s, j, previous, stage, files, *, measured=None):
    folder = directory(s)
    n = j["n"]
    videos = [p for p in files if p.suffix.lower() in VIDEO]
    extras = []
    if s.kind == "av" and len(videos) > 1:
        src, extras, files = delivery.private_bundle(stage, s.title, videos, files)
    elif len(videos) == 1:
        src = videos[0]
    else:
        raise ValueError("需人工确认多文件或空任务")
    video = isinstance(s, Video)
    dest = folder / (s.target(n) + src.suffix.lower())
    delivered, backup = delivery.publish(
        s, j, previous, src, files, dest, measured or probe, directory, extras=extras
    )
    return dict(
        score=j["score"],
        url=j["url"],
        path=str(dest),
        identity=[delivered.st_ino, delivered.st_size, delivered.st_mtime_ns],
        **({"device": delivered.st_dev} if video else {}),
        backup=str(backup) if backup else "",
        previous={
            k: v for k, v in (previous or {}).items() if k not in ("backup", "previous")
        },
    )


def identity(path):
    stat = path.stat()
    return [stat.st_ino, stat.st_size, stat.st_mtime_ns]


class QB:
    def __init__(self, timeout=15):
        self.url = os.environ["QB_URL"].rstrip("/") + "/api/v2/"
        self.client = httpx.Client(timeout=timeout, trust_env=False)
        if os.getenv("QB_USER"):
            try:
                response = self.client.post(
                    self.url + "auth/login",
                    data={
                        "username": os.environ["QB_USER"],
                        "password": os.environ["QB_PASSWORD"],
                    },
                ).raise_for_status()
                # WebUI 5.3 can return an empty 204 with a session cookie.
                # Do not treat arbitrary empty proxy responses as a login.
                if response.status_code == 204:
                    authenticated = any(
                        cookie.value
                        and (
                            cookie.name in ("SID", "QBT_SID")
                            or cookie.name.startswith("QBT_SID_")
                        )
                        for cookie in self.client.cookies.jar
                    )
                else:
                    authenticated = (
                        response.status_code == 200 and response.text.strip() == "Ok."
                    )
                if not authenticated:
                    raise ValueError("下载器登录失败")
            except Exception:
                self.client.close()
                raise

    def tasks(self):
        rows = self.client.get(self.url + "torrents/info").raise_for_status().json()
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("无法读取下载任务")
        return rows

    def connected(self):
        result = self.client.get(self.url + "transfer/info").raise_for_status().json()
        return isinstance(result, dict) and result.get("connection_status") in (
            "connected",
            "firewalled",
        )

    @staticmethod
    def source(url):
        if transport.identifier(url):
            return transport.source(url)
        rid = torrents.release_id(url)
        try:
            data = fetch(torrents.torrent_url(rid) if rid else url)
        except (OSError, ValueError, httpx.HTTPError) as exc:
            raise torrent_identity.Rejected("无法取得种子文件") from exc
        return data, torrent_identity.torrent(data)

    def status(self):
        version = (
            self.client.get(self.url + "app/version").raise_for_status().text.strip()
        )
        if not version.removeprefix("v").replace(".", "").isdigit():
            raise ValueError("无法识别 qBittorrent 版本")
        tasks = self.tasks()
        if not isinstance(tasks, list):
            raise ValueError("无法读取下载任务")
        return dict(
            connected=True,
            version=version,
            total=len(tasks),
            downloading=sum(
                item["state"] in ("downloading", "forcedDL") for item in tasks
            ),
        )

    def add(self, j, *, stopped=False, payload=None):
        data = {
            "savepath": REMOTE + "/" + j["tag"],
            "tags": j["tag"],
            "autoTMM": "false",
            # Keep even partial files under this tag, away from qB's shared
            # incomplete folder and a previous release with the same name.
            "useDownloadPath": "false",
            "stopped": str(stopped).lower(),
            "paused": str(stopped).lower(),
        }
        files = None
        torrent = None
        if j["url"].startswith("magnet:"):
            if j.get("aniBT"):
                try:
                    converted = torrents.convert(j["url"])
                    if torrent_identity.torrent(converted) == torrent_identity.magnet(
                        j["url"]
                    ):
                        torrent = converted
                except (httpx.HTTPError, ValueError, OSError):
                    pass
            if torrent is None:
                data["urls"] = trackers.submission_url(j)
        else:
            if payload is None:
                torrent, _ = self.source(j["url"])
            else:
                torrent = payload
        if torrent is not None:
            if not torrent.startswith(b"d"):
                raise ValueError("无效种子")
            files = {
                "torrents": ("episode.torrent", torrent, "application/x-bittorrent")
            }
        response = self.client.post(self.url + "torrents/add", data=data, files=files)
        # qB 5.3 returns a plain 409 Conflict only when no add succeeded or
        # remains pending. A proxy error must not authorize another download.
        media_type = response.headers.get("content-type", "").partition(";")[0]
        if (
            response.status_code == 409
            and media_type.strip().lower() == "text/plain"
            and response.content.strip() == b"Conflict"
        ) or (response.status_code == 200 and response.text.strip() == "Fails."):
            raise torrent_identity.Rejected("下载器拒绝任务")
        response.raise_for_status()

    def ensure_tracker(self, hash_id):
        current = (
            self.client.get(self.url + "torrents/trackers", params={"hash": hash_id})
            .raise_for_status()
            .json()
        )
        if not any(t.get("url") == torrents.TRACKER for t in current):
            self.client.post(
                self.url + "torrents/addTrackers",
                data={"hash": hash_id, "urls": torrents.TRACKER},
            ).raise_for_status()

    def action(self, action, hash_id):
        self.client.post(
            self.url + "torrents/" + action,
            data={"hashes": hash_id, "deleteFiles": "false"},
        ).raise_for_status()
