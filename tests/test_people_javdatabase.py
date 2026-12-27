"""Opt-in profile links and synthetic filmographies, using only the mock transport."""

import logging

import httpx
import pytest
from test_people_private import network as network

from subscriptions.engine import Engine
from subscriptions.people import _javdatabase as source
from subscriptions.people import private, public, service
from subscriptions.video.state import public_state

HOST = "https://www.javdatabase.com"
PATH = "/idols/fixture-person/"
URL = HOST + PATH
SCOPE = dict(kind="av", role="actress")
PERSON = dict(**SCOPE, ref="javdatabase:fixture-person", name="示例甲")


def card(code="ZZZ-005", href="/movies/zzz005/"):
    return (
        '<div class="card"><p class="pcard">'
        f'<a class="cut-text" href="{href}">{code}</a></p></div>'
    )


def link(url):
    return f'<nav><ul class="pagination"><li><a class="page-link" href="{url}">2</a></li></ul></nav>'


def profile(cards, *, owner=URL, name="Fixture Person", native=PERSON["name"], tail=""):
    return (
        f'<head><link rel="canonical" href="{owner}"></head>'
        '<main><div class="entry-content">'
        f'<h1 class="idol-name">{name} - JAV Profile</h1>'
        + (f"<p><b>JP:</b> {native}</p>" if native else "")
        + f'<div class="facetwp-template">{cards}</div>{tail}</div></main>'
    )


def test_profile_link_is_opt_in_and_refresh_only_adds_new_verified_codes(
    network, tmp_path, monkeypatch, caplog
):
    calls, pages = network
    pages[URL] = profile(card())
    worker = Engine(tmp_path / "fixture.json")
    command = worker.people.command
    with caplog.at_level(logging.DEBUG):
        assert command(dict(op="search", q=URL.rstrip("/"), **SCOPE)) == [
            dict(
                ref=PERSON["ref"],
                name=PERSON["name"],
                hint="JavDatabase · Fixture Person",
            )
        ]
        [work] = command(dict(op="works", **PERSON))
        assert work["ref"] == "av:ZZZ-005" and not work["image"] and not work["notify"]
        command(dict(op="follow", **PERSON))
        assert not worker.state["shows"] and calls == [URL, URL]
        [key] = worker.state["people"]
        pages[URL] = profile(card() + card("ZZZ-006", HOST + "/movies/zzz-006/"))
        worker = Engine(worker.file)
        worker.people.command(dict(op="refresh", key=key))
    [new] = worker.state["shows"].values()
    assert new["ref"] == "av:ZZZ-006" and not worker.state["jobs"]
    assert not worker.state["events"] and not worker.state["outbox"]
    assert all(text not in caplog.text for text in (URL, PERSON["name"], "ZZZ-006"))
    assert calls == [URL] * 3
    monkeypatch.setattr(private, "search", lambda kind, role, q: [q])
    assert worker.people.command(dict(op="search", q="示例甲", **SCOPE)) == ["示例甲"]


def test_invalid_profile_locations_and_opaque_ids_never_go_online(network, tmp_path):
    calls, _ = network
    command = Engine(tmp_path / "fixture.json").people.command
    for url in (
        "http://www.javdatabase.com" + PATH,
        HOST + ".invalid" + PATH,
        HOST + "@invalid.test" + PATH,
        HOST + ":443" + PATH,
        HOST + "/movies/zzz005/",
        URL + "?ipage=2",
        URL + "#profile",
        URL + "../other/",
        HOST + "/idols/a%2Fb/",
    ):
        with pytest.raises(ValueError):
            command(dict(op="search", q=url, **SCOPE))
    for slug in ("-leading", "trailing-", "two--parts", "A", "a_b", "x" * 65):
        assert source.profile_slug(HOST + "/idols/" + slug + "/") is None
        with pytest.raises(ValueError):
            source.search("av", "actress", slug)
        with pytest.raises(ValueError):
            command(dict(op="works", ref="javdatabase:" + slug, **SCOPE))
    with pytest.raises(ValueError):
        source.credits("av", "actress", "javdb:fixture-person")
    assert not calls


@pytest.mark.parametrize("preview", [True, False])
def test_follow_requires_the_selected_name_even_with_cached_credits(
    network, tmp_path, preview
):
    calls, pages = network
    pages[URL] = profile(card())
    worker = Engine(tmp_path / "fixture.json")
    if preview:
        worker.people.command(dict(op="works", ref=PERSON["ref"], **SCOPE))
    with pytest.raises(ValueError, match="暂不可用"):
        worker.people.command(dict(PERSON, op="follow", name="示例乙"))
    assert calls == [URL] and not worker.state.get("people")


