"""Exercise the API, persisted baselines, scheduler and competing user actions."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from subscriptions import app
from subscriptions import engine as engine_module
from subscriptions.engine import Engine
from subscriptions.people import private, public

DIRECTOR = dict(kind="movie", role="director", ref="tmdb:75", name="海星")
ACTOR = dict(DIRECTOR, role="actor")
SERIES = dict(ACTOR, kind="series")
ACTRESS = dict(kind="av", role="actress", ref="javdb:Private1", name="私密名字")
MOVIE = dict(kind="movie", title="回航", year=2024, ref="tmdb:23")
NEW = dict(MOVIE, title="长桥", year=2025, ref="tmdb:28")
FIRST = dict(MOVIE, kind="series", season=1)
SECOND = dict(FIRST, season=2)
CODE = dict(kind="av", title="DEMO-103", ref="av:DEMO-103")
NEXT = dict(kind="av", title="DEMO-104", ref="av:DEMO-104")


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.delenv("AV_LIBRARY", raising=False)
    monkeypatch.delenv("QB_URL", raising=False)
    monkeypatch.setenv("PREVIEW", "1")
    monkeypatch.setenv("AV_PREVIEW", "1")
    monkeypatch.setattr(app, "PREVIEW", True)
    instance = Engine(tmp_path / "rules.json")
    monkeypatch.setattr(app, "engine", instance)
    monkeypatch.setattr(app, "st", instance.state)
    works = {"movie": [MOVIE], "series": [FIRST], "av": [CODE]}
    calls = []

    def credits(kind, role, ref):
        calls.append((kind, role, ref))
        return works[kind]

    monkeypatch.setattr(public, "credits", credits)
    monkeypatch.setattr(private, "credits", credits)
    return SimpleNamespace(engine=instance, works=works, calls=calls)


def people(op, **body):
    return app.command("people", dict(op=op, **body))


def state(compact=True):
    return json.loads(app.command("state", {"compact": compact}).body)


def follow(person):
    assert people("follow", **person) == {"ok": True}
    return state()["people"][-1]["key"]


def test_preview_is_baseline_and_manual_or_overlapping_rules_do_not_duplicate(service):
    assert state()["people"] == []
    (one,) = people("works", **DIRECTOR)
    assert (one["source"], one["season"], one["day"], one["total"], one["bgm"]) == (
        "TMDB",
        1,
        0,
        1,
        0,
    )
    director = follow(DIRECTOR)
    assert service.calls == [("movie", "director", "tmdb:75")]
    actor = follow(ACTOR)
    assert not state()["shows"]
    app.command("save", {"show": one})
    with pytest.raises(ValueError, match="已订阅"):
        follow(dict(ACTOR, name="另一译名"))
    service.works["movie"] += [NEW, NEW, dict(NEW, ref="wikidata:Q21")]
    people("refresh", key=director)
    shows = state()["shows"]
    assert [s["title"] for s in shows.values()] == ["回航", "长桥"]
    key = next(reversed(shows))
    app.command("toggle", {"keys": [key], "enabled": False})
    people("refresh", key=actor)
    assert not state()["shows"][key]["enabled"]
    assert [x["added"] for x in state()["people"]] == [1, 0]
    app.command("delete", {"key": key})
    for uid in [director, actor]:
        people("refresh", key=uid)
        people("unfollow", key=uid)
    assert not state()["people"]
    assert list(state()["shows"].values()) == [one]


def test_reloaded_rules_add_only_new_seasons_and_skip_user_removals(service):
    key = follow(SERIES)
    service.works["series"] += [SECOND, dict(FIRST, season=3)]
    app.command("save", {"show": SECOND})
    app.command("delete", {"key": next(iter(state()["shows"]))})
    engine = Engine(service.engine.file)
    engine.people.command(dict(op="refresh", key=key))
    engine.people.command(dict(op="refresh", key=key))
    reloaded = Engine(engine.file)
    (result,) = reloaded.state["shows"].values()
    assert (result["kind"], result["ref"], result["season"]) == ("series", "tmdb:23", 3)
    assert reloaded.state["people"][key]["added"] == 1
    assert not reloaded.state["jobs"]


def test_scheduler_obeys_live_interval_toggle_and_uses_normal_work_path(
    service, monkeypatch
):
    key = follow(DIRECTOR)
    engine = service.engine
    service.works["movie"].append(NEW)
    engine.state["people"][key]["at"] = 0
    engine.cycle()
    assert not state()["shows"]
    people("toggle", key=key, enabled=False)
    with pytest.raises(ValueError, match="暂停"):
        people("refresh", key=key)
    monkeypatch.setattr(engine_module, "guard", lambda: None)
    qb = SimpleNamespace(tasks=lambda: [], client=SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(engine_module, "QB", lambda: qb)
    monkeypatch.setattr(engine.personal, "sync", lambda **kwargs: None)
    scanned = []

    def scan(uid, qb, remaining, scan):
        scanned.append(engine.state["shows"][uid]["ref"])
        return remaining

    monkeypatch.setattr(engine, "scan", scan)
    # The initial rules were created in a preview. Only the mocked live
    # scheduler should reach the downloader and scan below.
    monkeypatch.setenv("PREVIEW", "0")
    monkeypatch.setattr(app, "PREVIEW", False)
    engine.state["live"] = True
    engine.cycle()
    assert not scanned
    people("toggle", key=key, enabled=True)
    engine.cycle()
    assert scanned == [NEW["ref"]]
    assert len(service.calls) == 2
    engine.cycle()
    assert len(service.calls) == 2
    monkeypatch.setattr(app, "PREVIEW", False)
    app.command("refresh", {})
    engine.cycle()
    assert len(service.calls) == 3
    assert len(state()["shows"]) == 1


@pytest.mark.parametrize("action", ["pause", "unfollow", "stop-scheduler"])
def test_slow_credit_lookup_cannot_resurrect_or_block_rules(
    service, monkeypatch, action
):
    key = follow(ACTOR)
    started, release = Event(), Event()

    def blocked(*args):
        started.set()
        assert release.wait(5)
        return [MOVIE, NEW]

    monkeypatch.setattr(public, "credits", blocked)
    service.engine.state["live"] = True
    with ThreadPoolExecutor(2) as workers:
        check = workers.submit(service.engine.people.refresh, key, automatic=True)
        try:
            assert started.wait(3)
            if action == "pause":
                for enabled in (False, True):
                    workers.submit(people, "toggle", key=key, enabled=enabled).result(2)
            elif action == "unfollow":
                workers.submit(people, "unfollow", key=key).result(2)
            else:
                monkeypatch.setattr(app, "PREVIEW", False)
                workers.submit(app.command, "pause", {}).result(2)
            assert not workers.submit(state).result(2)["shows"]
        finally:
            release.set()
        check.result(2)
    assert not state()["shows"]
    assert len(state()["people"]) == (0 if action == "unfollow" else 1)


def test_privacy_gate_redacts_disabled_rules_and_isolates_search_and_failures(
    service, monkeypatch
):
    monkeypatch.setattr(public, "search", lambda *args: pytest.fail("private query"))
    monkeypatch.setattr(
        private, "search", lambda k, r, q: [dict(ref=ACTRESS["ref"], name=q, hint="")]
    )
    assert (
        people("search", kind="av", role="actress", q=ACTRESS["name"])[0]["ref"]
        == ACTRESS["ref"]
    )
    key = follow(ACTRESS)
    service.works["av"].append(
        dict(NEXT, image="https://example.org/other.png", notify=True)
    )
    people("refresh", key=key)
    (item,) = state()["shows"].values()
    assert not item["image"] and not item["notify"]
    assert not app.st["events"] and not app.st["outbox"]

    def bad(*args):
        raise ValueError("https://example.org/SECRET")

    monkeypatch.setattr(private, "credits", bad)
    people("refresh", key=key)
    for compact in (True, False):
        snapshot = state(compact)
        assert snapshot["people"][0]["error"] and "SECRET" not in str(snapshot)
        assert CODE["title"] not in str(snapshot)
    monkeypatch.delenv("AV_PREVIEW")
    for compact in (True, False):
        snapshot = state(compact)
        assert snapshot["people"] == [] and not snapshot["shows"]
        for private_data in (
            ACTRESS["name"],
            ACTRESS["ref"],
            CODE["title"],
            NEXT["title"],
        ):
            assert private_data not in str(snapshot)
    for op in ("search", "works", "follow", "toggle", "unfollow", "refresh"):
        with pytest.raises(ValueError):
            people(op, **ACTRESS, q="不可见", key=key, enabled=True)
    assert key in app.st["people"]


def test_unavailable_or_malformed_credits_never_create_or_advance_baseline(service):
    service.works["movie"].clear()
    with pytest.raises(ValueError, match="暂无"):
        follow(ACTOR)
    assert not state()["people"]
    service.works["movie"].append(MOVIE)
    key = follow(ACTOR)
    for invalid in [FIRST, dict(NEW, ref="invalid")]:
        service.works["movie"] = [NEW, invalid]
        people("refresh", key=key)
        assert state()["people"][0]["error"] and not state()["shows"]
    service.works["movie"] = [NEW]
    people("refresh", key=key)
    assert len(state()["shows"]) == 1 and not state()["people"][0]["error"]


def test_private_baseline_and_cancellations_do_not_retain_plaintext_codes(service):
    people("works", **ACTRESS)
    assert CODE["title"] not in str(service.engine.people.previews)
    key = follow(ACTRESS)
    service.works["av"].append(NEXT)
    people("refresh", key=key)
    app.command("delete", {"key": next(iter(state()["shows"]))})
    for code in (CODE, NEXT):
        assert code["title"] not in service.engine.file.read_text()
    people("refresh", key=key)
    assert not state()["shows"]


def test_solo_rule_waits_for_metadata_and_rechecks_cancellations(service):
    people("follow", **ACTRESS, creditFilter="solo")
    key = state()["people"][0]["key"]
    app.st["live"] = True
    third = dict(NEXT, title="DEMO-105", ref="av:DEMO-105")
    service.works["av"] += [dict(NEXT, releaseDate="2099-01-05"), third]
    people("refresh", key=key)
    pending = service.engine.people.candidates()
    assert len(pending) == 2 and not state()["shows"]
    assert "_credits" not in state(False)
    assert state()["people"][0]["creditFilter"] == "solo"
    for work in pending:
        service.engine.people.resolve(
            dict(work, solo=work["ref"] == NEXT["ref"], date="2099-01-01")
        )
    assert [s["title"] for s in state()["shows"].values()] == [NEXT["title"]]
    assert state()["items"][0]["status"] == "待发行"
    uid = next(iter(state()["shows"]))
    service.engine.people.resolve(dict(key=uid, ref=NEXT["ref"], date="2099-01-01"))
    assert state()["shows"][uid]["releaseDate"] == "2099-01-05"
    app.command("delete", {"key": next(iter(state()["shows"]))})
    people("refresh", key=key)
    assert not service.engine.people.candidates() and not state()["shows"]


def test_all_credits_rule_includes_compilations_but_ignores_paused_results(service):
    people("follow", **ACTRESS, creditFilter="all")
    key = state()["people"][0]["key"]
    app.st["live"] = True
    service.works["av"].append(NEXT)
    people("refresh", key=key)
    (work,) = service.engine.people.candidates()
    result = dict(work, solo=False, date="2021-02-05")
    people("toggle", key=key, enabled=False)
    service.engine.people.resolve(result)
    assert not state()["shows"]
    people("toggle", key=key, enabled=True)
    people("refresh", key=key)
    service.engine.people.resolve(result)
    assert state()["people"][0]["added"] == 1


@pytest.mark.parametrize("overlap", [True, False])
def test_expand_old_profile_without_subscribing_to_history(service, overlap):
    key = follow(ACTRESS)
    rule = app.st["people"][key]
    rule.pop("_fullCredits")
    history = [dict(CODE, title=f"ZZZ-{i}", ref=f"av:ZZZ-{i}") for i in range(100, 207)]
    service.works["av"] = ([NEXT, CODE] if overlap else []) + history
    people("refresh", key=key)
    assert [s["title"] for s in state()["shows"].values()] == (
        [NEXT["title"]] if overlap else []
    )
    assert "_fullCredits" not in state()["people"][0]
    assert len(people("works", **ACTRESS)) == len(service.works["av"])
    service.works["av"].append(dict(CODE, title="ZZZ-207", ref="av:ZZZ-207"))
    people("refresh", key=key)
    assert state()["people"][0]["added"] == 1 + int(overlap)


@pytest.mark.parametrize("flag", [None, False, "true", 1, True])
def test_fc2_preview_and_automatic_credits_need_explicit_opt_in(service, flag):
    old = dict(CODE, title="FC2-PPV-1234567", ref="av:FC2-PPV-1234567")
    new = dict(CODE, title="FC2-PPV-1234568", ref="av:FC2-PPV-1234568")
    service.works["av"].append(old)
    option = {} if flag is None else {"includeFC2": flag}
    rows = people("works", **ACTRESS, **option)
    assert [x["ref"] for x in rows] == [CODE["ref"]] + (
        [old["ref"]] if flag is True else []
    )
    people("works", **ACTRESS, includeFC2=flag is not True)
    people("follow", **ACTRESS, creditFilter="all", **option)
    rule = state()["people"][0]
    key = rule["key"]
    assert rule["includeFC2"] is (flag is True)
    assert Engine(service.engine.file).state["people"][key]["includeFC2"] is (
        flag is True
    )
    app.st["live"] = True
    service.works["av"].extend([NEXT, new])
    people("refresh", key=key)
    pending = service.engine.people.candidates()
    for work in pending:
        service.engine.people.resolve(dict(work, solo=False, date="2099-01-01"))
    expected = {NEXT["ref"], new["ref"]} if flag is True else {NEXT["ref"]}
    assert {s["ref"] for s in state()["shows"].values()} == expected


def test_existing_person_rule_excludes_fc2_without_changing_individual_saves(service):
    key = follow(ACTRESS)
    app.st["people"][key].pop("includeFC2")
    fc2 = dict(CODE, title="FC2-PPV-1234567", ref="av:FC2-PPV-1234567")
    service.works["av"] += [fc2, NEXT]
    people("refresh", key=key)
    assert [x["ref"] for x in state()["shows"].values()] == [NEXT["ref"]]
    app.command("save", {"show": fc2})
    assert len(state()["shows"]) == 2
