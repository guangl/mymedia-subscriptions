"""Black-box contract test for the standalone Rust executable, no Python dependencies."""

import argparse
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

ROOTS = {
    "LIBRARY": "anime",
    "STAGE": "stage",
    "MOVIE_LIBRARY": "movie",
    "SERIES_LIBRARY": "series",
    "AV_LIBRARY": ".private-video",
}
STEMS = {
    "movie": "Demo.Beacon.2026.1080p",
    "series": "Demo.Orbit.S02E01.1080p",
    "av": "ZZZ-005-C.1080p",
}
CAPTION = "1\n00:00:00,000 --> 00:00:00,180\n测试字幕\n"


class Local(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, value):
        body = (value if isinstance(value, str) else json.dumps(value)).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/api/v2/app/version":
            return self.reply("v5.3.0")
        if url.path == "/api/v2/transfer/info":
            return self.reply({"connection_status": "connected"})
        if url.path == "/api/v2/torrents/info":
            return self.reply(list(self.server.tasks.values()))
        assert self.headers["X-Api-Key"] == "public-only"
        if url.path == "/api/v1/indexer":
            return self.reply(
                [
                    dict(id=i, enable=True, privacy=p, protocol="torrent")
                    for i, p in enumerate(["public", "private"], 1)
                ]
            )
        if url.path == "/api/v1/search":
            params = parse_qs(url.query)
            assert params["indexerIds"] == ["1"]
            kind = "movie" if params["categories"] == ["2000"] else "series"
            return self.reply(
                [
                    dict(
                        indexerId=1,
                        title=STEMS[kind],
                        protocol="torrent",
                        infoHash=h * 40,
                        seeders=4,
                    )
                    for h in (self.server.movies if kind == "movie" else ["b"])
                ]
            )
        self.send_error(404)

    def do_POST(self):
        data = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/api/v2/torrents/add":
            params = parse_qs(data.decode())
            tag = params["tags"][0]
            assert tag not in self.server.tasks
            digest = params["urls"][0].split("btih:")[1][:40]
            assert digest in ["a" * 40, "b" * 40, "d" * 40]
            assert params["savepath"] == ["/stage/" + tag]
            self.server.tasks[tag] = dict(
                tags=tag,
                save_path="/stage/" + tag,
                hash=digest,
                progress=0,
                state="stoppedDL" if params["stopped"] == ["true"] else "downloading",
            )
            return self.reply("Ok.")
        if self.path.startswith("/api/v2/torrents/"):
            assert parse_qs(data.decode())["deleteFiles"] == ["false"]
            action = self.path.split("/")[-1]
            self.server.controls.append(action)
            [item] = [
                t
                for t in self.server.tasks.values()
                if t["hash"] == parse_qs(data.decode())["hashes"][0]
            ]
            item["state"] = "stoppedDL" if action == "stop" else "downloading"
            return self.reply("Ok.")
        assert self.headers["Authorization"] == "Bearer fixture-metadata"
        body = json.loads(data)
        if self.path == "/v1/search":
            movie = body["kind"] == "movie"
            return self.reply(
                dict(
                    candidates=[
                        dict(
                            provider="tmdb",
                            id="701" if movie else "702",
                            title="灯塔" if movie else "试播剧",
                            original_title="Demo Beacon" if movie else "Demo Orbit",
                            year=2026 if movie else 2025,
                        )
                    ],
                    notes=[],
                )
            )
        assert self.path == "/v1/subscriptions" and body["op"] == "tmdb_season"
        return self.reply(
            {
                "id": 702,
                "status": "Ended",
                "seasons": [
                    {"season_number": n, "id": n + 1, "episode_count": 1}
                    for n in [0, 1, 2]
                ],
                "season/2": dict(
                    id=3,
                    season_number=2,
                    episodes=[
                        dict(
                            show_id=702,
                            episode_number=1,
                            season_number=2,
                            air_date="2000-01-01",
                        )
                    ],
                ),
            }
        )


