"""Exercise the real scheduler, downloader client, restart and filesystem handoff.

All HTTP traffic terminates in this module. FFmpeg generates a colour sample
and the test stages it on a disposable filesystem with the required markers.
"""

import errno
import json
import logging
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from urllib.parse import parse_qs

import httpx
import pytest

from subscriptions import app, engine, io, transfers
from subscriptions.model import Show
from subscriptions.video import catalogue, library, resources
from subscriptions.video.model import Video

MOUNTS = {
    "LIBRARY": "anime",
    "STAGE": "stage",
    "AV_LIBRARY": ".private-video",
    "MOVIE_LIBRARY": "movie",
    "SERIES_LIBRARY": "series",
}
NUMBER = "ZZZ-005"
MOVIE = {
    "kind": "movie",
    "title": "灯塔",
    "originalTitle": "Demo Beacon",
    "year": 2026,
    "ref": "tmdb:701",
}
SERIES = {
    "kind": "series",
    "title": "试播剧",
    "originalTitle": "Demo Orbit",
    "season": 2,
    "year": 2025,
    "ref": "tmdb:702",
}
STEMS = {
    "av": "zzz-005-C.1080p",
    "movie": "Demo.Beacon.2026.1080p",
    "series": "Demo.Orbit.S02E01.1080p",
}
DESTINATIONS = {
    "av": ".private-video/ZZZ-005.mkv",
    "movie": "movie/灯塔 (2026) [tmdbid=701]/灯塔 (2026) [tmdbid=701].mkv",
    "series": "series/试播剧 (2025) [tmdbid=702]/Season 02/试播剧 (2025) S02E01 [tmdbid=702].mkv",
}
CAPTION = "1\n00:00:00,000 --> 00:00:00,180\n测试字幕\n"


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    return make_sample(tmp_path_factory.mktemp("synthetic") / "sample.mkv")


def make_sample(path):
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=teal:size=1920x1080:rate=5:duration=0.4",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=sample_rate=48000:channel_layout=stereo:d=0.4",
            "-c:a",
            "aac",
            "-c:v",
            "mpeg4",
            "-threads",
            "1",
            str(path),
        ],
        check=True,
        timeout=20,
    )
    assert io.probe(path) == 1080
    return path


class Sandbox:
    def __init__(self, path, sample):
        self.path = path
        self.sample = sample
        self.tasks = {}
        self.actions = []
        self.searches = []
        self.aired = [1]
        self.total = 1
        self.index_lists = 0

    def metadata(self, ref, season):
        assert (ref, season) == ("tmdb:702", 2)
        return self.total, self.aired.copy()

    def http(self, request):
        url = request.url
        assert url.scheme == "https"
        if url.host == "javdb.com":
            return self.javdb(url)
        if url.host == "index.invalid":
            return self.indexer(request)
        if url.host != "queue.invalid":
            pytest.fail("Unexpected external HTTP request")
        return self.downloader(request)

    def javdb(self, url):
        if url.path == "/search":
            assert url.params["q"] == NUMBER
            self.searches.append("av")
            return httpx.Response(
                200,
                text=(
                    '<div class="movie-list"><a class="box" href="/v/demo">'
                    '<div class="video-title"><strong>ZZZ-005</strong></div></a></div>'
                ),
            )
        assert url.path == "/v/demo"
        return httpx.Response(
            200,
            text=(
                '<div class="movie-panel-info"><div class="first-block">'
                '<span class="value">ZZZ-005</span></div></div>'
                '<div class="magnet-name"><a href="magnet:?xt=urn:btih:'
                + "b" * 40
                + '&amp;tr=https://tracker.invalid">ZZZ-005-C 1080p</a></div>'
            ),
        )

    def indexer(self, request):
        url = request.url
        assert request.headers["X-Api-Key"] == "synthetic-index-key"
        if url.path == "/api/v1/indexer":
            self.index_lists += 1
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 7,
                        "enable": True,
                        "privacy": "public",
                        "protocol": "torrent",
                    }
                ],
            )
        assert url.path == "/api/v1/search"
        assert url.params.get_list("indexerIds") == ["7"]
        kind = {"Demo Beacon": "movie", "Demo Orbit": "series"}[url.params["query"]]
        self.searches.append(kind)
        titles = (
            [STEMS["movie"], "Demo.Beacon.2024.1080p"]
            if kind == "movie"
            else [f"Demo.Orbit.S02E{n:02}.1080p" for n in range(1, 4)]
            + ["Demo.Orbit.S01E01.2160p"]
        )
        return httpx.Response(
            200,
            json=[
                {
                    "title": name,
                    "infoHash": f"{index:040x}",
                    "seeders": 3,
                    "indexerId": 7,
                    "protocol": "torrent",
                }
                for index, name in enumerate(titles, 101 if kind == "movie" else 1)
            ],
        )

    def downloader(self, request):
        url = request.url
        assert url.path.startswith("/api/v2/")
        action = url.path.removeprefix("/api/v2/")
        if action == "app/version":
            return httpx.Response(200, text="v5.1.0")
        if action == "torrents/info":
            return httpx.Response(200, json=list(self.tasks.values()))
        assert request.method == "POST"
        fields = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if action == "torrents/add":
            tag = fields["tags"]
            assert tag not in self.tasks and fields["savepath"] == io.REMOTE + "/" + tag
            assert fields["autoTMM"] == "false"
            assert (
                fields["urls"].startswith("magnet:?xt=urn:btih:")
                and "&" not in fields["urls"]
            )
            self.tasks[tag] = {
                "tags": "user, " + tag,
                "save_path": fields["savepath"],
                "hash": fields["urls"].split(":")[-1],
                "state": "downloading",
                "progress": 0.4,
                "dlspeed": 1024,
            }
        else:
            assert action in ("torrents/start", "torrents/stop", "torrents/delete")
            assert fields["deleteFiles"] == "false"
            assert fields["hashes"] in {task["hash"] for task in self.tasks.values()}
        self.actions.append(action)
        return httpx.Response(200, text="Ok.")

    def restart(self, monkeypatch):
        process = engine.Engine(self.path / "state.json")
        monkeypatch.setattr(app, "engine", process)
        monkeypatch.setattr(app, "st", process.state)

    def subscribe(self, kind):
        if kind == "av":
            [show] = app.command("discover", {"kind": "av", "q": "zzz005"})
            assert not self.searches
        else:
            show = MOVIE if kind == "movie" else SERIES
        assert app.command("save", {"show": show})["ok"]
        [key] = app.st["shows"]
        assert app.command("start", {"stopped": True})["ok"]
        app.engine.cycle()
        return key

    def stage(self, tag, stem):
        folder = io.STAGE / tag / "release"
        folder.mkdir(parents=True)
        file = folder / (stem + ".mkv")
        shutil.copyfile(self.sample, file)
        (folder / (stem + ".chs.srt")).write_text(CAPTION)
        self.tasks[tag].update(state="stalledUP", progress=1)
        return file


