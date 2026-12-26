"""Private credits never leave isolated synthetic responses in these tests."""

import logging
from urllib.parse import quote

import httpx
import pytest

from subscriptions.people import private
from subscriptions.video.av import sources

DB = "https://javdb.com"
BUS = "https://www.javbus.com"
NAME = "示例甲"
DB_SEARCH = DB + "/search?q=" + quote(NAME) + "&f=actor&locale=zh"
BUS_SEARCH = BUS + "/search/" + quote(NAME)
DB_PROFILE = DB + "/actors/demo?locale=zh"
BUS_PROFILE = BUS + "/star/demo"
EMPTY = '<div class="empty-message"></div>'


@pytest.fixture
def network(monkeypatch):
    calls, responses = [], {}
    monkeypatch.setenv("AV_LIBRARY", "/test/.private-video")

    def send(request):
        url = str(request.url)
        calls.append(url)
        assert request.method == "GET"
        assert not {"authorization", "cookie", "referer"} & request.headers.keys()
        assert url in responses, "unexpected network request"
        response = responses[url]
        if isinstance(response, Exception):
            raise response
        if isinstance(response, httpx.Response):
            return response
        return httpx.Response(200, text=response)

    monkeypatch.setattr(sources, "_transport", httpx.MockTransport(send))
    monkeypatch.setattr(sources, "_retry_at", {})
    return calls, responses


def actor(key="demo", name=NAME):
    return f'<a href="/actors/{key}"><i class="icon-female"></i>{name}</a>'


def card(key="demo", code="ZZZ-005"):
    return f'<a class="box" href="/v/{key}"><div class="video-title"><strong>{code}</strong></div></a>'


def profile(*cards, owner="/actors/demo", next_page=""):
    return (
        f'<link rel="canonical" href="{owner}">'
        + '<div class="movie-list">'
        + "".join(cards)
        + "</div>"
        + (f'<a rel="next" href="{next_page}">next</a>' if next_page else "")
    )


def bus_card(code):
    return f'<a class="movie-box" href="{BUS}/{code}"><date>{code}</date><date>2026-01-01</date></a>'


def test_disabled_or_wrong_role_never_sends_a_request(network, monkeypatch):
    calls, _ = network
    for kind, role in [
        ("movie", "actor"),
        ("av", "actor"),
        ("movie", "actress"),
        ("av", "actress"),
    ]:
        if (kind, role) == ("av", "actress"):
            monkeypatch.delenv("AV_LIBRARY")
            monkeypatch.delenv("AV_PREVIEW", raising=False)
        with pytest.raises(ValueError):
            private.search(kind, role, NAME)
        with pytest.raises(ValueError):
            private.credits(kind, role, "javdb:demo")
    assert not calls


def test_ref_and_name_must_be_identifiers_not_locations(network):
    calls, _ = network
    for ref in [
        None,
        5,
        "tmdb:42",
        "javbus:../demo",
        "javdb:demo?x",
        "javbus:%2f",
        "javdb:" + "x" * 65,
    ]:
        with pytest.raises(ValueError):
            private.credits("av", "actress", ref)
    for name in [
        None,
        "",
        "   ",
        42,
        "https://other.test",
        "../name",
        "x" * 97,
        "\x00name",
    ]:
        with pytest.raises(ValueError):
            private.search("av", "actress", name)
    assert not calls


def test_verified_names_only_and_distinct_people_with_same_name(network):
    calls, responses = network
    responses[DB_SEARCH] = (
        actor()
        + actor()
        + actor("second")
        + actor("other", "不同演员")
        + actor("bad", NAME)
        + actor("bad", NAME + "乙")
        + actor("wrong/../id")
        + f'<a class="actor-male" href="/actors/male">{NAME}</a>'
        + f'<a class="actor-female" href="https://javdb.com.fake.test/actors/offsite">{NAME}</a>'
        + f'<a class="actor-female" href="/actors/new"><img src="https://other.test/img" title="{NAME}"/></a>'
        + '<div class="related">'
        + actor("related")
        + "</div>"
    )
    rows = private.search("av", "actress", NAME)
    assert [r["ref"] for r in rows] == ["javdb:demo", "javdb:second", "javdb:new"]
    assert all(set(r) == {"ref", "name", "hint"} and r["name"] == NAME for r in rows)
    assert "https:" not in str(rows)
    assert calls == [DB_SEARCH]


def test_fallback_stays_on_private_sources_and_never_crosses_ids(network):
    calls, responses = network
    responses[DB_SEARCH] = EMPTY
    responses[BUS_SEARCH] = (
        f'<a class="avatar-box" href="{BUS_PROFILE}"><span>{NAME}</span></a>'
    )
    responses[BUS_PROFILE] = (
        f'<meta property="og:url" content="{BUS_PROFILE}">'
        + '<div id="waterfall">'
        + bus_card("ZZZ-005")
        + bus_card("ZZZ-006").replace("ZZZ-006</date>", "ZZZ-009</date>")
        + bus_card("ZZZ-007").replace(BUS, "https://untrusted.test")
        + '</div><a id="next" href="/star/demo/2">next</a>'
        + bus_card("ZZZ-008")
    )
    responses[BUS_PROFILE + "/2"] = (
        f'<link rel="canonical" href="/star/demo/2"><div id="waterfall">{bus_card("ZZZ-004")}</div>'
    )
    (person,) = private.search("av", "actress", NAME)
    assert person["ref"] == "javbus:demo"
    rows = private.credits("av", "actress", person["ref"])
    assert [r["title"] for r in rows] == ["ZZZ-005", "ZZZ-004"]
    assert calls == [DB_SEARCH, BUS_SEARCH, BUS_PROFILE, BUS_PROFILE + "/2"]


