from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from subscriptions import anibt, app, io, mikan, personal, torrents
from subscriptions.engine import Engine
from subscriptions.model import Show, parse, select
from subscriptions.providers import feed

XML = """<rss xmlns:a="https://anibt.net/xmlns/rss/1.0/"><channel><item>
<title>Demo - 02 [1080P]</title><a:bgmId>1234</a:bgmId><a:animeTitle>測試番劇</a:animeTitle>
<a:episode>2</a:episode><a:releaseId>rel_demo</a:releaseId></item></channel></rss>""".encode()


@pytest.fixture
def engine(tmp_path, monkeypatch):
    obj = Engine(tmp_path / "state.json")
    monkeypatch.setattr(app, "engine", obj)
    monkeypatch.setattr(app, "st", obj.state)
    monkeypatch.setattr(app, "PREVIEW", True)
    monkeypatch.setattr(anibt, "groups", lambda _: {"seriesNumberMap": []})
    monkeypatch.setattr(torrents, "stats", lambda rows: None)
    return obj


def test_personal(engine, monkeypatch):
    token = "example-private-token"

    @contextmanager
    def stream(method, url, **kwargs):
        assert url == personal.ENDPOINT + "?key=" + token + "&limit=200"
        assert not kwargs["follow_redirects"]
        yield httpx.Response(200, content=XML)

    monkeypatch.setattr(httpx, "stream", stream)
    app.command(
        "anibt", {"link": personal.ENDPOINT + "?token=x&key=" + token + "&limit=200"}
    )
    app.command("anibt", {})
    shows = engine.state["shows"]
    assert len(shows) == 1 and engine.personal.path.stat().st_mode & 0o777 == 0o600
    assert (
        token not in engine.file.read_text()
        and token.encode() not in app.command("state", {}).body
    )
    key = next(iter(shows))
    show = Show(**shows[key])
    assert show.title == "测试番剧"
    _, picks, errors, _, _ = engine.evaluate(key, show)
    assert not errors and list(picks) == [2]
    app.command("delete", {"key": key})
    app.command("anibt", {})
    assert not shows
    app.command("anibt", {"disconnect": True})
    assert not engine.personal.path.exists()
    assert not engine.state["jobs"]


def test_invalid_personal_links():
    for url in [
        "http://anibt.net/rss/subscriptions.xml?key=x",
        personal.ENDPOINT + "?key=x&limit=201",
        personal.ENDPOINT + "?key=x&key=x",
        "https://anibt.net@localhost/rss/subscriptions.xml?key=x",
    ]:
        with pytest.raises(ValueError):
            personal.credentials(url)


def test_personal_preserves_local(engine, monkeypatch):
    app.command("save", {"show": {"kind": "anime", "bgm": 1234, "title": "原作"}})
    monkeypatch.setattr(
        personal, "read_feed", lambda _: list(parse(XML, personal=True))
    )
    engine.personal.sync(personal.ENDPOINT + "?key=test")
    assert len(engine.state["shows"]) == 1
    assert list(engine.state["shows"].values())[0]["feeds"][0]["url"] == feed(1234)
    engine.personal.sync(disconnect=True)
    assert next(iter(engine.state["shows"].values()))["enabled"]


def test_merge_and_source_outage(engine, monkeypatch):
    show = Show(bgm=1234, automatic=True, title="示例", feeds=[dict(url=feed(1234))])

    def rss(*args, **kw):
        return XML

    monkeypatch.setattr(anibt.rss, "get", rss)
    candidate = {
        **next(parse(XML)),
        "url": "https://mikanani.me/Download/123/example.torrent",
    }
    monkeypatch.setattr(mikan, "releases", lambda s: [candidate])
    rows, picks, *_ = engine.evaluate("k", show, True)
    assert len(rows) == 2 and list(picks) == [2]

    def fail(*args, **kwargs):
        raise OSError()

    monkeypatch.setattr(anibt.rss, "get", fail)
    assert engine.evaluate("k", show, True)[1][2]["url"] == candidate["url"]
    monkeypatch.setattr(anibt.rss, "get", rss)
    monkeypatch.setattr(mikan, "releases", fail)
    assert engine.evaluate("k", show, True)[1][2]["url"].endswith("rel_demo.torrent")


