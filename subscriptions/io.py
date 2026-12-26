import ipaddress
import json
import math
import os
import shutil
import socket
import subprocess
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import torrents
from .model import SUB, VIDEO, inventory
from .video import delivery, library, matching, trackers
from .video.model import Video

ROOT = Path(os.getenv("LIBRARY", "library")).resolve()
STAGE = Path(os.getenv("STAGE", "downloads")).resolve()
REMOTE = os.getenv("QB_STAGE", "/downloads/media-subscriptions").rstrip("/")
MARKER = ".media-subscriptions-root"
UA = {"User-Agent": "MediaSubscriptions/0.1 (personal anime calendar)"}


def fetch(url, **kw):
    u = urlsplit(url)
    if u.scheme != "https" or not u.hostname or u.username or u.port not in (None, 443):
        raise ValueError("仅支持公网 HTTPS")
    if any(
        not ipaddress.ip_address(a[4][0]).is_global
        for a in socket.getaddrinfo(u.hostname, 443)
    ):
        raise ValueError("拒绝非公网来源")
    data = bytearray()
    with httpx.stream("GET", url, headers=UA, timeout=12, **kw) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes(65536):
            data.extend(chunk)
            if len(data) > 8388608:
                raise ValueError("响应超限")
    return bytes(data)


def guard(show=None):
    if isinstance(show, Video):
        library.guard(show, ROOT, STAGE)
    if ROOT in STAGE.parents or STAGE in ROOT.parents or STAGE == ROOT:
        raise ValueError("下载目录和媒体库必须相互独立")
    for path in [ROOT, STAGE]:
        if not (path / MARKER).is_file():
            raise ValueError(f"{path} 挂载标记缺失")
        if shutil.disk_usage(path).free < int(os.getenv("MIN_GIB", "5")) * 2**30:
            raise ValueError("磁盘空间不足")


def directory(show):
    if isinstance(show, Video):
        return library.directory(show)
    folder = ROOT / show.title / f"Season {show.season}"
    if show.automatic:
        name = unicodedata.normalize("NFKC", show.title)
        if not name.startswith(".") and not any(c in name for c in "/\\"):
            canonical = ROOT / name / f"Season {show.season:02}"
            if canonical.exists() or not folder.exists():
                folder = canonical
    if folder.resolve() != folder:
        raise ValueError("拒绝符号链接")
    return folder


def probe(path, *, require_audio=False):
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-show_entries",
            "stream=codec_type,codec_name,width,height:stream_disposition=attached_pic:format=duration",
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
        raise ValueError("视频检测失败")
    # MyMedia rejects ordinary video containers without an audio track. Do not
    # record a successful receipt for a file its scanner cannot play.
    if require_audio and not any(
        stream["codec_type"] == "audio" and stream.get("codec_name")
        for stream in streams
    ):
        raise ValueError("缺少音频轨，已阻止入库")
    return videos[0]["height"]


def link(source, target):
    try:
        os.link(source, target)
    except OSError as exc:
        if exc.errno != 18:
            raise
        with target.open("xb") as f, source.open("rb") as src:
            shutil.copyfileobj(src, f)


def install(s, j, previous):
    guard(s)
    folder = directory(s)
    n = j["n"]
    stage = STAGE / j["tag"]
    if stage.resolve() != stage or not stage.is_dir():
        raise ValueError("下载目录映射错误")
    files = [p for p in stage.rglob("*") if p.is_file() and p.resolve() == p]
    if isinstance(s, Video) and s.kind in ("movie", "series"):
        files = delivery.release_files(stage, files)
    videos = [p for p in files if p.suffix.lower() in VIDEO]
    if len(videos) != 1:
        raise ValueError("需人工确认多文件或空任务")
    src = videos[0]
    video = isinstance(s, Video)
    if video and matching.match(s, src.stem) != n:
        raise ValueError("视频文件与订阅不匹配，请人工确认")
    height = probe(src, require_audio=video)
    if not video and s.automatic and height < 1080:
        raise ValueError("实测视频分辨率不足，已阻止入库")
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / (s.target(n) + src.suffix.lower())
    current = (library.inventory(s) if video else inventory(folder, s.season)).get(
        n, []
    )
    backup = None
    if current:
        if (
            video
            or current != [dest]
            or not s.upgrade
            or n in s.locked
            or not previous
            or previous["score"] >= j["score"]
            or previous.get("identity") != identity(dest)
            or height < probe(dest)
        ):
            raise ValueError("保留已有文件，版本或质量冲突")
        backup = folder / ("." + j["tag"] + ".bak")
        os.link(dest, backup)
    temp = folder / ("." + j["tag"] + ".part")
    try:
        link(src, temp)
        for sub in files:
            if sub.suffix.lower() not in SUB:
                continue
            subs = folder if s.kind == "av" else folder / "Subs"
            if subs.is_symlink():
                raise ValueError("拒绝字幕目录链接")
            subs.mkdir(exist_ok=True)
            tail = sub.name.removeprefix(src.stem)
            target = subs / (dest.stem + (tail if tail.startswith(".") else "." + tail))
            if target.exists():
                if not target.samefile(sub):
                    raise ValueError("字幕冲突")
            else:
                link(sub, target)
        if backup:
            os.replace(temp, dest)
        else:
            os.link(temp, dest)
    finally:
        temp.unlink(missing_ok=True)
    delivered = dest.stat()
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
        return self.client.get(self.url + "torrents/info").raise_for_status().json()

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

    def add(self, j):
        data = {
            "savepath": REMOTE + "/" + j["tag"],
            "tags": j["tag"],
            "autoTMM": "false",
            "stopped": "false",
            "paused": "false",
        }
        files = None
        torrent = None
        if j["url"].startswith("magnet:"):
            if j.get("aniBT"):
                try:
                    torrent = torrents.convert(j["url"])
                except (httpx.HTTPError, ValueError, OSError):
                    pass
            if torrent is None:
                data["urls"] = trackers.submission_url(j)
        else:
            rid = torrents.release_id(j["url"])
            torrent = fetch(torrents.torrent_url(rid) if rid else j["url"])
        if torrent is not None:
            if not torrent.startswith(b"d"):
                raise ValueError("无效种子")
            files = {
                "torrents": ("episode.torrent", torrent, "application/x-bittorrent")
            }
        response = self.client.post(
            self.url + "torrents/add", data=data, files=files
        ).raise_for_status()
        if response.text.strip() == "Fails.":
            raise ValueError("下载器拒绝任务")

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
