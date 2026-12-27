"""Public archive transport, delivery checks and failures with no external downloads."""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import httpx
import pytest
from test_archive_flow import NAME, fixture_job
from test_archive_identity import MOVIE, SERIES, file, item

from subscriptions import io, torrent_identity
from subscriptions.engine import Engine
from subscriptions.video import archive, delivery
from subscriptions.video.archive import avi, episode, intake, mirrors, transport
from subscriptions.video.model import Video


def test_qualified_archive_mirror_requires_matching_range_and_origin(monkeypatch):
    job = fixture_job()
    base = "https://ia123.us.archive.org/1/items/"
    redirect = base + NAME.replace(" ", "%20")
    reply = httpx.Response(302, headers={"location": redirect})
    client = MagicMock()
    client.__enter__.return_value = client
    monkeypatch.setattr(httpx, "Client", lambda **options: client)
    host = "127.0.0.1"
    monkeypatch.setattr(
        mirrors.socket, "getaddrinfo", lambda *a: [(0, 0, 0, 0, (host, 443))]
    )
    assert mirrors.discover(dict(job, _file=dict(path="../bad"))) is None
    client.head.side_effect = [httpx.Response(200), httpx.Response(301), reply]
    for _ in range(3):
        assert mirrors.discover(job) is None
    host = "1.1.1.1"
    client.head.side_effect = [
        reply,
        httpx.Response(206),
        reply,
        httpx.Response(206, headers={"Content-Range": "bytes 0-0/5"}),
    ]
    assert mirrors.discover(job) is None
    assert mirrors.discover(job) == base
    assert client.cookies.clear.call_count == 2


def test_supplement_rechecks_job_and_skips_duplicate_nodes(monkeypatch, tmp_path):
    engine = Engine(tmp_path / "test.json")
    job = dict(fixture_job(), key="x")
    qb = Mock(url="http://local/")
    qb.tasks.return_value = []
    seed = "https://ia123.us.archive.org/1/items/"
    monkeypatch.setattr(mirrors, "discover", Mock(side_effect=[OSError, None, seed]))
    mirrors.supplement(engine, qb, job)
    mirrors.supplement(engine, qb, job)
    monkeypatch.setattr(mirrors.recovery, "enabled", lambda *a: False)
    mirrors.supplement(engine, qb, job)
    monkeypatch.setattr(mirrors, "discover", lambda j: seed)
    monkeypatch.setattr(mirrors.recovery, "enabled", lambda *a: True)
    task = dict(state="downloading", progress=0.1, hash=job["hash"])
    monkeypatch.setattr(
        mirrors.transfers.Tasks, "get", Mock(side_effect=[None, task, task])
    )
    qb.client.get.return_value.raise_for_status.return_value.json.side_effect = [
        [dict(url=seed)],
        [dict(url="https://other/")],
    ]
    for _ in range(3):
        mirrors.supplement(engine, qb, job)
    qb.client.post.assert_called_once_with(
        "http://local/torrents/addWebSeeds", data=dict(hash=task["hash"], urls=seed)
    )


def test_archive_catalogue_and_verified_second_server(monkeypatch):
    raw = b"d4:infod6:lengthi3eee"
    key = "demo"
    record = dict(
        name="demo_archive.torrent",
        format="Archive BitTorrent",
        size=str(len(raw)),
        sha1=hashlib.sha1(raw, usedforsecurity=False).hexdigest(),
    )
    data = dict(
        dir="/1/items/demo",
        metadata=dict(identifier=key, mediatype="movies"),
        files=[record],
        d1="ia123.us.archive.org",
        d2="dn456.us.archive.org",
        server="ia789.us.archive.org",
    )
    transport._json.cache_clear()
    with monkeypatch.context() as patch:
        patch.setattr(transport._CAPACITY, "acquire", lambda **k: False)
        with pytest.raises(ValueError, match="繁忙"):
            transport.query("Orbit")
    fetch = Mock(
        side_effect=[
            b"[]",
            b'{"response":{"docs":[]}}',
            b"{}",
            json.dumps(data),
            OSError,
            b"truncated",
            raw,
        ]
    )
    monkeypatch.setattr(io, "fetch", fetch)
    with pytest.raises(ValueError, match="无效"):
        transport.query("Orbit")
    assert transport.query("Orbit") == []
    for name in ["..", key]:
        with pytest.raises(ValueError):
            transport.metadata(name)
    try:
        transport._json.cache_clear()
        torrent, digest = transport.source(transport.link(key))
        assert digest == torrent_identity.torrent(raw)
        assert b"ia123.us.archive.org" in torrent
        assert not transport._servers({}, key)
        monkeypatch.setattr(transport, "metadata", lambda k: data)
        for size in [0, 8388609]:
            record["size"] = size
            with pytest.raises(torrent_identity.Rejected):
                transport.source(transport.link(key))
    finally:
        transport._json.cache_clear()