def test_page_limit_and_ordered_canonical_codes_without_mixed_cards(network):
    calls, responses = network
    responses[DB_PROFILE] = profile(
        card("first", "zzz005"),
        card("duplicate", "ZZZ-005"),
        card("mixed", "ZZZ-006"),
        card("mixed", "ZZZ-007"),
        card("invalid", "ZZZ-008 / ZZZ-009"),
        '<div class="related">' + card("suggestion", "ZZZ-888") + "</div>",
        next_page="?locale=zh&amp;page=2",
    )
    for page in [2, 3]:
        responses[DB + f"/actors/demo?page={page}&locale=zh"] = profile(
            card("older", f"ZZZ-{6 - page:03}"),
            next_page=f"/actors/demo?page={page + 1}&amp;locale=zh",
        )
    assert private.credits("av", "actress", "javdb:demo") == [
        dict(kind="av", title=code, ref="av:" + code)
        for code in ("ZZZ-005", "ZZZ-004", "ZZZ-003")
    ]
    assert len(calls) == 3


@pytest.mark.parametrize(
    "html",
    [
        profile(card(), owner="/actors/other"),
        profile(card(), owner="https://wrong.invalid/actors/demo"),
        profile(card(), next_page="/actors/other?page=2"),
        profile(card(), next_page="//wrong.invalid/actors/demo?page=2"),
        profile(card(), next_page="/actors/demo?page=42"),
        profile(card()) + '<meta property="og:url" content="/actors/other">',
        '<div class="movie-list">' + card() + "</div>",
        profile(),
        profile(card()) + "<title>Just a moment...</title>",
        '<form id="challenge-form"></form>',
        httpx.Response(302, headers={"location": BUS_PROFILE}),
        httpx.Response(403),
        httpx.ReadError("demo https://private.invalid"),
    ],
)
def test_rejects_unverified_identity_and_bad_pages_without_leaking(network, html):
    calls, responses = network
    responses[DB_PROFILE] = html
    with pytest.raises(ValueError, match="暂不可用") as failure:
        private.credits("av", "actress", "javdb:demo")
    assert not any(secret in str(failure.value) for secret in ("demo", "ZZZ", "https:"))
    assert calls == [DB_PROFILE]


def test_late_failure_never_returns_partial_credits(network):
    _, responses = network
    responses[DB_PROFILE] = profile(card(), next_page="/actors/demo?page=2")
    responses[DB + "/actors/demo?page=2&locale=zh"] = httpx.Response(429)
    with pytest.raises(ValueError, match="暂不可用"):
        private.credits("av", "actress", "javdb:demo")


def test_invalid_search_document_and_retry_delay(network):
    calls, responses = network
    responses[DB_SEARCH] = httpx.Response(429)
    responses[BUS_SEARCH] = "<form>unexpected</form>"
    for _ in range(2):
        with pytest.raises(ValueError, match="暂不可用"):
            private.search("av", "actress", NAME)
    assert calls == [DB_SEARCH, BUS_SEARCH, BUS_SEARCH]


def test_no_external_urls_private_names_or_codes_in_info_logs(network, caplog):
    _, responses = network
    responses[DB_SEARCH] = actor()
    responses[DB_PROFILE] = profile(card())
    with caplog.at_level(logging.INFO):
        assert private.search("av", "actress", NAME)
        assert private.credits("av", "actress", "javdb:demo")
    assert not any(
        part in caplog.text for part in (NAME, quote(NAME), "demo", "ZZZ", DB, BUS)
    )


def test_search_empty_and_limits_do_not_expand_to_unverified_names(network):
    calls, responses = network
    responses[DB_SEARCH] = EMPTY + f'<a href="/actors/unknown">{NAME}</a>'
    responses[BUS_SEARCH] = EMPTY
    assert private.search("av", "actress", NAME) == []
    assert calls == [DB_SEARCH, BUS_SEARCH]
    responses[DB_SEARCH] = "".join(actor(str(i)) for i in range(50))
    assert len(private.search("av", "actress", NAME)) == 30


def test_titles_bounded_and_later_pages_ignored_after_limit(network):
    calls, responses = network
    responses[DB_PROFILE] = profile(
        *(card(str(i), f"ZZZ-{i}") for i in range(150, 100, -1)),
        next_page="/actors/demo?page=2",
    )
    rows = private.credits("av", "actress", "javdb:demo")
    assert len(rows) == 48
    assert rows[0]["title"] == "ZZZ-150" and rows[-1]["title"] == "ZZZ-103"
    assert calls == [DB_PROFILE]


def test_private_name_lookup_cannot_use_the_optional_number_index(network, monkeypatch):
    calls, _ = network
    monkeypatch.setenv("AV_SOURCE", "torrents-csv")
    with pytest.raises(sources.Unavailable):
        sources.read_html("https://torrents-csv.com", "/search?q=demo", float("inf"))
    assert not calls
