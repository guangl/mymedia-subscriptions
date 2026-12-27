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
HIDDEN_AUTH = (
    '<div class="auth-body">\n<div class="auth-view is-hidden">'
    '<div class="field"><button>验证码</button><input type="password"></div>'
    '</div>\r\n<div class="auth-view is-hidden">驗證碼</div></div>'
)


@pytest.fixture
def network(monkeypatch):
    calls, responses = [], {}
    monkeypatch.setattr(sources, "_links", {})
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


def actor_box(content, marker="icon-female"):
    return f'<div class="box actor-box">{content}<i class="{marker}"></i></div>'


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


@pytest.mark.parametrize(
    "scope", ['id="comments"', 'class="comments-area"', 'aria-hidden="true"']
)
def test_comments_and_hidden_actor_boxes_cannot_replace_actual_results(network, scope):
    calls, responses = network
    link = f'<a href="/actors/hidden"><strong>{NAME}</strong></a>'
    responses[DB_SEARCH] = (
        actor().replace("<i ", '<i aria-hidden="true" ')
        + f"<section {scope}>"
        + actor("ignored")
        + '<div class="actors">'
        + actor_box(link)
        + "</div></section>"
    )
    assert private.search("av", "actress", NAME) == [
        dict(ref="javdb:demo", name=NAME, hint="")
    ]
    responses[DB_PROFILE] = f"<section {scope}>" + profile(card()) + "</section>"
    with pytest.raises(ValueError, match="暂不可用"):
        private.credits("av", "actress", "javdb:demo")
    assert calls == [DB_SEARCH, DB_PROFILE]


def test_scoped_actor_cards_only_use_linked_exact_names_and_local_gender(network):
    calls, responses = network
    link = f'<a href="/actors/demo?locale=zh"><strong>{NAME}</strong><span>1</span></a>'
    responses[DB_SEARCH] = (
        actor("outside")
        + '<section class="actors">'
        + actor_box(link)
        + actor_box(link.replace("demo", "male-label"), "icon-female").replace(
            '<i class="icon-female">', '<i title="男優">'
        )
        + actor_box(link.replace("demo", "male"), "icon-male icon-female")
        + actor_box(link.replace("demo", "male-icon"), "icon-male").replace(
            "<i ", '<i aria-hidden="true" '
        )
        + actor_box(link.replace("demo", "approx").replace(NAME, NAME + "乙"))
        + actor_box(link.replace("demo", "alias").replace("strong", "span"))
        + actor_box(link.replace("demo", "one") + link.replace("demo", "two"))
        + actor_box(
            link.replace("demo", "conflict").replace("1", "<strong>乙</strong>")
        )
        + actor_box(
            link.replace("demo", "other").replace("/actors/", "//wrong.test/actors/")
        )
        + '<div class="related">'
        + actor_box(link.replace("demo", "related"))
        + "</div></section>"
    )
    assert private.search("av", "actress", NAME) == [
        dict(ref="javdb:demo", name=NAME, hint="")
    ]
    assert calls == [DB_SEARCH]


def test_public_exact_actor_directory_and_credits_ignore_only_hidden_auth(network):
    calls, responses = network
    link = f'<a href="/actors/demo"><strong>{NAME}</strong></a>'
    responses[DB_SEARCH] = (
        HIDDEN_AUTH
        + '<section class="section"><div class="container"><div class="actors">'
        + f'<div class="box actor-box">{link}</div>'
        + "</div></div></section>"
    )
    responses[DB_PROFILE] = (
        '<div class="modal"><div class="auth-body"><input type=password>'
        + profile(card("private", "ZZZ-006"), owner="/actors/wrong")
        + "</div></div>"
        + profile(card())
        + HIDDEN_AUTH
    )
    assert private.search("av", "actress", NAME) == [
        dict(ref="javdb:demo", name=NAME, hint="")
    ]
    assert private.credits("av", "actress", "javdb:demo") == [
        dict(kind="av", ref="av:ZZZ-005", title="ZZZ-005")
    ]
    assert calls == [DB_SEARCH, DB_PROFILE]
    assert not sources._retry_at


