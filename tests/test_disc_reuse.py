"""Use only synthetic Archive metadata, downloader state and isolated receipts."""

import time
from types import SimpleNamespace

import pytest
from test_archive_identity import SERIES, SHA1, dvd

from subscriptions import io, recovery, transfers
from subscriptions.engine import Engine
from subscriptions.video import archive, catalogue, library, resources, service
from subscriptions.video.state import public_state

DISC = dict(sha1=SHA1, size=8555)


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setenv("VIDEO_INTERNET_ARCHIVE", "1")
    monkeypatch.setenv("VIDEO_DVD_EPISODES", "1")
    monkeypatch.delenv("PREVIEW", raising=False)
    monkeypatch.setattr(io, "guard", lambda *_: None)
    monkeypatch.setattr(io, "disc_issue", lambda *_: "")
    monkeypatch.setattr(library, "inventory", lambda *_: {})
    monkeypatch.setattr(catalogue, "season_info", lambda *_: (0, [1, 2, 3, 5, 6]))
    monkeypatch.setattr(resources, "_indexed", lambda *_: ([], []))
    monkeypatch.setattr(
        archive.transport, "query", lambda _: [dict(dvd()["metadata"], year=2009)]
    )
    monkeypatch.setattr(archive.transport, "metadata", lambda _: dvd())
    engine = Engine(tmp_path / "isolated.json")
    engine.state["live"] = True
    engine.state["shows"]["k"] = SERIES.model_dump()
    return engine


def test_disc_targets_only_aired_gaps_without_persisting_exclusions(queue, monkeypatch):
    show = SERIES.model_copy(update=dict(total=0, skip=[2]))
    indexed = dict(title=show.target(5), url="fixture", seeders=1)
    monkeypatch.setattr(resources, "_indexed", lambda *_: ([indexed], []))
    monkeypatch.setattr(library, "inventory", lambda *_: {1: []})
    scan = service.Scan()
    result = service.review(show, {}, {}, {3}, scan)
    assert set(result.picks) == {5, 6}
    assert result.picks[6]["_disc"]
    assert show.skip == [2] and show.total == 0
    again = service.review(show, {}, {"3": {}}, set(), scan)
    assert set(again.picks) == {5, 6}
    assert set(service.review(show, {}, {"3": {}, "6": {}}, set(), scan).picks) == {5}
    assert queue.review_video("k", SERIES, scan).picks[2]["_disc"]


@pytest.mark.parametrize("legacy", [False, True])
def test_new_and_legacy_receipts_allow_only_a_different_disc_after_restart(
    queue, monkeypatch, legacy
):
    queue.state["history"]["k"] = {"1": dict(url="original")}
    if legacy:
        queue.state["jobs"]["done"] = dict(
            state="完成", tag="done", key="k", n=1, _disc=True, _file=DISC
        )
    else:
        queue.state["history"]["k"]["1"]["disc"] = DISC
    queue.save()
    restored = Engine(queue.file)
    assert SHA1 not in repr(public_state(restored.state))
    assert not restored.review_video("k", SERIES, service.Scan()).picks
    assert restored.review_video("other", SERIES, service.Scan()).picks[1]["_disc"]

    def alternatives(show):
        first = archive._item(show, dvd())
        second = dict(first, url=archive.transport.link("other"))
        second["_file"] = dict(first["_file"], sha1="b" * 40)
        return [first, second], []

    monkeypatch.setattr(archive, "releases", alternatives)
    result = restored.review_video("k", SERIES, service.Scan())
    assert result.picks[2]["url"] == archive.transport.link("other")


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("state", ["完成", "等待入库", "下载中"])
def test_reservation_rechecks_retained_discs_before_any_submit(queue, state, remote):
    picks = queue.review_video("k", SERIES, service.Scan()).picks
    previous = dict(
        picks[1], key="k", n=2, state=state, tag="prior", url="other", hash="c" * 40
    )
    queue.state["jobs"]["prior"] = previous
    assert not queue.review_video("k", SERIES, service.Scan()).picks
    if remote:
        queue.downloads.add(previous["hash"])
    qb = SimpleNamespace(source=lambda _: pytest.fail("disc was requested twice"))
    assert queue.submit("k", SERIES, qb, 5, picks, set()) == 5
    assert list(queue.state["jobs"]) == ["prior"]
    assert transfers.reserve(queue, "other", SERIES, 1, picks[1], set())


def test_pending_handoff_and_receipts_appearing_after_review_block_same_disc(queue):
    pick = queue.review_video("k", SERIES, service.Scan()).picks[1]
    queue.state["jobs"]["old"] = dict(
        key="k",
        n=3,
        state="下载中",
        _swap={"next": dict(pick, state="提交中", n=3)},
    )
    assert not transfers.reserve(queue, "k", SERIES, 1, pick, set())
    queue.state["jobs"].clear()
    queue.state["history"]["k"] = {"3": dict(disc=DISC)}
    assert not transfers.reserve(queue, "k", SERIES, 1, pick, set())
    queue.state["history"]["k"] = {"1": dict(url="other")}
    assert not transfers.reserve(queue, "k", SERIES, 1, pick, set())
    assert not queue.state["jobs"]


@pytest.mark.parametrize(
    "change,eligible",
    [
        ({}, True),
        (dict(progress=1), False),
        (dict(_unusable=True), False),
        (dict(state="完成"), False),
    ],
)
def test_recovery_permits_a_different_swarm_only_for_an_unfinished_disc(
    queue, monkeypatch, change, eligible
):
    other = dict(
        key="k",
        n=3,
        state="stalledDL",
        tag="old",
        url="old",
        hash="b" * 40,
        _disc=True,
        _file=DISC,
    )
    other.update(change)
    queue.state["jobs"]["old"] = other
    calls = []

    def source(url):
        calls.append(url)
        return b"mock", "d" * 40

    monkeypatch.setattr(io.QB, "source", source)
    tasks = transfers.Tasks([])
    candidate = recovery.candidate(queue, other, SERIES, tasks)
    if eligible:
        row, digest, _ = candidate
        assert row["n"] == 3 and digest == "d" * 40
        assert calls == [row["url"]]
        tasks.hashes.add(digest)
        assert recovery.candidate(queue, other, SERIES, tasks) is None
    else:
        assert candidate is None and not calls


@pytest.mark.parametrize("number", [1, 2, 4])
def test_handoff_never_offers_an_owned_skipped_or_unaired_episode(queue, number):
    show = SERIES.model_copy(update=dict(skip=[2]))
    queue.state["history"]["k"] = {"1": {}}
    scan = service.Scan(releases=resources.recovery_cache(number))
    assert not queue.review_video("k", show, scan, replacing=number).rows


def test_local_episode_receipts_do_not_count_as_transfer_submissions():
    parent = dict(state="完成", at=time.time())
    jobs = {"parent": parent}
    for n in range(1, 6):
        jobs[str(n)] = dict(parent, _parentTag="parent")
    assert recovery.capacity({"jobs": jobs}) == 4
