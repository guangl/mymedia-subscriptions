"""Bounded metadata and download reads using local fakes only."""

from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from subscriptions import anime_library, io, mikan, model, summary, torrents
from subscriptions import torrent_identity as identity
from subscriptions.video.model import Video

URL = "https://example.org/demo"
TORRENT = b"d4:infod6:lengthi12eee"
MAGNET = "magnet:?xt=urn:btih:" + identity.torrent(TORRENT)


def show(**params):
    return model.Show(title="Orbit", feeds=[dict(url=URL)], **params)


def test_fetch_limits_public_hosts_and_bytes(monkeypatch):
    with pytest.raises(ValueError, match="HTTPS"):
        io.fetch("http://127.0.0.1")

    def addresses(*args):
        return [(0, 0, 0, 0, (host, 443))]

    monkeypatch.setattr(io.socket, "getaddrinfo", addresses)
    host = "127.0.0.1"
    with pytest.raises(ValueError, match="非公网"):
        io.fetch(URL)
    host = "1.1.1.1"

    @contextmanager
    def stream(*a, **kw):
        yield httpx.Response(200, request=httpx.Request("GET", URL), content=data)

    monkeypatch.setattr(httpx, "stream", stream)
    data = b"test"
    assert io.fetch(URL) == data
    data = b"x" * 8388609
    with pytest.raises(ValueError, match="超限"):
        io.fetch(URL)