def test_expired_preview_rechecks_both_aliases_before_following(
    network, tmp_path, monkeypatch
):
    calls, pages = network
    pages[URL] = profile(card())
    worker = Engine(tmp_path / "fixture.json")
    now = 10
    monkeypatch.setattr(service, "monotonic", lambda: now)
    with pytest.raises(ValueError, match="暂不可用"):
        worker.people.command(dict(PERSON, op="works", name="示例乙"))
    assert not worker.people.previews
    worker.people.command(dict(op="works", **PERSON))
    now += 301
    pages[URL] = profile(card(), name="Other Person")
    with pytest.raises(ValueError, match="暂不可用"):
        worker.people.command(dict(op="follow", **PERSON))
    assert calls == [URL] * 3 and not worker.state.get("people")


@pytest.mark.parametrize(
    "name,change",
    [
        ("示例甲", dict(name="Other Person", native="示例乙")),
        ("示例甲", dict(name="Other Person")),
        ("ＦＩＸＴＵＲＥ  person", dict(native="示例乙")),
    ],
)
def test_reused_profile_url_cannot_append_another_persons_credits(
    network, tmp_path, name, change
):
    calls, pages = network
    pages[URL] = profile(card())
    worker = Engine(tmp_path / "fixture.json")
    worker.people.command(dict(op="works", **PERSON))
    worker.people.command(dict(PERSON, op="follow", name=name))
    [key] = worker.state["people"]
    original = worker.state["people"][key]
    for compact in (False, True):
        [visible] = public_state(worker.state, compact=compact)["people"]
        assert "_profile" not in visible
    assert "Fixture Person" not in worker.file.read_text()
    pages[URL] = profile(card("ZZZ-006", "/movies/zzz006/"), **change)
    worker = Engine(worker.file)
    worker.people.command(dict(op="refresh", key=key))
    rejected = worker.state["people"][key]
    assert rejected["error"] == private._ERROR and not worker.state["shows"]
    for field in ("_profile", "seen", "added"):
        assert rejected[field] == original[field]
    pages[URL] = profile(card("ZZZ-006", "/movies/zzz006/"), name="fixture PERSON")
    worker.people.command(dict(op="refresh", key=key))
    assert not worker.state["people"][key]["error"]
    assert [w["ref"] for w in worker.state["shows"].values()] == ["av:ZZZ-006"]
    assert calls == [URL] * 3


@pytest.mark.parametrize("name", ["示例甲", "Fixture Person"])
def test_old_profile_rules_require_the_saved_name_before_pinning_both_aliases(
    network, tmp_path, name
):
    _, pages = network
    pages[URL] = profile(card())
    worker = Engine(tmp_path / "fixture.json")
    worker.people.command(dict(PERSON, op="follow", name=name))
    [key] = worker.state["people"]
    worker.state["people"][key].pop("_profile")
    worker.save()
    worker = Engine(worker.file)
    new = card("ZZZ-006", "/movies/zzz006/")
    pages[URL] = profile(new, name="Other Person", native="示例乙")
    worker.people.command(dict(op="refresh", key=key))
    assert not worker.state["shows"] and "_profile" not in worker.state["people"][key]
    pages[URL] = profile(new)
    worker.people.command(dict(op="refresh", key=key))
    upgraded = Engine(worker.file).state["people"][key]
    assert upgraded["added"] == 1 and upgraded["_profile"] and not upgraded["error"]


def test_misplaced_profile_links_never_reach_a_name_search(
    network, tmp_path, monkeypatch
):
    def forbidden(*args):
        pytest.fail("a profile URL was forwarded to a name search")

    monkeypatch.setattr(private, "search", forbidden)
    monkeypatch.setattr(public, "search", forbidden)
    command = Engine(tmp_path / "fixture.json").people.command
    for kind, role, query in (
        ("movie", "actor", URL),
        ("series", "actor", URL),
        ("movie", "actor", URL.removeprefix("https://")),
        ("series", "actor", URL.removeprefix("https:")),
        ("series", "actor", URL.replace("/", "／")),
        ("movie", "actor", URL.replace("/", "%2F")),
        ("movie", "director", URL.replace("/", "\\")),
        ("movie", "director", "https://unrelated.invalid/"),
        ("av", "actress", URL.removeprefix("https://")),
        ("av", "actress", URL + "?ipage=2"),
        ("av", "actress", "prefix https://unrelated.invalid/"),
    ):
        with pytest.raises(ValueError, match="请输入有效的人物姓名或受支持的演员主页"):
            command(dict(op="search", kind=kind, role=role, q=query))
    assert not network[0]


def test_private_gate_and_role_checked_before_lookup(network, tmp_path, monkeypatch):
    calls, _ = network
    command = Engine(tmp_path / "fixture.json").people.command
    with pytest.raises(ValueError):
        source.search("av", "actor", "fixture-person")
    monkeypatch.delenv("AV_LIBRARY")
    monkeypatch.delenv("AV_PREVIEW", raising=False)
    for body in (
        dict(op="search", q=URL, **SCOPE),
        dict(op="works", **PERSON),
        dict(op="follow", **PERSON),
    ):
        with pytest.raises(ValueError):
            command(body)
    with pytest.raises(ValueError):
        source.credits("av", "actress", PERSON["ref"])
    assert not calls