def test_mikan_identity(monkeypatch):
    monkeypatch.setattr(mikan, "current", lambda _: [("10", "同名"), ("11", "同名")])
    monkeypatch.setattr(mikan, "subject", lambda mid, _: int(mid) + 100)
    assert mikan.lookup(111, "同名", 0) == "11"
    assert mikan.lookup(115, "同名", 0) is None


def test_conversion_and_other_download(monkeypatch):
    statuses = [202, 200]

    @contextmanager
    def stream(method, url, **kwargs):
        assert method == "POST" and url.endswith("/api/magnet-to-torrent")
        assert "passkey" not in str(kwargs)
        yield httpx.Response(
            statuses.pop(0), headers={"Retry-After": "1"}, content=b"d4:infodee"
        )

    monkeypatch.setattr(httpx, "stream", stream)
    monkeypatch.setattr(torrents.time, "sleep", lambda n: None)
    assert (
        torrents.convert("magnet:?xt=urn:btih:" + "a" * 40 + "&tr=passkey")
        == b"d4:infodee"
    )
    urls = []
    monkeypatch.setattr(app, "fetch", lambda url: urls.append(url) or b"d4:infodee")
    assert (
        app.command("torrent", {"source": "https://anibt.net/other-release/orel_demo"})[
            "name"
        ]
        == "orel_demo.torrent"
    )
    assert urls == ["https://anibt.net/api/other-torrent/orel_demo.torrent"]
    with pytest.raises(ValueError):
        app.command("torrent", {"source": "https://localhost/private"})