def test_invalid_mount_stage_and_probe_handling(monkeypatch, tmp_path):
    stage = tmp_path / "stage"
    assert not io._mounted(stage)
    monkeypatch.setattr(io, "ROOT", tmp_path)
    monkeypatch.setattr(io, "STAGE", stage)
    with pytest.raises(ValueError, match="独立"):
        io.guard()
    with pytest.raises(ValueError, match="映射"):
        io.stage_directory("unknown")
    monkeypatch.setattr(io, "ROOT", tmp_path / "library")
    monkeypatch.setattr(io, "_mounted", lambda _: True)
    monkeypatch.setenv("MIN_GIB", "1")
    monkeypatch.setattr(io.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    with pytest.raises(ValueError, match="不足"):
        io.guard()
    monkeypatch.setattr(
        io.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(stdout=b'{"streams":[],"format":{}}'),
    )
    for audio in (True, False):
        with pytest.raises((io.delivery.UnusableRelease, ValueError), match="检测失败"):
            io.probe(stage, require_audio=audio)
    hidden = show(automatic=True)
    hidden.title = "．hidden"
    assert io.directory(hidden).name == "Season 1"


def test_partial_file_selection(monkeypatch, tmp_path):
    stage = tmp_path / "job"
    stage.mkdir()
    path = stage / "demo.mkv"
    path.write_bytes(b"video")
    monkeypatch.setattr(io, "guard", lambda s: None)
    monkeypatch.setattr(io, "STAGE", tmp_path)
    monkeypatch.setattr(io.intake, "selected", lambda *a: nullcontext(path))
    monkeypatch.setattr(io, "publish_selected", lambda *a: a[-1])
    item = Video(kind="movie", ref="tmdb:9", title="Orbit")
    assert io.install(item, dict(tag="job", _file=1), None) == [path]


def test_download_api_validates_payloads_versions_and_magnet_identity(monkeypatch):
    qb = io.QB.__new__(io.QB)
    qb.url = URL + "/"
    qb.client = Mock()
    qb.client.post.return_value = httpx.Response(
        200, request=httpx.Request("POST", URL)
    )
    qb.client.get.return_value.raise_for_status.return_value.json.return_value = [True]
    with pytest.raises(ValueError):
        qb.tasks()
    qb.client.get.return_value.raise_for_status.return_value.text = "bad"
    with pytest.raises(ValueError):
        qb.status()
    qb.client.get.return_value.raise_for_status.return_value.text = "v5.2"
    qb.tasks = lambda: None
    with pytest.raises(ValueError):
        qb.status()
    monkeypatch.setattr(io, "fetch", Mock(side_effect=OSError))
    with pytest.raises(identity.Rejected):
        qb.source(URL)
    with pytest.raises(ValueError):
        qb.add(dict(url=URL, tag="job"), payload=b"bad")
    qb.client.get.return_value.raise_for_status.return_value.json.return_value = [
        dict(url=torrents.TRACKER)
    ]
    qb.ensure_tracker("a" * 40)
    qb.client.post.assert_not_called()
    monkeypatch.setattr(
        torrents,
        "convert",
        Mock(side_effect=[TORRENT, TORRENT.replace(b"12", b"13"), ValueError]),
    )
    for attached in (True, False, False):
        qb.add(dict(tag="job", url=MAGNET, aniBT=True))
        assert bool(qb.client.post.call_args.kwargs["files"]) == attached


@pytest.mark.parametrize(
    "raw", [b"1x:a", b"1", b"999:a", b"i-e", b"i5", b"z", b"dxe", b"ll1:ae", b"ll1:a"]
)
def test_rejects_malformed_torrent_structures(raw):
    with pytest.raises(identity.Rejected):
        identity.info_bytes(b"d4:info" + raw + b"e")
    assert not identity.magnet(MAGNET + "&xt=urn:btih:" + "b" * 40)


def test_tracker_backoff_and_magnet_conversion(monkeypatch):
    monkeypatch.setattr(torrents, "retry_at", 0)
    post = Mock(return_value=httpx.Response(429, headers={"Retry-After": "10"}))
    monkeypatch.setattr(httpx, "post", post)
    torrents.stats([dict(url=MAGNET)])
    torrents.stats([dict(url=torrents.torrent_url("rel_test"))])
    torrents.stats([dict(url=torrents.torrent_url("rel_test"))])
    post.assert_called_once()
    for invalid in ["x" * 8193, "magnet:?", "magnet:?xt=bad"]:
        with pytest.raises(ValueError):
            torrents.convert(invalid)

    @contextmanager
    def stream(*a, **k):
        yield httpx.Response(status, content=data)

    monkeypatch.setattr(httpx, "stream", stream)
    for status, data in [(202, b""), (500, b""), (200, b"bad"), (200, b"d" * 8388609)]:
        with pytest.raises(ValueError):
            torrents.convert(MAGNET)


def test_mikan_checks_subject_and_release_origin(monkeypatch):
    url = mikan.BASE + "/Download/1/" + "a" * 40 + ".torrent"

    def fetch(path):
        if "/Home/Search" in path:
            return b'href="/Home/Bangumi/1"'
        if path.endswith("/1"):
            return b'href="https://bgm.tv/subject/4"'
        if "/RSS/" in path:
            return b"feed"
        return b'href="/Home/Bangumi/1" title="Orbit"'

    monkeypatch.setattr(mikan, "fetch", fetch)
    monkeypatch.setattr(mikan, "time", lambda: 12345)
    monkeypatch.setattr(
        mikan,
        "parse",
        lambda data: [
            dict(title=t, url=u)
            for t, u in [("bad", URL), ("[A] Show", url), ("Orbit", url)]
        ],
    )
    try:
        assert not mikan.releases(show(bgm=5))
        assert mikan.lookup(4, "Moon", 0) == "1"
        rows = mikan.releases(show(bgm=4))
        assert len(rows) == 2 and rows[0]["group"] == "A"
    finally:
        for cache in (mikan.lookup, mikan.subject, mikan.current):
            cache.cache_clear()


def test_feed_validation_quality_and_rollbacks(tmp_path):
    url = "https://anibt.net/rss/anime.xml?groupId=2"
    assert model.all_groups(url) == url
    with pytest.raises(ValueError):
        model.Source(url="file:///a")
    with pytest.raises(ValueError):
        show(include=["["])
    with pytest.raises(ValueError):
        list(model.parse(b"<rss/>"))
    (item,) = model.parse(
        b"<rss><channel><item><title>Orbit</title><link>demo</link></item></channel></rss>"
    )
    assert item["ep"] == 0 and item["url"] == "demo"

    def reason(s=show(), old=None, **changes):
        row = {**item, "ep": 1, "url": MAGNET, **changes}
        return model.decide(s, row, 0, {1} if old else set(), set(), old)

    assert "待确认" in reason(ep=0)
    assert "缺少" in reason(url="")
    assert "超过" in reason(show(limit=1), size=2000000)
    old = dict(score=2160_000_000, url=MAGNET)
    assert "已达" in reason(show(ceiling=1080, upgrade=True), old)
    assert "升级" in reason(show(ceiling=0, upgrade=True), old)
    assert not model.inventory(tmp_path / "missing", 1)
    for data in [dict(year=1300), dict(skip=[-2])]:
        with pytest.raises(ValueError):
            Video(kind="movie", title="Test", ref="tmdb:1", **data)
    assert summary.progress("anime", {}, dict(progressLabel="自定义")) == "自定义"
    sub = show().model_dump()
    (row,) = summary.summaries(
        dict(jobs={}, shows={"k": sub}, status={"k": {"gaps": [2]}})
    )
    assert "2" in row["hint"]


def test_anime_inventory_ignores_non_episodes_duplicate_dirs_and_deleted_entries(
    tmp_path, monkeypatch
):
    root = tmp_path / "Orbit" / "Season 1"
    root.mkdir(parents=True)
    (root / "unrelated.mkv").write_bytes(b"data")
    assert not anime_library.inventory(root, show())
    seen = set()
    assert list(anime_library._files(root, seen))
    assert not list(anime_library._files(root, seen))
    with monkeypatch.context() as patch:
        patch.setattr(
            anime_library.os,
            "scandir",
            lambda fd: nullcontext(
                [
                    SimpleNamespace(
                        name="demo.mkv", stat=Mock(side_effect=FileNotFoundError)
                    )
                ]
            ),
        )
        assert not list(anime_library._files(root, set()))
    with monkeypatch.context() as patch:
        patch.setattr(anime_library.os, "open", Mock(side_effect=PermissionError))
        with pytest.raises(PermissionError):
            list(anime_library._files(root, set()))