@contextmanager
def running(binary, env):
    command = [binary]
    if os.getenv("MYMEDIA_TEST_RUNTIME"):
        command.extend(["--exact", "tests::runtime_fixture", "--nocapture"])
        env = {**env, "MYMEDIA_TEST_RUNTIME": "1"}
    child = subprocess.Popen(
        command, env=env, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True
    )
    try:
        line = child.stderr.readline().strip()
        assert line.startswith("订阅服务正在监听 127.0.0.1:"), line
        base = "http://" + line.split()[-1]

        def post(action, body=None, expected=200, token=env["TOKEN"]):
            req = Request(
                base + "/api/" + action,
                json.dumps(body or {}).encode(),
                {
                    "Authorization": "Bearer " + token,
                    "Content-Type": "application/json",
                },
            )
            try:
                response = urlopen(req, timeout=8)
            except HTTPError as exc:
                response = exc
            with response:
                result = json.load(response)
                assert response.status == expected, (action, result)
                if expected == 200:
                    assert response.headers["Cache-Control"] == "no-store"
                return result

        yield post
    finally:
        child.terminate()
        try:
            child.wait(timeout=12)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
            raise
        assert child.returncode == 0, child.stderr.read()


def until(post, predicate):
    for _ in range(150):
        state = post("state", {"_readiness": True})
        if predicate(state):
            return state
        time.sleep(0.1)
    raise AssertionError(state)


def exercise(binary, root, media, site):
    assert media.is_absolute() and media.resolve() == media and media.name == "media"
    assert set(p.name for p in media.iterdir()) == set(ROOTS.values())
    for folder in media.iterdir():
        marker = folder / ".media-subscriptions-root"
        assert folder.resolve() == folder and list(folder.iterdir()) == [marker]
        assert (
            marker.is_file() and not marker.is_symlink() and marker.stat().st_size == 0
        )
    base = "http://127.0.0.1:" + str(site.server_port)
    path = root / "isolated.json"
    env = dict(
        PATH=os.environ["PATH"],
        MYMEDIA_BIND="127.0.0.1:0",
        STATE=str(path),
        TOKEN=secrets.token_hex(24),
        QB_URL=base,
        QB_STAGE="/stage",
        MIN_GIB="0",
        MYMEDIA_METADATA_URL=base,
        MYMEDIA_METADATA_TOKEN="fixture-metadata",
        MYMEDIA_METADATA_TMDB="1",
        PROWLARR_URL=base,
        PROWLARR_API_KEY="public-only",
        **{k: str(media / name) for k, name in ROOTS.items()},
    )
    if "LLVM_PROFILE_FILE" in os.environ:
        env["LLVM_PROFILE_FILE"] = os.environ["LLVM_PROFILE_FILE"]
    live = root / "unmounted.json"
    live.write_text(json.dumps(dict(live=True, shows={})))
    with running(binary, dict(env, STATE=str(live), LIBRARY="", AV_LIBRARY="")) as post:
        assert post("state")["live"]
        post("pause")
    for private in ("0", "1"):
        with running(
            binary, dict(env, PREVIEW="1", AV_PREVIEW=private, AV_LIBRARY="")
        ) as post:
            assert post("state")["preview"]
            post("state", ["invalid"], expected=422)
            post("start", expected=400)
    with running(binary, dict(env, TOKEN="short")) as post:
        post("state", expected=401)
    with running(binary, env) as post:
        post("state", expected=401, token="wrong")
        post("unknown", expected=400)
        assert post("state")["downloader"]["connected"]
        for kind in ["movie", "series"]:
            [show] = post("discover", dict(q="Demo", kind=kind, season=2))
            if kind == "series":
                assert post("seasons", {"ref": show["ref"]}) == {"seasons": [1, 2]}
                post("saveSeasons", dict(show=show, seasons=[1]), 400)
            post("save", {"show": show})
            post("save", {"show": show}, 400)
        post("start", expected=400)
        post("start", {"stopped": True})
        state = until(post, lambda st: len(st["jobs"]) == 2 and len(site.tasks) == 2)
        tag = next(iter(state["jobs"]))
        for action in ["stop", "startTask", "retry"]:
            post(action, {"tag": tag})
        assert site.controls == ["stop", "start"]
        post("pause")
        [private] = post("discover", {"kind": "av", "q": "ZZZ005"})
        post("save", {"show": private})
    # Restart after the stall window. Require a stopped offer, then a verified
    # handoff. The old torrent and its files must remain untouched.
    state = json.loads(path.read_text())
    old = next(k for k, t in site.tasks.items() if t["hash"] == "a" * 40)
    site.tasks[old].update(state="stalledDL", dlspeed=0)
    site.movies.append("d")
    state["jobs"][old]["_watch"] = dict(
        since=int(time.time()) - 10, last=int(time.time()), point=[0, None, None, None]
    )
    state["live"] = True
    env["QB_STALL_SECONDS"] = "5"
    path.write_text(json.dumps(state))
    with running(binary, env) as post:
        until(post, lambda st: len(st["jobs"]) == 3)
        post("pause")
    assert site.tasks[old]["state"] == "stoppedDL"
    assert site.controls == ["stop", "start", "stop", "start"]
    assert (
        site.tasks[json.loads(path.read_text())["jobs"][old]["_replaced"]]["state"]
        == "downloading"
    )
    # Inject a persisted, in-flight private receipt to avoid contacting a private index.
    state = json.loads(path.read_text())
    key = next(k for k, v in state["shows"].items() if v["kind"] == "av")
    tag = "af-private"
    state["jobs"][tag] = dict(
        key=key,
        kind="av",
        tag=tag,
        at=time.time(),
        state="下载中",
        n=1,
        progress=0,
        score=1,
        url="magnet:?xt=urn:btih:" + "c" * 40,
    )
    state["status"][key] = {"at": time.time()}
    site.tasks[tag] = dict(tags=tag, hash="c" * 40, save_path="/stage/" + tag)
    sample = root / "sample.mkv"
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
            str(sample),
        ],
        check=True,
        timeout=20,
    )
    for tag, job in state["jobs"].items():
        if tag == old:
            continue
        stage = media / "stage" / tag / "release"
        stage.mkdir(parents=True)
        src = stage / (STEMS[job["kind"]] + ".mkv")
        shutil.copyfile(sample, src)
        src.with_suffix(".chs.srt").write_text(CAPTION)
        site.tasks[tag].update(progress=1, state="stalledUP")
    state["live"] = True
    path.write_text(json.dumps(state))
    with running(binary, env) as post:
        view = until(post, lambda st: len(st["_deliveries"]) == 3)
        assert len(view["jobs"]) == 4
        compact = post("state", {"compact": True})
        assert "_deliveries" not in compact and "status" not in compact
        assert "magnet:" not in json.dumps(view) and "af-private" in view["jobs"]
        post("pause")
    result = {}
    for tag, job in json.loads(path.read_text())["jobs"].items():
        if tag == old:
            continue
        dest = Path(job["path"])
        assert dest.read_bytes() == sample.read_bytes()
        subs = dest.parent if job["kind"] == "av" else dest.parent / "Subs"
        assert (subs / (dest.stem + ".chs.srt")).read_text() == CAPTION
        result[job["kind"]] = str(dest.relative_to(media))
        folder = media / "stage" / tag
        assert folder.parent == media / "stage" and tag.startswith("af-")
        shutil.rmtree(folder)
    if media.parent == root:
        verify_season_pack(binary, env, sample, site)
        verify_paused_inventory(binary, env, sample)
        verify_archive(binary, env, sample, site)
    return result


