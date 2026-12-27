"""Offline regression of selection, reattachment and the final delivery boundary."""

import hashlib
from types import SimpleNamespace

import pytest
from test_recovery import HASHES, Fixture

from subscriptions import io, monitor, torrent_identity
from subscriptions.video import archive, delivery, resources, selection
from subscriptions.video.archive import episode, intake, mirrors, transport
from subscriptions.video.model import Video

ROOT = "open-example"
URL = transport.link(ROOT)
NAME = ROOT + "/Demo Beacon.mp4"
SHA = hashlib.sha1(b"media", usedforsecurity=False).hexdigest()


def fixture_job():
    return dict(
        _file=dict(path=NAME, size=5, sha1=SHA),
        kind="movie",
        url=URL,
        n=1,
        _expected=HASHES[0],
        hash=HASHES[0],
        title="Demo Beacon (2026) · Internet Archive · 480p",
        at=0,
    )


@pytest.fixture
def closed(tmp_path, monkeypatch):
    box = Fixture(tmp_path, monkeypatch)
    job = box.submit()
    job.update(fixture_job(), _selecting=True)
    job.pop("hash")
    box.remote[box.old].update(state="stoppedDL", progress=0, downloaded=0, completed=0)
    monkeypatch.setattr(monitor, "time", SimpleNamespace(time=lambda: box.now))
    try:
        yield box
    finally:
        box.qb.client.close()


def test_lost_start_reply_survives_restart_without_restarting_twice(
    closed, monkeypatch
):
    monkeypatch.setattr(selection, "prepare", lambda *a: True)
    closed.fail = "lostStart"
    closed.sync()
    assert closed.active()[0]["_starting"] == closed.now
    closed.restart()
    closed.sync(30)
    assert "_starting" not in closed.active()[0]
    assert closed.active()[0]["state"] == "downloading"
    assert closed.control == [("start", HASHES[0])]


@pytest.mark.parametrize("bad_listing", [True, False])
def test_failed_selection_is_bounded_and_old_download_stays_stopped(
    closed, monkeypatch, bad_listing
):
    def select_file(*_):
        if bad_listing:
            raise ValueError("不一致")
        return False

    monkeypatch.setattr(selection, "prepare", select_file)
    closed.sync()
    if not bad_listing:
        closed.sync(179)
        assert closed.control == []
        closed.restart()
        closed.sync(1)
    old = closed.worker.state["jobs"][closed.old]
    assert old["_selectionFailed"] and not old.get("_uncertain")
    closed.sync(30)
    assert closed.remote[closed.old]["state"] == "stoppedDL"
    assert closed.control == [("start", HASHES[1])]
    assert old["state"] == "取消"


def test_one_healthy_index_episode_does_not_hide_another_missing_episode(monkeypatch):
    show = Video(
        kind="series", title="Demo", ref="tvmaze:42", year=2026, season=1, total=2
    )
    row = dict(title="Demo S01E01", url="magnet:?xt=urn:btih:" + HASHES[0], seeders=7)
    monkeypatch.setattr(resources, "_indexed", lambda *_: ([row], []))
    monkeypatch.setenv("VIDEO_INTERNET_ARCHIVE", "1")

    def extra(selected):
        assert selected.skip == [1]
        return [dict(title="Demo S01E02", url=URL)], []

    monkeypatch.setattr(archive, "releases", extra)
    rows, errors = resources.releases(show, {})
    assert not errors and [r["title"] for r in rows] == ["Demo S01E01", "Demo S01E02"]
    assert not show.skip


def test_verified_archive_alias_has_identical_bytes_and_is_exclusive(tmp_path):
    job = fixture_job()
    show = Video(title="Demo Beacon", year=2026, kind="movie", ref="tmdb:26")
    stage = tmp_path.resolve() / "stage"
    source = stage / NAME
    source.parent.mkdir(parents=True)
    source.write_bytes(b"media")
    with intake.selected(stage, [source], job, show, None) as alias:
        assert alias.name == "Demo Beacon (2026) [tmdbid=26].mp4" and alias.samefile(
            source
        )
    assert not alias.exists() and source.read_bytes() == b"media"
    source.write_bytes(b"wrong")
    with (
        pytest.raises(delivery.UnusableRelease),
        intake.selected(stage, [source], job, show, None),
    ):
        pytest.fail("checksum mismatch reached publication")
    job["hash"] = HASHES[1]
    with (
        pytest.raises(ValueError, match="不符"),
        intake.selected(stage, [source], job, show, None),
    ):
        pytest.fail("foreign task reached publication")


