"""Only a matching published receipt may be correlated with a catalog item."""

import pytest

from subscriptions.people.rules import follow
from subscriptions.video.state import public_state


@pytest.fixture()
def state(monkeypatch):
    monkeypatch.setenv("AV_LIBRARY", "/media/.private-video")
    return dict(
        live=True,
        interval=20,
        events=[],
        seen={},
        shows={"a": {"kind": "av"}},
        status={},
        history={
            "a": {
                "1": dict(
                    device=3,
                    identity=[18, 300, 1710000000000000002],
                    path="/private",
                    url="internal",
                )
            }
        },
        jobs={
            "release": dict(
                state="完成",
                kind="av",
                key="a",
                n=1,
                tag="release",
                path="/private",
                url="internal",
            )
        },
    )


@pytest.mark.parametrize("compact", [True, False])
def test_internal_receipts_are_opt_in_and_never_include_paths_or_urls(state, compact):
    state["_deliveries"] = {"stale": [9, 9, 9, 9]}
    assert "_deliveries" not in public_state(state, compact=compact)
    response = public_state(state, compact=compact, readiness=True)
    assert response["_deliveries"] == {"release": [3, 18, 300, 1710000000000000002]}
    assert "path" not in response["jobs"]["release"]
    assert "url" not in response["jobs"]["release"]


@pytest.mark.parametrize(
    "changed",
    [
        dict(device=None),
        dict(path="other"),
        dict(url="other"),
        dict(identity=[1]),
        dict(identity=[False, 300, 1]),
    ],
)
def test_legacy_or_mismatched_receipts_are_ignored(state, changed):
    state["history"]["a"]["1"].update(changed)
    assert not public_state(state, readiness=True)["_deliveries"]


def test_hidden_and_unfinished_jobs_are_excluded(state, monkeypatch):
    state["jobs"]["release"]["state"] = "downloading"
    assert not public_state(state, readiness=True)["_deliveries"]
    state["jobs"]["release"]["state"] = "完成"
    monkeypatch.delenv("AV_LIBRARY")
    assert not public_state(state, readiness=True)["_deliveries"]


def test_compact_episode_keeps_the_number_for_catalog_verification(state):
    state["shows"]["a"]["kind"] = "series"
    state["jobs"]["release"].update(kind="series", n=1)
    assert public_state(state, compact=True)["jobs"]["release"]["n"] == 1


@pytest.mark.parametrize("compact", [True, False])
@pytest.mark.parametrize("kind", ["anime", "movie", "series", "av"])
def test_job_recovery_checkpoints_are_never_public(state, kind, compact):
    state["shows"]["a"]["kind"] = kind
    job = state["jobs"]["release"]
    job.update(
        _watch={"hash": "old hash"},
        _swap={"next": {"url": "private source"}},
        _tried=["prior candidates"],
        _deliveryRetries=1,
        hash="current hash",
    )
    if kind == "anime":  # Legacy anime jobs have no kind.
        job.pop("kind")
    else:
        job["kind"] = kind
    result = public_state(state, compact=compact, readiness=True)
    visible = result["jobs"]["release"]
    assert not any(k.startswith("_") for k in visible)
    assert visible["state"] == "完成"
    if compact or kind != "anime":
        assert "url" not in visible and "hash" not in visible
    else:
        assert visible["url"] == "internal" and visible["hash"] == "current hash"
    assert job["_swap"]["next"]["url"] == "private source"


@pytest.mark.parametrize("compact", [True, False])
def test_legacy_private_job_inherits_visibility_from_its_subscription(
    state, monkeypatch, compact
):
    job = state["jobs"]["release"]
    job.pop("kind")
    job.update(title="raw release", hash="private identifier")
    result = public_state(state, compact=compact, readiness=True)
    assert result["jobs"]["release"]["title"] == "私密视频"
    assert "path" not in result["jobs"]["release"]
    assert "private identifier" not in str(result)
    assert not result["_deliveries"]
    monkeypatch.delenv("AV_LIBRARY")
    assert not public_state(state, compact=compact)["jobs"]


@pytest.mark.parametrize("compact", [True, False])
def test_person_rules_and_receipts_share_the_same_visibility(
    state, monkeypatch, compact
):
    monkeypatch.setenv("AV_SOURCE", "torrents-csv")
    rules = state["people"] = {}
    follow(rules, ("movie", "actor", "wikidata:Q7"), "示例演员", set(), 1)
    follow(rules, ("av", "actress", "javdb:demo"), "私密示例", {"hidden-marker"}, 1)
    result = public_state(state, compact=compact, readiness=True)
    assert [p["kind"] for p in result["people"]] == ["movie", "av"]
    assert all("seen" not in p for p in result["people"])
    assert result["shows"]["a"]["source"] == "Torrents.csv"
    assert result["_deliveries"] == {"release": [3, 18, 300, 1710000000000000002]}

    monkeypatch.delenv("AV_LIBRARY")
    hidden = public_state(state, compact=compact, readiness=True)
    assert [p["kind"] for p in hidden["people"]] == ["movie"]
    assert not hidden["shows"] and not hidden["jobs"] and not hidden["_deliveries"]
    assert "私密示例" not in str(hidden)
    assert len(state["people"]) == 2