@pytest.mark.parametrize(
    "status,body,cookie,expected",
    [
        (200, b"Ok.\n", "SID=legacy", True),
        (204, b"", "QBT_SID_8080=current", True),
        (204, b"", "SID=current", True),
        (200, b"Fails.", "", False),
        (200, b"", "SID=unexpected", False),
        (204, b"", "", False),
        (204, b"", "visitor=unrelated", False),
        (401, b"Unauthorized", "", False),
    ],
)
def test_downloader_login(monkeypatch, status, body, cookie, expected):
    def handle(request):
        if request.url.path == "/api/v2/auth/login":
            assert request.method == "POST"
            headers = {"Set-Cookie": cookie + "; Path=/; HttpOnly"} if cookie else {}
            return httpx.Response(status, content=body, headers=headers)
        assert request.url.path == "/api/v2/torrents/info"
        assert cookie in request.headers["Cookie"]
        return httpx.Response(200, json=[])

    client = httpx.Client(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    monkeypatch.setenv("QB_URL", "http://localhost:8080")
    monkeypatch.setenv("QB_USER", "test")
    monkeypatch.setenv("QB_PASSWORD", "example")
    if expected:
        with client:
            assert io.QB().tasks() == []
    else:
        with pytest.raises((ValueError, httpx.HTTPStatusError)):
            io.QB()
    assert client.is_closed


@pytest.mark.parametrize("kind", ["movie", "series", "av", "anime", None])
def test_public_trackers_are_opt_in_and_not_stored_with_jobs(monkeypatch, kind):
    calls = []

    def handle(request):
        calls.append(parse_qs(request.content.decode())["urls"][0])
        return httpx.Response(200, text="Ok.")

    client = httpx.Client(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    monkeypatch.setenv("QB_URL", "http://localhost:8080")
    monkeypatch.delenv("QB_USER", raising=False)
    monkeypatch.delenv("VIDEO_PUBLIC_TRACKERS", raising=False)
    magnet = "magnet:?xt=urn:btih:" + "ab" * 20
    job = dict(tag="test", url=magnet)
    if kind:
        job["kind"] = kind
    trackers = ["udp://public.invalid:1337/announce", "https://peer.invalid/announce"]
    with client:
        qb = io.QB()
        qb.add(job)
        monkeypatch.setenv("VIDEO_PUBLIC_TRACKERS", " ".join([*trackers, trackers[0]]))
        qb.add(job)
    assert calls[0] == job["url"] == magnet
    if kind in ("movie", "series"):
        assert parse_qs(urlsplit(calls[1]).query) == {
            "xt": ["urn:btih:" + "ab" * 20],
            "tr": trackers,
        }
    else:
        assert calls[1] == magnet


@pytest.mark.parametrize(
    "tracker",
    [
        "udp://peer.invalid/announce",
        "udp://peer.invalid:65536/announce",
        "https://user:secret@peer.invalid/announce",
        "https://peer.invalid/announce?passkey=secret",
        "https://peer.invalid/secret/announce",
        "https://127.0.0.1/announce",
        "https://device.local/announce",
        "https://peer.invalid/announce#secret",
        " ".join(f"udp://public.invalid:{i}/announce" for i in range(1, 10)),
    ],
)
def test_bad_tracker_configuration_is_not_submitted_or_echoed(monkeypatch, tracker):
    monkeypatch.setenv("QB_URL", "http://localhost:8080")
    monkeypatch.delenv("QB_USER", raising=False)
    monkeypatch.setenv("VIDEO_PUBLIC_TRACKERS", tracker)
    qb = io.QB()
    with qb.client, pytest.raises(ValueError, match="VIDEO_PUBLIC_TRACKERS") as err:
        qb.add(dict(tag="test", kind="movie", url="magnet:?xt=urn:btih:" + "ab" * 20))
    assert tracker not in str(err.value)


def test_tracker_and_upload(monkeypatch):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json=[] if request.method == "GET" else {})

    monkeypatch.setenv("QB_URL", "http://localhost")
    monkeypatch.delenv("QB_USER", raising=False)
    monkeypatch.setattr(io, "fetch", lambda url: b"d4:infodee")
    qb = io.QB()
    qb.client.close()
    qb.client = httpx.Client(transport=httpx.MockTransport(handle))
    qb.add(dict(url=torrents.torrent_url("rel_demo"), tag="test"))
    qb.ensure_tracker("hash")
    assert b"application/x-bittorrent" in calls[0].content
    assert b'name="stopped"\r\n\r\nfalse' in calls[0].content
    assert (
        calls[2].url.path.endswith("addTrackers")
        and b"tracker.anibt.net" in calls[2].content
    )
    qb.client.close()


def test_tracker_seeder_tie_and_outage(monkeypatch):
    from_rows = list(parse(XML))
    rows = from_rows + [{**from_rows[0], "url": torrents.torrent_url("rel_second")}]

    def stats(*args, **kwargs):
        return httpx.Response(
            200,
            request=httpx.Request("POST", args[0]),
            json={
                "statsByRelease": {
                    "release": {
                        "rel_demo": {"state": "missing"},
                        "rel_second": {"state": "fresh", "seeders": 8},
                    }
                }
            },
        )

    monkeypatch.setattr(httpx, "post", stats)
    torrents.stats(rows)
    assert "seeders" not in rows[0]
    show = Show(title="Demo", automatic=True, feeds=[dict(url=feed(1234))])
    assert select(show, [rows], {}, set(), {}, {})[1][2]["url"] == rows[1]["url"]

    def fail(*args, **kwargs):
        raise httpx.ReadTimeout("test")

    monkeypatch.setattr(httpx, "post", fail)
    torrents.stats(from_rows)
    assert "seeders" not in from_rows[0]


def test_preview_qb_read_only(engine, monkeypatch):
    monkeypatch.setenv("QB_URL", "http://localhost")
    monkeypatch.delenv("QB_USER", raising=False)
    monkeypatch.setattr(app, "qb_checked", None)
    monkeypatch.setattr(app, "qb_report", None)
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("version"):
            return httpx.Response(200, text="v5.3.2")
        return httpx.Response(
            200,
            json=[
                dict(name="private title", state="downloading"),
                dict(name="other", state="stoppedUP"),
            ],
        )

    client = httpx.Client(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(httpx, "Client", lambda **kw: client)
    state = app.command("state", {})
    assert b"private title" not in state.body and b'"downloading":1' in state.body
    assert app.downloader_status()["total"] == 2
    assert calls == [("GET", "/api/v2/app/version"), ("GET", "/api/v2/torrents/info")]
    assert not engine.state["live"]