@pytest.fixture
def sandbox(tmp_path, sample, monkeypatch):
    path = tmp_path.resolve()
    for folder in MOUNTS.values():
        directory = path / folder
        directory.mkdir()
        (directory / library.MARKER).touch()
    return configure_sandbox(path, sample, monkeypatch, scratch=path)


def configure_sandbox(path, sample, monkeypatch, *, scratch):
    for name, folder in MOUNTS.items():
        monkeypatch.setenv(name, str(path / folder))
    for name, value in {
        "MIN_GIB": "0",
        "PREVIEW": "0",
        "AV_SOURCE": "javdb-javbus",
        "VIDEO_PUBLIC_TRACKERS": "",
        "QB_URL": "https://queue.invalid",
        "QB_USER": "",
        "WEBHOOK": "https://webhook.invalid",
        "PROWLARR_URL": "https://index.invalid",
        "PROWLARR_API_KEY": "synthetic-index-key",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(io, "ROOT", path / "anime")
    monkeypatch.setattr(io, "STAGE", path / "stage")
    for module in (io, engine):
        monkeypatch.setattr(module, "REMOTE", "/downloads/test")
    monkeypatch.setattr(app, "PREVIEW", False)
    monkeypatch.setattr(app, "qb_checked", None)
    monkeypatch.setattr(app, "qb_report", None)
    monkeypatch.setattr(resources, "_indexers_cache", None)
    box = Sandbox(scratch, sample)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, r: box.http(r))
    monkeypatch.setattr(catalogue, "season_info", box.metadata)
    box.restart(monkeypatch)
    return box


def snapshot():
    return json.loads(app.command("state", {}).body)


def private_checks(box, tag):
    state = snapshot()
    job = state["jobs"][tag]
    assert job["title"] == "私密视频"
    assert not ({"path", "hash", "url"} & job.keys())
    assert not state["history"]
    assert not state["status"][job["key"]].get("decisions")
    body = json.dumps(state, ensure_ascii=False)
    assert all(
        token not in body
        for token in (
            str(box.path),
            ".private-video",
            "magnet:",
            "b" * 40,
            "tracker.invalid",
            "javdb.com",
            "queue.invalid",
            "synthetic-index-key",
        )
    )
    for part in ("events", "notes", "outbox", "jobs"):
        assert NUMBER not in json.dumps(state[part])