@pytest.mark.parametrize(
    "other",
    [
        '<a href="/actors/demo"><strong>乙</strong></a>',
        f'<a href="/actors/demo"><strong>{NAME}</strong></a><i class="male"></i>',
        f'<a href="/actors/demo"><strong>{NAME}</strong></a><span>♂</span>',
        f'<a href="/actors/demo"><strong>{NAME}</strong><strong>乙</strong></a>',
    ],
)
def test_conflicting_evidence_for_the_same_actor_card_ref_is_never_used(network, other):
    _, responses = network
    link = f'<a href="/actors/demo"><strong>{NAME}</strong></a>'
    responses[DB_SEARCH] = (
        '<div class="actors">' + actor_box(link) + actor_box(other) + "</div>"
    )
    responses[BUS_SEARCH] = EMPTY
    assert private.search("av", "actress", NAME) == []


@pytest.mark.parametrize(
    "wall",
    [
        HIDDEN_AUTH.replace("is-hidden", ""),
        HIDDEN_AUTH.replace("is-hidden", "is-hidden is-active"),
        '<div class="modal is-active">' + HIDDEN_AUTH + "</div>",
        '<div class="modal" aria-hidden="false">' + HIDDEN_AUTH + "</div>",
        '<div class="auth-view is-hidden">验证码',
        '<div class="is-hidden">验证码</div>',
        HIDDEN_AUTH + "<input type=password>",
        HIDDEN_AUTH + "<p>驗證碼</p>",
        HIDDEN_AUTH + "<title>Login</title>",
        HIDDEN_AUTH.replace("验证码", "请先登录"),
        HIDDEN_AUTH.replace("验证码", "Too many requests"),
        HIDDEN_AUTH.replace("验证码", '<form id="challenge-form"></form>'),
        HIDDEN_AUTH.replace("验证码", '<div class="g-recaptcha"></div>'),
    ],
)
def test_auth_challenges_and_visible_forms_still_block_actor_catalogue(network, wall):
    calls, responses = network
    responses[DB_PROFILE] = profile(card()) + wall
    for _ in range(2):
        with pytest.raises(ValueError, match="暂不可用"):
            private.credits("av", "actress", "javdb:demo")
    assert calls == [DB_PROFILE]


def test_hidden_auth_exception_never_applies_outside_javdb_actor_pages(network):
    calls, responses = network
    for origin, path in [
        (DB, "/search?q=demo&f=all&locale=zh"),
        (BUS, "/star/demo"),
        (sources._JAVDATABASE, "/actors/demo?locale=zh"),
    ]:
        responses[origin + path] = HIDDEN_AUTH
        with pytest.raises(sources.Unavailable):
            sources.read_html(origin, path, float("inf"))
    assert len(calls) == 3


def test_short_name_and_conflicting_evidence_do_not_select_an_actor(network):
    calls, responses = network
    responses[DB_SEARCH] = (
        actor("partial", NAME + "乙")
        + actor()
        + actor().replace("icon-female", "icon-male")
    )
    responses[BUS_SEARCH] = EMPTY
    assert private.search("av", "actress", NAME) == []
    assert calls == [DB_SEARCH, BUS_SEARCH]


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
    assert [r["releaseDate"] for r in rows] == ["2026-01-01", "2026-01-01"]
    assert calls == [DB_SEARCH, BUS_SEARCH, BUS_PROFILE, BUS_PROFILE + "/2"]


def test_all_pages_keep_ordered_canonical_codes_without_mixed_cards(network):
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
    for page in [2, 3, 4]:
        responses[DB + f"/actors/demo?page={page}&locale=zh"] = (
            profile(
                card(f"older{page}", f"ZZZ-{6 - page:03}"),
                next_page=f"/actors/demo?page={page + 1}&amp;locale=zh"
                if page < 4
                else "",
            )
            + HIDDEN_AUTH
        )
    assert private.credits("av", "actress", "javdb:demo") == [
        dict(kind="av", title=code, ref="av:" + code)
        for code in ("ZZZ-005", "ZZZ-004", "ZZZ-003", "ZZZ-002")
    ]
    assert len(calls) == 4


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


def test_collects_every_credit_before_returning_and_saves_last_detail(network):
    calls, responses = network
    for page in range(1, 6):
        path = DB_PROFILE if page == 1 else DB + f"/actors/demo?page={page}&locale=zh"
        start = 100 + (page - 1) * 30
        responses[path] = profile(
            *(card(str(i), f"ZZZ-{i}") for i in range(start, start + 31)),
            next_page=f"?page={page + 1}" if page < 5 else "",
        )
    rows = private.credits("av", "actress", "javdb:demo")
    assert [row["title"] for row in rows] == [f"ZZZ-{i}" for i in range(100, 251)]
    assert len(calls) == 5 and "250" in sources._links.values()


