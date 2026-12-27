"""A secondary RSS may publish an episode after its first download began."""

from types import SimpleNamespace

import pytest
from test_recovery import FEED, HASHES, Fixture, release

from subscriptions import model

SECONDARY_FEED = "https://alternate.invalid/rss"


@pytest.fixture
def box(tmp_path, monkeypatch):
    fixture = Fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(model, "time", SimpleNamespace(time=lambda: fixture.now))
    try:
        fixture.submit("anime")
        fixture.show.feeds.append(model.Source(url=SECONDARY_FEED))
        fixture.show.wait = 1
        fixture.worker.state["shows"]["k"] = fixture.show.model_dump()
        yield fixture
    finally:
        fixture.qb.client.close()


def cache(box, *other):
    box.worker.cache[FEED] = box.now, box.rows[:1]
    box.worker.cache[SECONDARY_FEED] = box.now, list(other)


def test_late_backup_waits_one_hour_across_rescans_and_restart(box):
    cache(box)
    box.sync()
    box.sync(10)
    assert not box.worker.state["seen"].get("k")
    cache(box, box.rows[1])
    box.worker.scan("k", box.qb, 5)
    assert not box.worker.state["seen"]["k"]  # Already downloading.
    box.sync(10)
    first = box.now
    box.restart()
    assert box.worker.state["seen"]["k"] == {"1": first}
    for _ in range(59):
        cache(box, box.rows[1])
        box.sync(60)
    box.worker.scan("k", box.qb, 5)
    assert box.worker.state["seen"]["k"] == {"1": first}
    assert len(box.adds) == 1 and not box.control
    box.sync(60)
    assert box.now - first == 3600
    assert box.control == [("stop", HASHES[0]), ("start", HASHES[1])]
    assert len(box.adds) == 2 and box.active()[0]["hash"] == HASHES[1]


def test_only_eligible_replacement_target_starts_a_timer(box):
    other = dict(release("anime", 2), ep=2)
    excluded = dict(box.rows[1], title="Episode - 01 720p")
    cache(box, excluded, other)
    box.sync()
    box.sync(10)
    assert not box.worker.state["seen"].get("k")
    cache(box, box.rows[1], other)
    box.sync(10)
    assert box.worker.state["seen"]["k"] == {"1": box.now}
    assert len(box.adds) == 1 and not box.control


def test_a_wait_started_by_an_earlier_scan_keeps_its_deadline(box):
    cache(box, box.rows[1])
    first = box.now - 3590
    box.worker.state["seen"]["k"] = {"1": first}
    box.sync()
    box.sync(10)
    assert box.worker.state["seen"]["k"] == {"1": first}
    assert box.control == [("stop", HASHES[0]), ("start", HASHES[1])]


def test_ordinary_evaluation_only_returns_proposed_timers(box):
    cache(box, dict(release("anime", 2), ep=2))
    *_, proposed = box.worker.evaluate("k", box.show)
    assert proposed == {"2": box.now}
    assert not box.worker.state["seen"].get("k")


@pytest.mark.parametrize(
    "change", ["preview", "paused", "edited", "canceled", "manual"]
)
def test_obsolete_recovery_checks_cannot_start_or_replace_a_wait(
    box, change, monkeypatch
):
    cache(box, box.rows[1])
    state = box.worker.state
    state["seen"]["k"] = {"2": box.now - 100}
    if change == "preview":
        monkeypatch.setenv("PREVIEW", "1")
    elif change == "paused":
        state["live"] = False
    elif change == "edited":
        state["shows"]["k"]["wait"] = 2
    elif change == "canceled":
        state["jobs"][box.old]["state"] = "取消"
    else:
        state["jobs"][box.old]["_manual"] = True
    box.worker.evaluate("k", box.show, replacing=1)
    assert state["seen"]["k"] == {"2": box.now - 100}