@pytest.mark.parametrize("kind", ["av", "movie", "series"])
def test_restart_delivery_and_organized_file_never_requeued(
    sandbox, monkeypatch, kind, caplog
):
    with caplog.at_level(logging.INFO):
        key = sandbox.subscribe(kind)
        [tag] = sandbox.tasks
        assert app.st["jobs"][tag]["state"] == "等待下载器"
        assert app.engine.file.stat().st_mode & 0o777 == 0o600
        assert snapshot()["items"][0]["status"] == "下载中"
        sandbox.restart(monkeypatch)
        app.engine.cycle()
        assert app.st["jobs"][tag]["progress"] == 0.4
        if kind == "av":
            private_checks(sandbox, tag)
        src = sandbox.stage(tag, STEMS[kind])
        app.engine.cycle()
        dest = sandbox.path / DESTINATIONS[kind]
        assert app.st["jobs"][tag]["state"] == "完成"
        assert src.read_bytes() == dest.read_bytes() == sandbox.sample.read_bytes()
        assert io.probe(dest) == 1080
        subs = dest.parent if kind == "av" else dest.parent / "Subs"
        assert (subs / (dest.stem + ".chs.srt")).read_text() == CAPTION
        assert snapshot()["items"][0]["status"] == "已完成"
        assert not app.st["shows"][key]["enabled"]
        if kind == "av":
            private_checks(sandbox, tag)
            assert all(
                value not in caplog.text
                for value in (
                    NUMBER,
                    "magnet:",
                    "javdb.com",
                    "tracker.invalid",
                    "b" * 40,
                    str(sandbox.path),
                )
            )
        dest.rename(sandbox.path / "organized.mkv")
        sandbox.restart(monkeypatch)
        app.command("toggle", {"keys": [key], "enabled": True})
        app.command("refresh", {"key": key})
        app.engine.cycle()
        assert app.st["status"][key]["have"] == [1]
        assert sandbox.actions == ["torrents/add"]
        assert sandbox.searches == [kind]


@pytest.mark.parametrize("kind", ["movie", "series", "av"])
@pytest.mark.parametrize("cross_volume", [True, False])
def test_restart_after_publish_repairs_missing_subtitle_and_rebuilds_receipt(
    sandbox, monkeypatch, kind, cross_volume
):
    key = sandbox.subscribe(kind)
    [tag] = sandbox.tasks
    source = sandbox.stage(tag, STEMS[kind])
    target = sandbox.path / DESTINATIONS[kind]
    folder = target.parent if kind == "av" else target.parent / "Subs"
    subtitle = folder / (target.stem + ".chs.srt")

    if cross_volume:
        link = os.link

        def separate_mount(src, dst, **kwargs):
            if "src_dir_fd" not in kwargs:
                raise OSError(errno.EXDEV, "cross-volume fixture")
            return link(src, dst, **kwargs)

        monkeypatch.setattr(os, "link", separate_mount)

    def crash(*args):
        raise SystemExit("stopped before state save")

    with monkeypatch.context() as stopped:
        stopped.setattr(transfers, "complete", crash)
        with pytest.raises(SystemExit):
            app.engine.cycle()
    assert not app.st["history"].get(key)
    assert subtitle.read_text() == CAPTION
    assert source.samefile(target) != cross_volume
    identity = [target.stat().st_dev, *io.identity(target)]
    subtitle.unlink()
    sandbox.restart(monkeypatch)
    app.engine.cycle()
    assert app.st["jobs"][tag]["state"] == "完成"
    assert source.read_bytes() == target.read_bytes() == sandbox.sample.read_bytes()
    assert [target.stat().st_dev, *io.identity(target)] == identity
    assert subtitle.read_text() == CAPTION
    state = json.loads(app.command("state", {"compact": True, "_readiness": True}).body)
    assert state["_deliveries"] == {tag: identity}
    assert sandbox.actions == ["torrents/add"]
    if kind == "av":
        private_checks(sandbox, tag)


@pytest.mark.parametrize("kind", ["movie", "av"])
def test_temporary_probe_error_retries_same_download_across_restart(
    sandbox, monkeypatch, kind
):
    key = sandbox.subscribe(kind)
    [tag] = sandbox.tasks
    source = sandbox.stage(tag, STEMS[kind])

    def timeout(path, *, require_audio):
        assert path == source and require_audio
        raise subprocess.TimeoutExpired(["ffprobe", str(path)], 40)

    with monkeypatch.context() as outage:
        outage.setattr(io, "probe", timeout)
        app.engine.cycle()
        assert app.st["jobs"][tag]["state"] == "等待入库"
        assert not app.st["history"].get(key)
        assert not (sandbox.path / DESTINATIONS[kind]).exists()
        assert "_deliveryRetries" not in snapshot()["jobs"][tag]
        if kind == "av":
            private_checks(sandbox, tag)
    sandbox.restart(monkeypatch)
    app.engine.cycle()
    assert app.st["jobs"][tag]["state"] == "完成"
    assert sandbox.actions == ["torrents/add"]
    assert sandbox.searches == [kind]


