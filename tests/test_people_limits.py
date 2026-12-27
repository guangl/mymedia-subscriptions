"""Identity, privacy and concurrent rule updates with synthetic catalogue records."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_people_service import ACTRESS, CODE, DIRECTOR, NEXT
from test_people_service import service as service

from subscriptions.people import private, public
from subscriptions.video import library
from subscriptions.video.av import candidates, identity, pages, sources


def test_preview_bounds_filters_and_permission_revocation(service, monkeypatch):
    people = service.engine.people
    people.previews = dict.fromkeys(range(64))
    service.works["av"] = [dict(CODE, releaseDate="2099-01-01")]
    assert people.command(dict(ACTRESS, op="works"))[0]["upcoming"]
    assert 0 not in people.previews and len(people.previews) == 64
    for body in [
        dict(ACTRESS, op="follow", creditFilter="other"),
        dict(op="refresh", key=0),
        dict(op="unknown"),
    ]:
        with pytest.raises(ValueError):
            people.command(body)
    monkeypatch.setattr(library, "private_enabled", Mock(side_effect=[True, False]))
    with pytest.raises(ValueError, match="配置"):
        people.command(dict(ACTRESS, op="follow"))
    assert not people.entries


def test_inactive_rules_and_sanitized_refresh_error(service, monkeypatch):
    people = service.engine.people
    people.command(dict(DIRECTOR, op="follow"))
    key = next(iter(people.entries))
    people.refresh(key, automatic=True)
    assert len(service.calls) == 1
    with pytest.raises(ValueError, match="是否启用"):
        people.manage(key, "toggle", 1)
    people.manage(key, "toggle", False)
    people.request_check()
    people.refresh(key, automatic=True)
    assert people.entries[key]["at"] and len(service.calls) == 1
    people.manage(key, "toggle", True)
    monkeypatch.setattr(public, "credits", Mock(side_effect=OSError("secret")))
    people.refresh(key)
    assert "稍后再试" in people.entries[key]["error"]


def test_deferred_credit_resolution_and_release_date_notice(service):
    people = service.engine.people
    people.command(dict(ACTRESS, op="follow", creditFilter="solo"))
    key = next(iter(people.entries))
    state = service.engine.state
    state["live"] = True
    service.works["av"].append(NEXT)
    people.refresh(key)
    [candidate] = people.candidates()
    for ref in [None, CODE["ref"]]:
        people.resolve(dict(candidate, ref=ref))
    assert people.candidates() == [candidate]
    people.resolve(candidate)
    people.refresh(key)
    assert not people.candidates() and people.pending[key]
    service.works["av"] = [CODE]
    people.refresh(key)
    assert not people.pending[key]
    state["shows"]["x"] = dict(CODE, enabled=True)
    people.resolve(dict(key="x", ref=CODE["ref"], date="2099-02-01"))
    assert state["shows"]["x"]["releaseDate"] == "2099-02-01"
    state["status"]["x"]["at"] = 42
    people.resolve(dict(key="x", ref=CODE["ref"], date="2099-02-01"))
    assert state["status"]["x"]["at"] == 42
    assert not state["status"]["x"]["errors"]


def test_directory_rejects_nested_entries_empty_html_and_missing_codes(monkeypatch):
    for html in ["<div>" * 130, '<div class="actors"><div class="actor-box box">' * 2]:
        with pytest.raises(sources.Unavailable):
            private._Profiles(html, "javdb")
    rows = dict.fromkeys(range(100))
    private._Profiles._record(rows, 101, "Extra")
    assert len(rows) == 100
    monkeypatch.setattr(sources, "read_html", lambda *args: "")
    with pytest.raises(sources.Unavailable):
        private._read("javdb", "/", 1)
    monkeypatch.setattr(library, "private_enabled", lambda: True)
    page = SimpleNamespace(
        identities=["/actors/Private1"], cards=["x"], next_links=["?page=2"]
    )
    monkeypatch.setattr(private, "_read", lambda *args: (page, ""))
    monkeypatch.setattr(private, "_codes", lambda *args: {})
    args = ("av", "actress", ACTRESS["ref"])
    with pytest.raises(ValueError, match="来源"):
        private.credits(*args)
    page.next_links = []
    monkeypatch.setattr(private, "_codes", lambda *args: {CODE["title"]: ""})
    assert private.credits(*args) == [CODE]


def test_candidate_schema_and_duplicate_ranking():
    code = CODE["title"]
    with pytest.raises(ValueError):
        candidates.from_bay("{}", code)
    assert not candidates.from_bay(json.dumps([None, {"private": True}, {}]), code)
    assert not identity.extract("123AB-1234567")
    assert not identity.extract(None)
    assert not identity.matches(code, "!")
    digest = "a" * 40
    [row] = candidates._rank([dict(name=code, infohash=digest)], code)
    assert "seeders" not in row
    link = "magnet:?xt=urn:btih:" + digest
    page = SimpleNamespace(magnets=[(code + " 4K", link), (code, link)])
    assert candidates.from_page(page, code)[0]["score"] == 216000


def test_detail_parser_ignores_long_links_and_disputed_dates():
    with pytest.raises(ValueError, match="层级"):
        pages.Page("<div>" * 130)
    page = pages.Page(
        '<a href="'
        + ("a" * 8200)
        + '"></a><a href="/v/demo"><strong class="ad">bad</strong><span class="meta">2026-01-01</span><div class="meta">2026-02-01</div></extra></a>'
    )
    assert page.card_dates == {"/v/demo": ""} and not page.cards


def test_detail_cache_validation_and_eviction(tmp_path, monkeypatch):
    monkeypatch.setattr(sources, "_links", {})
    monkeypatch.setattr(sources, "_link_file", None)
    with pytest.raises(ValueError):
        sources.configure(None)
    path = tmp_path / "cache"
    for body in ["a" * 160001, "[]", '{"bad":"x"}']:
        path.write_text(body)
        sources.load_details(path)
        assert not sources._links
    sources.remember_details({str(i): "key" for i in range(1025)})
    assert len(sources._links) == 1024
    monkeypatch.setattr(sources.os, "replace", Mock(side_effect=AssertionError()))
    sources.remember_details({"1024": "key"})
    with pytest.raises(sources.Unavailable):
        sources._fetch("https://invalid.test", "/", 1)


def test_recheck_cached_detail_and_handle_missing_search_fragments(monkeypatch):
    code = CODE["title"]
    monkeypatch.setattr(sources, "_links", {})
    monkeypatch.setattr(sources, "_link_file", None)
    sources.remember_details({code: "id"})
    detail = SimpleNamespace(ids={code}, magnets=[], params=dict(gid="1", uc="0"))
    search = SimpleNamespace(catalogue=True, cards=[(code, "/v/id")], empty=False)
    reader = Mock(
        side_effect=[
            None,
            search,
            None,
            detail,
            search,
            None,
            None,
            None,
            None,
            search,
            detail,
            None,
        ]
    )
    monkeypatch.setattr(sources, "_read", reader)
    assert not sources._javdb(code, 1)
    assert not sources._javdb(code, 1)
    with pytest.raises(sources.Unavailable):
        sources._javbus(code, 1)
    assert not sources._javbus(code, 1)
    with pytest.raises(sources.Unavailable):
        sources._javbus(code, 1)