def verify_archive(binary, env, sample, site):
    path = Path(env["STATE"])
    tag = "af-archive"
    show = dict(
        kind="movie",
        title="Archive Film",
        ref="tmdb:88",
        season=1,
        year=2025,
        enabled=True,
        total=1,
        skip=[],
    )
    digest = "f" * 40
    source = Path(env["STAGE"]) / tag / "verified" / "Archive Film.mkv"
    source.parent.mkdir(parents=True)
    shutil.copyfile(sample, source)
    file = dict(
        path="verified/Archive Film.mkv",
        size=sample.stat().st_size,
        sha1=hashlib.sha1(sample.read_bytes(), usedforsecurity=False).hexdigest(),
    )
    job = dict(
        tag=tag,
        key="show",
        kind="movie",
        n=1,
        at=time.time(),
        state="downloading",
        score=1,
        url="https://archive.org/download/verified/verified_archive.torrent",
        _file=file,
        _expected=digest,
    )
    site.tasks[tag] = dict(
        tags=tag, hash=digest, save_path="/stage/" + tag, state="stalledUP", progress=1
    )
    path.write_text(
        json.dumps(
            dict(
                live=True,
                shows={"show": show},
                jobs={tag: job},
                status={"show": dict(at=time.time())},
            )
        )
    )
    with running(binary, env) as post:
        view = until(post, lambda st: len(st["_deliveries"]) == 1)
        assert view["jobs"][tag]["state"] == "完成"
        assert file["sha1"] not in json.dumps(view)
        post("pause")
    assert source.read_bytes() == sample.read_bytes()
    dest = Path(json.loads(path.read_text())["history"]["show"]["1"]["path"])
    assert dest.read_bytes() == sample.read_bytes()