def test_card_requires_one_specific_non_ambiguous_title_and_number():
    refs = episode._references(
        {1: "新的旅程", 2: "寻找方向", 3: "夜色降临", 4: "夜色降临", 5: "第五集"}
    )
    assert refs == {"新的旅程": 1, "寻找方向": 2}
    assert episode._read_card("第 一 集 新的旅程", refs) == (1, True)
    assert episode._read_card("尋找方向", refs) == (2, False)
    for text in (
        "第一集",
        "夜色降临",
        "第二集 新的旅程",
        "新的旅程 寻找方向",
        "第五集",
    ):
        assert episode._read_card(text, refs) is None


def test_uses_only_original_info_and_current_https_archive_hosts(monkeypatch):
    raw = b"d8:announce8:internal4:infod4:name4:testee"
    record = dict(
        name=ROOT + "_archive.torrent",
        format="Archive BitTorrent",
        sha1=hashlib.sha1(raw, usedforsecurity=False).hexdigest(),
        size=str(len(raw)),
    )
    data = dict(
        files=[record],
        dir="/1/items/" + ROOT,
        d1="dn600000.us.archive.org",
        d2="dn600000.us.archive.org.external.invalid",
        server="127.0.0.1",
    )
    monkeypatch.setattr(transport, "metadata", lambda key: data)

    def get(url, **kwargs):
        assert (
            url
            == "https://dn600000.us.archive.org/1/items/"
            + ROOT
            + "/"
            + ROOT
            + "_archive.torrent"
        )
        return raw

    monkeypatch.setattr(io, "fetch", get)
    payload, digest = io.QB.source(URL)
    assert (
        b"internal" not in payload
        and b"https://dn600000.us.archive.org/1/items/" in payload
    )
    assert torrent_identity.torrent(raw) == digest == torrent_identity.torrent(payload)
    record["size"] = "99"
    with pytest.raises(torrent_identity.Rejected):
        io.QB.source(URL)


@pytest.mark.parametrize(
    "url",
    [
        URL + "?name=123",
        URL + "#abc",
        URL.replace("open-example/", "other/"),
        URL.replace("archive.org", "archive.org@example.invalid"),
        URL.replace(ROOT, ".."),
    ],
)
def test_only_canonical_archive_urls_are_recognized(url):
    assert not transport.identifier(url)


def test_only_supplements_slow_progress_without_intercepting_idle_recovery():
    job = fixture_job()
    task = dict(state="downloading", dlspeed=131072, completed=12000, amount_left=10**9)
    assert mirrors.due(job, task)
    for changed in (
        dict(dlspeed=0),
        dict(dlspeed=2**20),
        dict(completed=0),
        dict(state="stoppedDL"),
        dict(amount_left=5000),
    ):
        assert not mirrors.due(job, dict(task, **changed))
    assert not mirrors.due(dict(job, _mirrorChecked=True), task)
    assert not mirrors.due(dict(job, kind="av"), task)
    assert not mirrors.due(dict(job, url="https://example.invalid/thing"), task)


def test_directory_redirect_cannot_change_the_host_family_or_file():
    base = "https://dn600001.ca.archive.org/2/items/"
    link = base + ROOT + "/Demo%20Beacon.mp4"
    assert mirrors._base(link, NAME) == base
    for bad in (
        link.replace("https", "http"),
        link.replace(".org", ".org.attacker.org"),
        link + "#fragment",
        link + "?passkey=secret",
        link.replace("Demo", "Else"),
        link.replace("/items/", "/logs/"),
    ):
        assert mirrors._base(bad, NAME) is None
