from itertools import product

import pytest

from subscriptions.people.rules import follow as add_rule
from subscriptions.people.rules import (
    identity,
    marker,
    person_name,
    remember_removal,
    scope,
    visible,
)


def follow(rules, who, name, works, now):
    add_rule(rules, who, name, [marker(work) for work in works], now)


def test_valid_roles_and_source_identity():
    for kind, role in product(
        ["movie", "series", "av", "anime"], ["director", "actor", "actress"]
    ):
        pair = kind, role
        body = dict(kind=kind, role=role)
        if pair in {
            ("movie", "director"),
            ("movie", "actor"),
            ("series", "actor"),
            ("av", "actress"),
        }:
            assert scope(body, True) == pair
        else:
            with pytest.raises(ValueError):
                scope(body, True)
    movie = dict(kind="movie", role="actor")
    for ref in (
        "tvmaze:1",
        "javbus:person",
        "tmdb:0",
        "wikidata:123",
        "tmdb:1/2",
        5,
        None,
    ):
        with pytest.raises(ValueError):
            identity(dict(movie, ref=ref), True)
    assert identity(dict(movie, ref="wikidata:Q12"), True) == (
        "movie",
        "actor",
        "wikidata:Q12",
    )
    with pytest.raises(ValueError):
        identity(dict(kind="av", role="actress", ref="javdb:x"), False)


def test_public_fields_never_include_private_history_or_baseline():
    rules = {}
    follow(
        rules,
        ("series", "actor", "tvmaze:9"),
        "同名",
        [dict(ref="tvmaze:3", season=2)],
        12,
    )
    follow(
        rules,
        ("av", "actress", "javbus:x"),
        "测试名字",
        [dict(ref="av:XYZ-125", season=1)],
        13,
    )
    assert len(visible(rules, True)) == 2
    assert "seen" not in str(visible(rules, True))
    (one,) = visible(rules, False)
    assert one["name"] == "同名"
    assert one["at"] == 12
    assert one["key"] in rules


def test_role_scoped_follow_and_removal():
    rules = {}
    work = dict(kind="movie", ref="tmdb:3", season=1)
    actor = "movie", "actor", "tmdb:5"
    follow(rules, actor, "同名", [work], 12)
    with pytest.raises(ValueError, match="已订阅"):
        follow(rules, actor, "别名", [work], 14)
    follow(
        rules, ("movie", "director", "tmdb:5"), "同名", [dict(work, ref="tmdb:2")], 15
    )
    follow(
        rules,
        ("series", "actor", "tmdb:5"),
        "同名",
        [dict(work, kind="series", season=4)],
        15,
    )
    remember_removal(rules, work)
    first, second, third = rules.values()
    assert first["seen"] == ["tmdb:3:1"]
    assert second["seen"] == ["tmdb:2:1", "tmdb:3:1"]
    assert third["seen"] == ["tmdb:3:4"]


def test_blank_or_unsafe_queries_are_rejected():
    assert person_name("   李    明 ") == "李 明"
    for name in (None, True, "", "  ", "a\0b", "x\nxx", "a" * 121):
        with pytest.raises(ValueError):
            person_name(name)