def verify_paused_inventory(binary, env, sample):
    root = Path(env["LIBRARY"])
    path = Path(env["STATE"])
    show = dict(
        kind="anime",
        title="季风 (2021) [tmdbid=22]",
        season=1,
        bgm=121,
        include=[],
        exclude=[],
        prefer=[],
        enabled=False,
        start=1,
        total=3,
        skip=[],
        feeds=[dict(url="https://example.org/rss")],
    )
    path.write_text(json.dumps(dict(live=True, shows={"series": show})))
    for folder, title in [
        ("季风/Season 01", "季风 S01E01 [bangumiid=121]"),
        ("季风 (2021) [tmdbid=22]/Season 1", "Archive S01E02"),
        ("季风/Season 1", "季风 S01E03 [bangumiid=122]"),
    ]:
        destination = root / folder
        destination.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(sample, destination / (title + ".mkv"))
    with running(binary, env) as post:
        view = until(post, lambda st: "series" in st["status"])
        assert view["status"]["series"]["have"] == [1, 2]
        assert view["status"]["series"]["gaps"] == [3]
        assert not view["jobs"]
        post("backfill", {"all": True}, 400)


def verify_season_pack(binary, env, sample, site):
    """A persisted pack survives a restart and yields separate, paired deliveries."""
    path = Path(env["STATE"])
    season = dict(
        kind="series",
        ref="tvmaze:123",
        title="12.3",
        originalTitle="12.3",
        year=2018,
        season=2,
        total=2,
        enabled=True,
        skip=[],
    )
    tag = "af-season"
    folder = Path(env["STAGE"]) / tag / "Season"
    folder.mkdir(parents=True)
    for n in [1, 2]:
        stem = f"12.3.Some.Name.S02EP{n:02}"
        shutil.copyfile(sample, folder / (stem + ".mkv"))
        (folder / (stem + ".cht.srt")).write_text(CAPTION + str(n))
    digest = "e" * 40
    pack = dict(
        alias="12.3: Some Name",
        root=folder.name,
        digest=digest,
        ref=season["ref"],
        season=2,
        sizes={p.name: p.stat().st_size for p in folder.iterdir()},
    )
    job = dict(
        tag=tag,
        key="show",
        kind="series",
        n=1,
        state="downloading",
        url="https://example.org/season.torrent",
        at=time.time(),
        score=1,
        _episodes=[1, 2],
        _pack=pack,
        _expected=digest,
    )
    state = dict(
        live=True,
        shows={"show": season},
        jobs={tag: job},
        status={"show": dict(at=time.time(), aired=[1, 2], gaps=[1, 2])},
    )
    path.write_text(json.dumps(state))
    site.tasks[tag] = dict(
        tags=tag, hash=digest, save_path="/stage/" + tag, state="stalledUP", progress=1
    )
    with running(binary, env) as post:
        view = until(post, lambda st: len(st["_deliveries"]) == 2)
        assert view["status"]["show"]["finished"]
        assert len(view["jobs"]) == 2 and digest not in json.dumps(view)
        post("pause")
    history = json.loads(path.read_text())["history"]["show"]
    for n in [1, 2]:
        dest = Path(history[str(n)]["path"])
        assert dest.read_bytes() == sample.read_bytes()
        assert (
            dest.parent / "Subs" / (dest.stem + ".cht.srt")
        ).read_text() == CAPTION + str(n)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("binary", type=Path)
    parser.add_argument("--media", type=Path)
    args = parser.parse_args()
    with (
        tempfile.TemporaryDirectory() as tmp,
        ThreadingHTTPServer(("127.0.0.1", 0), Local) as site,
    ):
        root = Path(tmp).resolve()
        media = args.media or root / "media"
        if not args.media:
            for name in ROOTS.values():
                (media / name).mkdir(parents=True)
                (media / name / ".media-subscriptions-root").touch()
        site.movies = ["a"]
        site.tasks = {}
        site.controls = []
        Thread(target=site.serve_forever, daemon=True).start()
        try:
            print(json.dumps(exercise(args.binary.resolve(), root, media, site)))
        finally:
            site.shutdown()


if __name__ == "__main__":
    main()