def test_only_filmography_cards_count_and_hidden_pagination_cannot_trigger_a_get(
    network,
):
    calls, pages = network
    fake = card("ZZZ-999", "/movies/zzz-999/") + link(PATH + "?ipage=2")
    unrelated = "".join(
        f"<{tag}>{fake}</{tag.split()[0]}>"
        for tag in (
            'section id="comments"',
            'div class="comments-area"',
            'div class="related-videos"',
            'div class="recommendations"',
            "section hidden",
            "aside",
            "form",
        )
    )
    pages[URL] = profile(
        card() + unrelated + card("ZZZ-007", "//other.invalid/movies/zzz-007/"),
        native="",
        tail="</unmatched>"
        + card("ZZZ-008", "/movies/zzz-008/")
        + link("https://other.invalid" + PATH + "?ipage=2"),
    )
    assert (
        source.search("av", "actress", "fixture-person")[0]["name"] == "Fixture Person"
    )
    assert source.credits("av", "actress", PERSON["ref"]) == [
        dict(kind="av", ref="av:ZZZ-005", title="ZZZ-005")
    ]
    assert calls == [URL, URL]


def test_pagination_rebuilds_exact_urls_and_deduplicates_until_the_last_page(network):
    calls, pages = network
    second, third = URL + "?ipage=2", URL + "?ipage=3"
    pages[URL] = profile(card(), tail=link(PATH + "?ipage=2"))
    pages[second] = profile(
        card() + card("ZZZ-006", "/movies/zzz-006/"), owner=second, tail=link(third)
    )
    pages[third] = profile(
        card("ZZZ-007", "/movies/zzz-007/"), owner=third, tail=link(URL + "?ipage=4")
    )
    fourth = URL + "?ipage=4"
    pages[fourth] = profile(card("ZZZ-008", "/movies/zzz-008/"), owner=fourth)
    rows = source.credits("av", "actress", PERSON["ref"])
    assert [r["title"] for r in rows] == ["ZZZ-005", "ZZZ-006", "ZZZ-007", "ZZZ-008"]
    assert calls == [URL, second, third, fourth]


def test_complete_profile_includes_older_credits_and_rejects_loops(network):
    calls, pages = network
    cards = "".join(card(f"ZZZ-{n:03}", f"/movies/zzz-{n:03}/") for n in range(1, 61))
    second = URL + "?ipage=2"
    pages[URL] = profile(cards, tail=link(PATH + "?ipage=2"))
    pages[second] = profile(card("ZZZ-061", "/movies/zzz-061/"), owner=second)
    rows = source.credits("av", "actress", PERSON["ref"])
    assert len(rows) == 61 and calls == [URL, second]
    pages[second] = profile(cards, owner=second, tail=link(PATH + "?ipage=3"))
    with pytest.raises(ValueError, match="暂不可用"):
        source.credits("av", "actress", PERSON["ref"])


@pytest.mark.parametrize(
    "change", [dict(name="Other Person"), dict(native="示例乙"), dict(owner=URL)]
)
def test_identity_must_hold_on_every_page_or_the_entire_list_is_rejected(
    network, change
):
    calls, pages = network
    second = URL + "?ipage=2"
    pages[URL] = profile(card(), tail=link(second))
    pages[second] = profile(
        card("ZZZ-006", "/movies/zzz-006/"), **{"owner": second, **change}
    )
    with pytest.raises(ValueError, match="暂不可用"):
        source.credits("av", "actress", PERSON["ref"])
    assert calls == [URL, second]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"Location": "https://unrelated.invalid/"}),
        httpx.Response(404),
        profile(card(), tail="<div>" * 129),
        "<title>Just a moment</title>" + profile(card()),
        profile(card(), owner=HOST + "/idols/other/"),
        profile(card(), name="123"),
        profile(card(), native="https://unrelated.invalid"),
        profile(card(), tail="<p><b>JP:</b>示例乙</p>"),
        profile(card() + card("ZZZ-006", "/movies/zzz-007/")),
        profile(card("not a code")),
        profile(card(href=HOST + ".invalid/movies/zzz-005/")),
        profile(card(href="/movies/zzz005/?next=elsewhere")),
        profile(
            card(), tail=f'<div id="comments"><link rel="canonical" href="{URL}"></div>'
        ).split("</head>")[1],
    ],
)
def test_redirects_interstitials_and_unverified_evidence_fail_closed(network, response):
    calls, pages = network
    pages[URL] = response
    with pytest.raises(ValueError, match="暂不可用") as error:
        source.search("av", "actress", "fixture-person")
    assert URL not in str(error.value) and calls == [URL]