def test_persistent_probe_errors_stop_after_two_retries(sandbox, monkeypatch):
    key = sandbox.subscribe("movie")
    [tag] = sandbox.tasks
    sandbox.stage(tag, STEMS["movie"])
    attempts = []

    def timeout(path, *, require_audio):
        attempts.append(path)
        raise subprocess.TimeoutExpired("ffprobe", 40)

    monkeypatch.setattr(io, "probe", timeout)
    for expected in ("等待入库", "等待入库", "异常", "异常"):
        sandbox.restart(monkeypatch)
        app.engine.cycle()
        assert app.st["jobs"][tag]["state"] == expected
    assert len(attempts) == 3
    assert sandbox.actions == ["torrents/add"] and sandbox.searches == ["movie"]
    assert not app.st["history"].get(key)
    assert not (sandbox.path / DESTINATIONS["movie"]).exists()


@pytest.mark.parametrize(
    ("kind", "existing"),
    [
        ("av", ".private-video/zzz-005-CD1.mkv"),
        ("movie", "movie/Demo.Beacon.2026.720p.mkv"),
        ("series", "series/Demo Orbit (2025)/Season 02/Demo Orbit S02E01.mkv"),
    ],
)
def test_existing_media_skips_remote_release_lookup(sandbox, kind, existing):
    dest = sandbox.path / existing
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(sandbox.sample, dest)
    old = io.identity(dest)
    key = sandbox.subscribe(kind)
    assert not sandbox.searches and not sandbox.tasks
    assert app.st["status"][key]["have"] == [1]
    assert snapshot()["items"][0]["status"] == "已完成"
    assert io.identity(dest) == old


@pytest.mark.parametrize(
    ("kind", "stem"),
    [
        ("av", "ZZZ-005-CD1"),
        ("av", "ZZZ-005 ZZZ-006"),
        ("av", "ZZZ-0051"),
        ("movie", "Demo.Beacon.2025"),
        ("movie", "Demo.Beacon.Two.2026"),
        ("series", "Demo.Orbit.S01E01"),
        ("series", "Demo.Orbit.S02E02"),
        ("series", "Demo.Orbit.S02E01-E02"),
    ],
)
def test_downloaded_video_identity_rechecked_before_install(sandbox, kind, stem):
    key = sandbox.subscribe(kind)
    [tag] = sandbox.tasks
    src = sandbox.stage(tag, stem)
    app.engine.cycle()
    assert app.st["jobs"][tag]["state"] == "异常"
    assert not app.st["jobs"][tag].get("_unusable")
    assert not app.st["history"].get(key)
    assert src.exists() and not (sandbox.path / DESTINATIONS[kind]).exists()
    if kind == "av":
        private_checks(sandbox, tag)


def test_pioneer_one_delivers_only_the_episode_and_its_captions(sandbox):
    show = Video(kind="series", ref="tvmaze:4908", title="Pioneer One", year=2010)
    job = dict(tag="pilot", n=1, score=1, url="https://index.invalid/pilot")
    folder = io.STAGE / job["tag"] / "Pioneer.One.S01E01.720p.x264-VODO"
    (folder / "Sample").mkdir(parents=True)
    main = folder / "Pioneer.One.S01E01.720p.x264-VODO.mkv"
    preview = folder / "Sample" / "Pioneer.One.S01E01.720p.x264.Sample-VODO.mkv"
    shutil.copyfile(sandbox.sample, main)
    # Use the actual release's proportions with a small, generated video.
    size = main.stat().st_size * 32_134_815 // 1_172_308_607
    preview.write_bytes(b"x" * size)
    (folder / "vodo.nfo").write_text("metadata")
    main.with_suffix(".en.srt").write_text(CAPTION)
    (preview.parent / "English.srt").write_text("preview")
    (folder / f"{preview.stem}.en.srt").write_text("preview")
    receipt = io.install(show, job, None)
    dest = io.directory(show) / "Pioneer One (2010) S01E01.mkv"
    assert receipt["path"] == str(dest)
    assert dest.read_bytes() == main.read_bytes() == sandbox.sample.read_bytes()
    assert preview.stat().st_size == size > 0
    [caption] = (dest.parent / "Subs").iterdir()
    assert caption.name == dest.stem + ".en.srt"
    assert caption.read_text() == CAPTION