def test_repeated_pages_and_timeout_do_not_commit_partial_results(network, monkeypatch):
    calls, responses = network
    responses[DB_PROFILE] = profile(card(), next_page="?page=2")
    responses[DB + "/actors/demo?page=2&locale=zh"] = profile(
        card(), next_page="?page=3"
    )
    with pytest.raises(ValueError, match="暂不可用"):
        private.credits("av", "actress", "javdb:demo")
    assert len(calls) == 2 and not sources._links
    monkeypatch.setattr(private, "_CATALOGUE_TIMEOUT", 0)
    with pytest.raises(ValueError, match="暂不可用"):
        private.credits("av", "actress", "javdb:demo")
    assert len(calls) == 2


def test_bus_continues_after_third_page(network):
    calls, responses = network
    for page in range(1, 5):
        url = BUS_PROFILE + (f"/{page}" if page > 1 else "")
        responses[url] = (
            f'<meta property="og:url" content="{url}">'
            + '<div id="waterfall">'
            + bus_card(f"ZZZ-{page:03}")
            + "</div>"
            + (
                f'<a id="next" href="/star/demo/{page + 1}">next</a>'
                if page < 4
                else ""
            )
        )
    rows = private.credits("av", "actress", "javbus:demo")
    assert len(calls) == len(rows) == 4 and rows[-1]["title"] == "ZZZ-004"


def test_private_name_lookup_cannot_use_the_optional_number_index(network, monkeypatch):
    calls, _ = network
    monkeypatch.setenv("AV_SOURCE", "torrents-csv")
    with pytest.raises(sources.Unavailable):
        sources.read_html("https://torrents-csv.com", "/search?q=demo", float("inf"))
    assert not calls


CATALOGUE_UI = (
    '<a class="navbar-item" data-auth-open="signin" data-auth-notice="請先登入後查看榜單" href="/rankings/crack_requests">榜單</a>'
    '<div class="modal auth-modal" id="auth-modal">'
    '<div class="auth-panel" data-auth-captcha-url-value="/rucaptcha/" data-auth-send-label-value="發送驗證碼">'
    '<div class="auth-captcha"><input type="password"></div></div></div>'
    "<script>var u='/cdn-cgi/challenge-platform/scripts/jsd/main.js?ray=0123456789abcdef'</script>"
)


def test_directory_and_profile_with_dormant_catalogue_controls(network):
    calls, responses = network
    link = f'<a href="/actors/demo"><strong>{NAME}</strong></a>'
    responses[DB_SEARCH] = (
        CATALOGUE_UI + '<div class="actors">' + actor_box(link) + "</div>"
    )
    responses[DB_PROFILE] = profile(card()) + CATALOGUE_UI
    [person] = private.search("av", "actress", NAME)
    assert person["ref"] == "javdb:demo"
    assert private.credits("av", "actress", person["ref"])[0]["title"] == "ZZZ-005"
    assert calls == [DB_SEARCH, DB_PROFILE]


@pytest.mark.parametrize(
    "wall",
    [
        CATALOGUE_UI.replace("modal auth-modal", "modal is-active auth-modal"),
        CATALOGUE_UI.replace("auth-panel", "h-captcha"),
        CATALOGUE_UI.replace("</div></div></div>", "</div></div>"),
        CATALOGUE_UI + "<p>請先登入</p>",
        CATALOGUE_UI + '<script src="/cdn-cgi/challenge-platform/example.js"></script>',
    ],
)
def test_catalogue_controls_never_mask_active_challenges(network, wall):
    calls, responses = network
    responses[DB_PROFILE] = profile(card()) + wall
    with pytest.raises(ValueError, match="暂不可用"):
        private.credits("av", "actress", "javdb:demo")
    assert calls == [DB_PROFILE]


def test_future_dates_belong_to_verified_profile_cards(network):
    _, responses = network
    responses[DB_PROFILE] = profile(
        card().replace("</a>", '<div class="meta">2099-01-26 / 120分</div></a>'),
        card("other", "ZZZ-006").replace(
            "</a>", '<div class="meta">2099-02-30</div></a>'
        ),
    )
    first, second = private.credits("av", "actress", "javdb:demo")
    assert first["releaseDate"] == "2099-01-26"
    assert "releaseDate" not in second