def test_archive_filters_indices_and_malformed_candidates(monkeypatch):
    title = "Northern Lights 1941"
    name = title + ".mp4"
    assert archive.releases(MOVIE.model_copy(update={"year": 0})) == ([], [])
    assert archive.releases(
        MOVIE.model_copy(update={"title": "x", "originalTitle": ""})
    ) == ([], [])
    assert not archive._identity(
        MOVIE, dict(title="Northern Lights 1930", year=1941), "year"
    )
    assert not archive._details(file(".hidden"), "demo")
    assert not archive._details(file(name, size=-1), "demo")
    assert not archive._item(MOVIE, dict(item(title), files=[]))
    for row in [file(name, height="bad"), file(name, length=-1)]:
        assert not archive._item(MOVIE, item(title, row))
    assert archive._item(
        MOVIE,
        item(
            title,
            file(name),
            file("Northern Lights 1941.avi", original=name, sha1="bad"),
        ),
    )
    monkeypatch.setattr(transport, "query", lambda q: {})
    assert archive.releases(MOVIE)[1]
    docs = [None] + [
        dict(title=title, identifier=i, year="1941")
        for i in ("one", "one", "two", "three", "four", "five")
    ]
    monkeypatch.setattr(transport, "query", lambda q: docs)
    lookup = Mock(side_effect=[OSError, item("Other"), item("Other"), item("Other")])
    monkeypatch.setattr(transport, "metadata", lookup)
    assert archive.releases(MOVIE)[1]
    assert lookup.call_count == 4


def test_disc_intake_checks_size_and_pins_measured_version(monkeypatch, tmp_path):
    show = Video(kind="movie", ref="tmdb:1", title="Demo Beacon", year=2026)
    job = fixture_job()
    path = tmp_path / NAME
    path.parent.mkdir()
    path.write_bytes(b"wrong size")
    for entry in [None, {"path": "../x"}]:
        with pytest.raises(ValueError):
            intake._source(tmp_path, [path], dict(job, _file=entry), show)
    with pytest.raises(delivery.UnusableRelease, match="大小"):
        intake._source(tmp_path, [path], job, show)
    path.write_bytes(b"media")
    monkeypatch.setattr(intake, "_source", lambda *a: (path, path.stat()))
    job["_disc"] = True

    def prepare(src, show, n, work, probe, **kw):
        part = work / "sample.mkv"
        part.write_bytes(b"demo")
        assert probe(part, require_audio=False, with_duration=True) == (480, 900)
        probe(part, require_audio=True, with_duration=True)
        return {n: part}

    monkeypatch.setattr(episode, "prepare", prepare)
    with intake.verified(
        tmp_path, [path], job, show, lambda *a, **kw: (480, 900)
    ) as batch:
        target = batch.checked(1)
        assert batch.measured(target, require_audio=True) == 480
        with pytest.raises(ValueError):
            batch.measured(target, require_audio=False)


def test_dvd_failures_keep_source_and_distinguish_retry(monkeypatch, tmp_path):
    refs = {1: "归来的故人", 2: "等待曙光"}
    with monkeypatch.context() as patch:
        patch.setattr(episode.matching, "_number", Mock(side_effect=ValueError))
        assert episode._read_card("第1集 归来的故人", {}) is None
    monkeypatch.setattr(episode, "_frames", lambda *a: [tmp_path / "frame"])
    monkeypatch.setattr(episode, "_run", lambda *a: b"")
    with pytest.raises(delivery.RetryableError):
        episode._identify(None, {}, tmp_path, 0)
    assert episode._identify(None, {}, tmp_path, float("inf")) is None
    monkeypatch.setattr(
        episode.dvd, "chapters", Mock(side_effect=[[], [SimpleNamespace(duration=3)]])
    )
    with pytest.raises(delivery.UnusableRelease):
        episode._index(None, {}, tmp_path)
    assert not episode._index(None, {}, tmp_path)
    monkeypatch.delenv("VIDEO_DVD_EPISODES", raising=False)
    with pytest.raises(ValueError):
        episode.prepare(None, SERIES, 1, tmp_path, None)
    monkeypatch.setenv("VIDEO_DVD_EPISODES", "1")
    monkeypatch.setattr(
        episode.catalogue,
        "episode_names",
        Mock(side_effect=[OSError, {}, refs, refs, refs]),
    )
    monkeypatch.setattr(episode, "_index", Mock(side_effect=[{}, OSError, ValueError]))
    for error in (
        delivery.RetryableError,
        delivery.UnusableRelease,
        delivery.UnusableRelease,
        delivery.RetryableError,
        delivery.UnusableRelease,
    ):
        with pytest.raises(error):
            episode.prepare(None, SERIES, 1, tmp_path, None)
    monkeypatch.setattr(episode.dvd, "extract", Mock())
    monkeypatch.setattr(episode, "_remux", Mock())
    episode._export(
        None,
        SimpleNamespace(duration=1000),
        tmp_path / "out",
        lambda *a, **k: (480, 1001),
    )
    monkeypatch.setattr(
        avi.subprocess,
        "run",
        Mock(return_value=SimpleNamespace(stdout=b'{"streams":[]}')),
    )
    assert avi._probe(tmp_path / "sample", "avi", "stream") == {"streams": []}