def test_movie_with_a_marked_sample_is_delivered_once(sandbox):
    key = sandbox.subscribe("movie")
    [tag] = sandbox.tasks
    main = sandbox.stage(tag, STEMS["movie"])
    preview = main.parent / "sample" / f"{main.stem}.sample.mkv"
    preview.parent.mkdir()
    preview.write_bytes(b"x" * (main.stat().st_size // 20))
    app.engine.cycle()
    assert app.st["jobs"][tag]["state"] == "完成"
    assert app.st["status"][key]["have"] == [1]
    assert (sandbox.path / DESTINATIONS["movie"]).read_bytes() == main.read_bytes()
    assert preview.exists()


@pytest.mark.parametrize(
    ("folder", "name", "size"),
    [
        ("", "Demo.Orbit.S02E01.1080p.Sample.mkv", 1),
        ("Extras", "Demo.Orbit.S02E01.1080p.Sample.mkv", 1),
        ("Other/Sample", "Demo.Orbit.S02E01.1080p.Sample.mkv", 1),
        ("Sample", "Demo.Orbit.S02E01.1080p.mkv", 1),
        ("Sample", "Demo.Orbit.S02E02.1080p.Sample.mkv", 1),
        ("Sample", "Demo.Orbit.S02E01.1080p.Sample.mp4", 1),
        ("Sample", "Sample.mkv", 1),
        ("Sample", "Demo.Orbit.S02E01.1080p.Sample.mkv", 0),
        ("Sample", "Demo.Orbit.S02E01.1080p.Sample.mkv", "oversize"),
    ],
)
def test_uncertain_secondary_videos_still_require_review(sandbox, folder, name, size):
    key = sandbox.subscribe("series")
    [tag] = sandbox.tasks
    main = sandbox.stage(tag, STEMS["series"])
    other = main.parent / folder / name
    other.parent.mkdir(parents=True, exist_ok=True)
    if size == "oversize":
        size = main.stat().st_size // 20 + 1
    other.write_bytes(b"x" * size)
    app.engine.cycle()
    assert app.st["jobs"][tag]["state"] == "异常"
    assert not app.st["history"].get(key)
    assert main.exists() and other.exists()
    assert not (sandbox.path / DESTINATIONS["series"]).exists()


@pytest.mark.parametrize(
    "problem", ["empty", "only", "extra", "wrong", "link", "existing"]
)
def test_sample_does_not_bypass_main_file_guards(sandbox, problem):
    key = sandbox.subscribe("series")
    [tag] = sandbox.tasks
    stem = "Demo.Orbit.S02E02" if problem == "wrong" else STEMS["series"]
    main = sandbox.stage(tag, stem)
    dest = sandbox.path / DESTINATIONS["series"]
    if problem != "empty":
        (main.parent / "Sample").mkdir()
        (main.parent / "Sample" / f"{stem}.Sample.mkv").write_bytes(b"x")
    if problem in ("empty", "only", "link"):
        main.unlink()
    if problem == "link":
        main.symlink_to(sandbox.sample)
    if problem == "extra":
        shutil.copyfile(sandbox.sample, main.parent / "Demo.Orbit.S02E02.mkv")
    if problem == "existing":
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"original")
    app.engine.cycle()
    assert app.st["jobs"][tag]["state"] == "异常"
    assert not app.st["history"].get(key)
    if problem == "existing":
        assert dest.read_bytes() == b"original"
    else:
        assert not dest.exists()


@pytest.mark.parametrize("kind", ["anime", "av"])
def test_sample_exception_is_not_applied_to_anime_or_private_releases(sandbox, kind):
    show = (
        Show(title="Demo", feeds=[{"url": "https://index.invalid/feed"}])
        if kind == "anime"
        else Video(kind="av", title=NUMBER, ref="av:" + NUMBER)
    )
    folder = io.STAGE / "excluded"
    (folder / "Sample").mkdir(parents=True)
    shutil.copyfile(sandbox.sample, folder / f"{show.title}.mkv")
    (folder / "Sample" / f"{show.title}.Sample.mkv").write_bytes(b"x")
    with pytest.raises(ValueError, match="需人工确认多文件"):
        io.install(show, {"tag": folder.name, "n": 1}, None)


@pytest.mark.parametrize(
    "problem", ["multiple", "remote", "symlink", "marker", "invalid", "conflict"]
)
def test_delivery_fails_closed_and_preserves_existing_files(sandbox, problem):
    key = sandbox.subscribe("av")
    [tag] = sandbox.tasks
    src = sandbox.stage(tag, STEMS["av"])
    dest = sandbox.path / DESTINATIONS["av"]
    if problem == "multiple":
        shutil.copyfile(sandbox.sample, src.parent / "second.mkv")
    if problem == "remote":
        sandbox.tasks[tag]["save_path"] = "/downloads/other-task"
    if problem == "symlink":
        path = io.STAGE / tag
        moved = path.rename(sandbox.path / "outside")
        path.symlink_to(moved, target_is_directory=True)
    if problem == "marker":
        (dest.parent / library.MARKER).unlink()
    if problem == "invalid":
        src.write_bytes(b"not video")
    if problem == "conflict":
        dest.write_bytes(b"preserve this file")
    app.engine.cycle()
    assert app.st["jobs"][tag]["state"] == "异常"
    assert bool(app.st["jobs"][tag].get("_unusable")) == (problem == "invalid")
    assert not app.st["history"].get(key)
    assert src.exists()
    if problem == "conflict":
        assert dest.read_bytes() == b"preserve this file"
    else:
        assert not dest.exists()
    assert not list(dest.parent.glob("*.srt"))
    private_checks(sandbox, tag)


@pytest.mark.parametrize(
    "kind,folder",
    [
        ("av", "visible"),
        ("movie", ".private-video/films"),
        ("series", "stage/incoming"),
    ],
)
def test_reject_bad_mount_before_searching(sandbox, monkeypatch, kind, folder):
    mount = sandbox.path / folder
    mount.mkdir(parents=True)
    (mount / library.MARKER).touch()
    monkeypatch.setenv(library.ENV[kind], str(mount))
    key = sandbox.subscribe(kind)
    assert app.st["status"][key]["errors"]
    assert not sandbox.searches and not sandbox.tasks


def test_cancel_hides_private_job_then_removes_receipts_without_touching_files(
    sandbox, monkeypatch
):
    key = sandbox.subscribe("av")
    [tag] = sandbox.tasks
    src = sandbox.stage(tag, STEMS["av"])
    av_dir = library.root("av")
    monkeypatch.delenv("AV_LIBRARY")
    hidden = snapshot()
    assert key not in hidden["shows"] and tag not in hidden["jobs"]
    assert NUMBER not in json.dumps(hidden) and "av" not in hidden["kinds"]
    monkeypatch.setenv("AV_LIBRARY", str(av_dir))
    for action in ("stop", "startTask", "deleteTask"):
        app.command(action, {"tag": tag})
    assert sandbox.actions == [
        "torrents/add",
        "torrents/stop",
        "torrents/start",
        "torrents/delete",
    ]
    app.command("refresh", {"key": key})
    app.engine.cycle()
    assert sandbox.searches == ["av"]
    assert app.st["jobs"][tag]["state"] == "取消"
    app.command("delete", {"key": key})
    assert not app.st["jobs"] and not app.st["shows"]
    assert src.read_bytes() == sandbox.sample.read_bytes()


def test_retry_reuses_task_after_wrong_filename_is_corrected(sandbox):
    sandbox.subscribe("movie")
    [tag] = sandbox.tasks
    src = sandbox.stage(tag, "Wrong.Movie.2026")
    app.engine.cycle()
    assert app.st["jobs"][tag]["state"] == "异常"
    src.rename(src.with_name(STEMS["movie"] + ".mkv"))
    app.command("retry", {"tag": tag})
    app.engine.cycle()
    assert app.st["jobs"][tag]["state"] == "完成"
    assert (sandbox.path / DESTINATIONS["movie"]).exists()
    assert sandbox.actions == ["torrents/add"]


def test_series_downloads_only_missing_aired_episodes_then_follows_next_airing(sandbox):
    dest = sandbox.path / DESTINATIONS["series"]
    dest.parent.mkdir(parents=True)
    shutil.copyfile(sandbox.sample, dest)
    sandbox.total = 3
    sandbox.aired = [1, 2]
    key = sandbox.subscribe("series")
    [second] = sandbox.tasks
    assert app.st["jobs"][second]["n"] == 2
    sandbox.stage(second, "Demo.Orbit.S02E02")
    app.engine.cycle()
    assert app.st["shows"][key]["enabled"]
    assert app.st["status"][key]["have"] == [1, 2]
    sandbox.aired = [1, 2, 3]
    app.command("refresh", {"key": key})
    app.engine.cycle()
    _, third = sandbox.tasks
    assert app.st["jobs"][third]["n"] == 3
    sandbox.stage(third, "Demo.Orbit.S02E03")
    app.engine.cycle()
    assert app.st["status"][key]["have"] == [1, 2, 3]
    assert snapshot()["items"][0]["status"] == "已完成"
    assert len(list(dest.parent.glob("*.mkv"))) == 3


def test_private_job_error_does_not_echo_raw_downloader_diagnostics(
    sandbox, monkeypatch
):
    def reject(self, job):
        raise ValueError(f"{job['url']} {io.STAGE} {NUMBER} https://tracker.invalid")

    monkeypatch.setattr(io.QB, "add", reject)
    sandbox.subscribe("av")
    [tag] = app.st["jobs"]
    assert app.st["jobs"][tag]["state"] == "异常"
    private_checks(sandbox, tag)


def test_private_invalid_mount_diagnostic_never_includes_an_internal_path(
    sandbox, monkeypatch
):
    def missing_root(_kind):
        raise ValueError(f"{sandbox.path}/.private-video/ZZZ-005")

    monkeypatch.setattr(library, "root", missing_root)
    key = sandbox.subscribe("av")
    state = snapshot()
    assert state["status"][key]["errors"]
    assert str(sandbox.path) not in json.dumps(state)
    assert not sandbox.searches and not sandbox.tasks


@pytest.mark.parametrize("action", ["pause", "delete"])
def test_stop_during_remote_lookup_prevents_stale_submission(
    sandbox, monkeypatch, action
):
    original = sandbox.http

    def intercept(request):
        if request.url.host == "javdb.com" and request.url.path == "/v/demo":
            [key] = app.st["shows"]
            app.command(action, {"key": key})
        return original(request)

    monkeypatch.setattr(sandbox, "http", intercept)
    key = sandbox.subscribe("av")
    assert not sandbox.tasks and not app.st["jobs"]
    if action == "delete":
        assert key not in app.st["shows"] and key not in app.st["status"]
    else:
        assert app.st["live"] is False


def test_mount_removed_during_remote_lookup_never_submits(sandbox, monkeypatch):
    original = sandbox.http

    def intercept(request):
        if request.url.host == "javdb.com" and request.url.path == "/v/demo":
            (sandbox.path / ".private-video" / library.MARKER).unlink()
        return original(request)

    monkeypatch.setattr(sandbox, "http", intercept)
    key = sandbox.subscribe("av")
    assert not sandbox.tasks and not app.st["jobs"]
    assert snapshot()["status"][key]["errors"]


def test_mixed_scan_keeps_private_search_out_of_shared_index_and_public_snapshot(
    sandbox, monkeypatch
):
    [private] = app.command("discover", {"kind": "av", "q": NUMBER})
    for show in (MOVIE, private, SERIES):
        app.command("save", {"show": show})
    app.command("start", {"stopped": True})
    app.engine.cycle()
    assert sorted(sandbox.searches) == ["av", "movie", "series"]
    assert len(sandbox.tasks) == 3
    assert sandbox.index_lists == 1
    monkeypatch.delenv("AV_LIBRARY")
    visible = snapshot()
    assert {item["kind"] for item in visible["items"]} == {"movie", "series"}
    assert len(visible["jobs"]) == 2 and len(visible["status"]) == 2
    assert NUMBER not in json.dumps(visible)


def test_av_preview_returns_no_links_and_performs_no_write_to_downloader(
    sandbox, monkeypatch
):
    [private] = app.command("discover", {"kind": "av", "q": NUMBER})
    monkeypatch.setattr(app, "PREVIEW", True)
    result = app.command("preview", {"show": private})
    assert len(result["rows"]) == 1
    assert set(result["rows"][0]) == {"title", "n", "reason"}
    assert "magnet:" not in json.dumps(result)
    assert not sandbox.tasks and not app.st["jobs"]


def test_existing_caption_is_never_overwritten(sandbox):
    sandbox.subscribe("movie")
    [tag] = sandbox.tasks
    src = sandbox.stage(tag, STEMS["movie"])
    dest = sandbox.path / DESTINATIONS["movie"]
    subs = dest.parent / "Subs"
    subs.mkdir(parents=True)
    previous = subs / (dest.stem + ".chs.srt")
    previous.write_text("keep the previous subtitle")
    app.engine.cycle()
    assert app.st["jobs"][tag]["state"] == "异常"
    assert previous.read_text() == "keep the previous subtitle"
    assert src.exists() and not dest.exists()
    assert not list(dest.parent.glob("*.part"))


def test_private_snapshot_also_redacts_persisted_diagnostics_after_restart(
    sandbox, monkeypatch
):
    key = sandbox.subscribe("av")
    [tag] = sandbox.tasks
    diagnostic = f"{io.STAGE} {NUMBER} https://tracker.invalid"
    app.st["jobs"][tag]["error"] = diagnostic
    app.st["status"][key].update(errors=[diagnostic], decisions=[{"title": diagnostic}])
    app.engine.save()
    sandbox.restart(monkeypatch)
    private_checks(sandbox, tag)
    assert snapshot()["status"][key]["errors"]


def test_subtitle_link_cannot_escape_movie_library(sandbox):
    sandbox.subscribe("movie")
    [tag] = sandbox.tasks
    src = sandbox.stage(tag, STEMS["movie"])
    dest = sandbox.path / DESTINATIONS["movie"]
    dest.parent.mkdir(parents=True)
    target = sandbox.path / "outside"
    target.mkdir()
    (dest.parent / "Subs").symlink_to(target, target_is_directory=True)
    app.engine.cycle()
    assert src.exists() and not dest.exists() and not list(target.iterdir())
    assert app.st["jobs"][tag]["state"] == "异常"


@pytest.mark.parametrize("kind", ["movie", "series", "av"])
def test_reject_video_only_delivery_before_creating_a_receipt(sandbox, kind):
    key = sandbox.subscribe(kind)
    [tag] = sandbox.tasks
    path = sandbox.stage(tag, STEMS[kind])
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-i",
            str(sandbox.sample),
            "-map",
            "0:v:0",
            "-an",
            "-c:v",
            "copy",
            str(path),
        ],
        check=True,
        timeout=20,
    )
    app.engine.cycle()
    assert app.st["jobs"][tag]["state"] == "异常"
    assert app.st["jobs"][tag].get("_unusable")
    assert not app.st["history"].get(key)
    assert not (sandbox.path / DESTINATIONS[kind]).exists()
    assert app.st["shows"][key]["enabled"]
    if kind == "av":
        assert "缺少音频轨" not in snapshot()["jobs"][tag]["error"]
    else:
        assert "缺少音频轨" in snapshot()["jobs"][tag]["error"]


@pytest.mark.parametrize("action", ["submit", "install"])
def test_slow_transfers_allow_reads_but_serialize_conflicting_writes(
    sandbox, monkeypatch, action
):
    if action == "install":
        key = sandbox.subscribe("movie")
        [tag] = sandbox.tasks
        sandbox.stage(tag, STEMS["movie"])
        module, name = engine, "install"
    else:
        app.command("save", {"show": MOVIE})
        [key] = app.st["shows"]
        app.command("start", {"stopped": True})
        module, name = io.QB, "add"

    entered, proceed, attempted = Event(), Event(), Event()
    real = getattr(module, name)

    def block(*args, **kwargs):
        entered.set()
        assert proceed.wait(timeout=10)
        return real(*args, **kwargs)

    def pause():
        attempted.set()
        return app.command("pause", {})

    monkeypatch.setattr(module, name, block)
    with ThreadPoolExecutor(max_workers=3) as pool:
        cycle = pool.submit(app.engine.cycle)
        try:
            assert entered.wait(timeout=5)
            pause_call = pool.submit(pause)
            assert attempted.wait(timeout=5)
            report = pool.submit(snapshot).result(timeout=3)
            [job] = report["jobs"].values()
            assert job["key"] == key and job["state"] != "完成"
            assert not pause_call.done() and report["live"]
            assert not (sandbox.path / DESTINATIONS["movie"]).exists()
        finally:
            proceed.set()
        cycle.result(timeout=5)
        assert pause_call.result(timeout=5) == {"ok": True}
    assert not snapshot()["live"]
    assert sandbox.actions == ["torrents/add"]
    assert (sandbox.path / DESTINATIONS["movie"]).exists() == (action == "install")


@pytest.mark.parametrize(
    "scenario", ["restart", "wrong_year", "changed_ref", "already_present"]
)
def test_english_movie_match_survives_restart_and_rechecks_file(
    sandbox, monkeypatch, scenario
):
    movie = dict(MOVIE, ref="wikidata:Q701", originalTitle="灯台")
    monkeypatch.setattr(resources, "english_film_title", lambda show: "Demo Beacon")
    indexer = sandbox.indexer

    def source(request):
        if request.url.params.get("query") in ("灯塔", "灯台"):
            return httpx.Response(200, json=[])
        return indexer(request)

    monkeypatch.setattr(sandbox, "indexer", source)
    if scenario == "already_present":
        shutil.copyfile(sandbox.sample, sandbox.path / "movie/Demo.Beacon.2026.mkv")
    app.command("save", {"show": movie})
    app.command("start", {"stopped": True})
    app.engine.cycle()
    if scenario == "already_present":
        assert not sandbox.tasks and snapshot()["items"][0]["status"] == "已完成"
        return
    [tag] = sandbox.tasks
    assert "_movieLabel" not in snapshot()["jobs"][tag]
    sandbox.restart(monkeypatch)
    if scenario == "changed_ref":
        app.st["jobs"][tag]["_movieLabel"][0] = "wikidata:Q702"
    src = sandbox.stage(
        tag, "Demo.Beacon.2024" if scenario == "wrong_year" else STEMS["movie"]
    )
    dest = sandbox.path / "movie/灯塔 (2026)/灯塔 (2026).mkv"
    app.engine.cycle()
    if scenario in ("wrong_year", "changed_ref"):
        assert app.st["jobs"][tag]["state"] == "异常" and not dest.exists()
        return
    assert app.st["jobs"][tag]["state"] == "完成"
    assert dest.read_bytes() == src.read_bytes()
