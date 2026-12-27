"""Exercise the private video providers entirely through synthetic HTTP responses."""

import base64
import logging

import httpx
import pytest

from subscriptions.video import av
from subscriptions.video.av import candidates, sources

CODE = "ZZZ-005"
DB = "https://javdb.com"
BUS = "https://www.javbus.com"
SEARCH = DB + "/search?q=ZZZ-005&f=all&locale=zh"
DETAIL = DB + "/v/Demo?locale=zh"
BUS_DETAIL = BUS + "/" + CODE
HASH = "a123456789" * 4
MAGNET = "magnet:?xt=urn:btih:" + HASH


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (" zzz005 ", CODE),
        ("　ＺＺＺ－００５　", CODE),
        ("heyzo.123", "HEYZO-123"),
        ("fc2.ppv.123", "FC2-PPV-123"),
        ("Ｚｚｚ＿００５", CODE),
        ("zZz − 005", CODE),
        ("FC2 PPV 7654321", "FC2-PPV-7654321"),
        ("fc2.7654321", "FC2-PPV-7654321"),
        ("321qwe001", "321QWE-001"),
        ("heyzo-0250", "HEYZO-0250"),
        ("heydouga 9876-005", "HEYDOUGA-9876-005"),
        ("my wife 005", "MYWIFE-005"),
        ("tokyo-hot-n0050", "N0050"),
        ("caribbeancom_122526_008", "CARIB-122526-008"),
    ],
)
def test_canonical_number(raw, expected):
    assert av.normalize(raw) == av.normalize(expected) == expected
    assert av.extract(f"[站点]@{raw}.mp4") == expected
    assert av.matches(f"[站点]@{raw}.mp4", expected)


@pytest.mark.parametrize(
    "raw",
    [
        "",
        5,
        None,
        [],
        "123456",
        "ABC",
        "B-123",
        "ABC-12",
        "ABC-1234567",
        "ABC-123 DEF-234",
        "ABC-123 [4K]",
        "ABC-123-C",
        "ABC-123.mp4",
        "../ABC-123",
        "ABC-123/\x00",
        "ABC-123\n",
        "ABC\t123",
        "https://example.test/ABC-123",
        "ABC-123?something",
        "FC2-PPV",
        "HEVC-265",
        "Title-2025",
        "CARIB-223426-001",
        pytest.param("A" * 8192, id="oversized-number"),
    ],
)
def test_invalid_queries_never_go_online(raw, network):
    with pytest.raises(ValueError):
        av.normalize(raw)
    assert av.releases(raw) == ([], ["无效的订阅番号"])
    assert not network.calls


@pytest.mark.parametrize(
    "title",
    [
        "[example.test]@ZZZ-005-C.1080p.mkv",
        "ZZZ005-4K-UC 中文字幕",
        "ZZZ-005 [zzz005] [HEVC-265]",
        "字幕【ＺＺＺ－００５】4K.mp4",
        "影片 ZZZ-005 (2026).mkv",
        "ZZZ-005 视频 中文字幕",
        "ZZZ-005　影片",
        "ZZZ-005 video 1080p",
    ],
)
def test_unique_number_and_subtitled_single_files(title):
    assert av.matches(title, CODE)


@pytest.mark.parametrize(
    "title",
    [
        "ZZZ-0051",
        "ZZZ-0005",
        "ZZZ-005A",
        "XZZZ-005",
        "123ZZZ-005",
        "ZZZ-005 ZZZ-006",
        "ZZZ-005-FC2-PPV-123456",
        "ZZZ-005_ABC123",
        "ZZZ-005-CD1",
        "ZZZ-005.Part 2.mkv",
        "ZZZ-005-01",
        "ZZZ-005-007",
        "ZZZ-005 ~ 010",
        "ZZZ-005-A",
        "ZZZ-005 [合集]",
        "ZZZ-005 [PACK]",
        "ZZZ-005 3部影片",
        "ZZZ-005 第2部分",
        "ZZZ-005 1of2",
        "ZZZ-005 2 VIDEOS",
        "ZZZ-005.S01E05",
        "ZZZ-005.exe 2GB",
        "ZZZ-005.srt",
        "ZZZ-005.zip",
        "sample.ZZZ-005.mp4",
        "ZZZ-005.7z.001",
        "ZZZ-005.001",
        "ZZZ-005-C.1080p.mkv.001",
        "ZZZ-005-C.mkv\n",
        "",
        None,
        pytest.param("ZZZ-005 " + "A" * 2048, id="oversized-title"),
    ],
)
def test_unrelated_and_multipart_candidates(title):
    assert not av.matches(title, CODE)


def test_library_does_not_redownload_split_copy():
    assert av.extract("ZZZ-005-CD2.mp4") == CODE
    assert not av.matches("HEYZO.123.001", "HEYZO-123")
    assert av.extract("ZZZ-005-ABC-123.mp4") is None
    assert not av.matches("ZZZ-005-CD2.mp4", CODE)


@pytest.fixture
def network(monkeypatch):
    monkeypatch.delenv("AV_SOURCE", raising=False)
    calls, replies = [], {}

    def send(request):
        url = str(request.url)
        calls.append(url)
        assert request.method == "GET"
        assert "authorization" not in request.headers
        assert "cookie" not in request.headers
        if "/ajax/" in url:
            assert request.headers["referer"] == BUS_DETAIL
        else:
            assert "referer" not in request.headers
        assert url in replies, f"unexpected request to {url}"
        response = replies[url]
        if isinstance(response, Exception):
            raise response
        if isinstance(response, httpx.Response):
            return response
        return httpx.Response(200, text=response)

    def setup(mapping):
        replies.update(mapping)

    setup.calls = calls
    monkeypatch.setattr(sources, "_transport", httpx.MockTransport(send))
    monkeypatch.setattr(sources, "_retry_at", {})
    return setup


def card(identifier=CODE, path="/v/Demo"):
    return f'<a class="box" href="{path}"><div class="video-title"><strong>{identifier}</strong>测试</div></a>'


def search(*cards):
    return '<div class="movie-list">' + "".join(cards) + "</div>"


def link(title=CODE, url=MAGNET):
    return f'<a href="{url}"><span class="name">{title}</span><span class="meta">3GB</span></a>'


def db_detail(*links, identifier="ZZZ - 005"):
    return (
        '<div class="movie-panel-info"><div class="panel-block first-block">'
        f'<span class="value">{identifier}</span></div></div>'
        '<div id="magnets-content">' + "".join(links) + "</div>"
    )


def bus_detail(extra="", identifier=CODE):
    return (
        '<div class="col-md-3 info"><p><span class="header">識別碼:</span>'
        f"<span>{identifier}</span></p></div>{extra}"
    )


@pytest.mark.parametrize(
    ("notice", "extra", "blocked"),
    [
        ("請先登入後再投票想看破解版", "", False),
        ("请先登录后再投票想看破解版", "", False),
        ("請先登入後再投票想看破解版", "<p>請先登入</p>", True),
        ("請先登入後再投票想看破解版", '<input type="password">', True),
        ("請先登入後再投票想看破解版", "验证码", True),
        ("請先登入後查看內容", "", True),
    ],
)
def test_javdb_login_for_voting_is_separate_from_detail_access(
    network, notice, extra, blocked
):
    vote = (
        '<a href="/login"\n  class="button crack-request-btn"\n'
        f'  data-auth-open="signin"\n  data-auth-notice="{notice}">投票</a>'
    )
    network(
        {
            SEARCH: search(card()),
            DETAIL: vote + db_detail(link()) + extra,
            BUS_DETAIL: bus_detail(),
        }
    )
    rows, errors = av.releases(CODE)
    if blocked:
        assert not rows and errors == ["JavDB 要求登录或验证"]
        assert network.calls == [SEARCH, DETAIL, BUS_DETAIL]
    else:
        assert not errors and [row["url"] for row in rows] == [MAGNET]
        assert network.calls == [SEARCH, DETAIL]


def test_javdb_checks_both_pages_deduplicates_and_strips_magnet_metadata(network):
    base32 = base64.b32encode(bytes.fromhex(HASH)).decode()
    network(
        {
            SEARCH: search(
                card("ZZZ-0051", "/v/Other"),
                card("zzz005", DB + "/v/Demo?source=fake"),
                card(),
            ),
            DETAIL: db_detail(
                link(
                    "ZZZ-005 1080p",
                    MAGNET + "&amp;dn=ZZZ-005&amp;tr=https://tracker.invalid",
                ),
                link("zzz-005-C 2160p", "magnet:?dn=ZZZ-005&xt=urn:btih:" + base32),
                link("ZZZ-005 + ABC-234", MAGNET.replace(HASH, "b" * 40)),
                link("ZZZ-005 [合集]", MAGNET.replace(HASH, "c" * 40)),
                link("ZZZ-005", MAGNET.replace(HASH, "d" * 40) + "&amp;dn=ABC-234"),
            ),
        }
    )
    rows, errors = av.releases("zzz005")
    assert not errors
    assert len(rows) == 1 and rows[0]["url"] == MAGNET
    assert rows[0]["title"] == "ZZZ-005 2160p 中字" and rows[0]["n"] == 1
    assert network.calls == [SEARCH, DETAIL]


def test_javdb_accepts_clipboard_id_and_skips_offsite_links(network):
    bad = [
        "//wrong.invalid/v/id",
        "http://javdb.com/v/id",
        "https://javdb.com@wrong.invalid/v/id",
        "/v/../bad",
        "/v/%2f%2fevil",
        "/login",
        "/v/x/y",
    ]
    network(
        {
            SEARCH: search(*(card(path=url) for url in bad), card()),
            DETAIL: '<div class="movie-panel-info"><div class="first-block">'
            '<button data-clipboard-text="zzz005"></button></div></div>'
            '<div class="magnet-name">' + link() + "</div>",
        }
    )
    assert av.releases(CODE)[0][0]["url"] == MAGNET
    assert network.calls == [SEARCH, DETAIL]


def test_javbus_inline_fallback_checks_number_after_wrong_javdb_detail(network):
    network(
        {
            SEARCH: search(card()),
            DETAIL: db_detail(link(), identifier="ZZZ-099"),
            BUS_DETAIL: bus_detail("<table><tr><td>" + link() + "</td></tr></table>"),
        }
    )
    rows, errors = av.releases(CODE)
    assert [r["url"] for r in rows] == [MAGNET] and not errors
    assert network.calls == [SEARCH, DETAIL, BUS_DETAIL]


def test_javbus_reads_only_same_origin_table_after_verified_detail(network):
    ajax = (
        BUS
        + "/ajax/uncledatoolsbyajax.php?gid=123&lang=zh&img=%2Fpics%2Fcover%2Fx.jpg&uc=0&floor=1"
    )
    network(
        {
            SEARCH: '<div class="empty-message"></div>',
            BUS_DETAIL: bus_detail(
                """<script>var gid = '123';var uc = 0;var img = '/pics/cover/x.jpg';</script>"""
            ),
            ajax: "<tr><td>"
            + link("ZZZ-005-C")
            + "</td><td>"
            + link("3GB")
            + "</td></tr>",
        }
    )
    rows, errors = av.releases(CODE)
    assert not errors and len(rows) == 1 and rows[0]["url"] == MAGNET
    assert network.calls == [SEARCH, BUS_DETAIL, ajax]


def test_javbus_canonical_not_found_then_search_alternate_spelling(network):
    network(
        {
            SEARCH: search(),
            BUS_DETAIL: httpx.Response(404),
            BUS
            + "/search/"
            + CODE: '<a class="movie-box" href="//wrong.invalid/ZZZ005"><date>ZZZ-005</date></a>'
            '<a class="movie-box" href="/ZZZ005"><date>ZZZ-005</date></a>',
            BUS + "/ZZZ005": bus_detail("<tr><td>" + link() + "</td></tr>"),
        }
    )
    assert av.releases(CODE)[0][0]["url"] == MAGNET


def test_unsupported_links_and_ambiguous_xt_do_not_create_jobs(network):
    unsafe = [
        "magnet:?xt=urn:btih:xxx",
        "magnet:?xt=urn:btih:" + "0" * 40,
        "magnet:?xt=urn:btih:" + "A" * 32,
        "magnet:?xt=urn:btih:" + "z" * 40,
        "magnet:?xt=urn:btih:" + "a" * 41,
        "https://wrong.invalid/file.torrent",
        MAGNET + "&xt=urn:btih:" + "c" * 40,
        MAGNET + "&tr=test" * 65,
        "magnet:?xt=urn:btmh:" + "f" * 40,
    ]
    network(
        {
            SEARCH: search(card()),
            DETAIL: db_detail(*(link(url=bad) for bad in unsafe)),
            BUS_DETAIL: bus_detail(),
        }
    )
    assert av.releases(CODE) == ([], [])


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"location": "https://wrong.invalid/page"}),
        httpx.Response(403),
        httpx.Response(429),
        httpx.ReadError("ZZZ-005 https://secret.invalid"),
        "<title>Just a moment...</title>" + search(card()),
        "<div>" * 140 + search(card()),
        "X" * (sources._LIMIT + 1),
    ],
    ids=[
        "redirect",
        "forbidden",
        "rate-limit",
        "read-error",
        "challenge",
        "depth",
        "size",
    ],
)
def test_failure_stops_on_challenges_and_never_echoes_private_data(network, response):
    network(
        {
            SEARCH: response,
            BUS_DETAIL: bus_detail("<tr><td>" + link() + "</td></tr>", "ZZZ-999"),
        }
    )
    rows, errors = av.releases(CODE)
    assert not rows and len(errors) == 2
    assert (
        CODE not in str(errors)
        and "https:" not in str(errors)
        and HASH not in str(errors)
    )
    assert network.calls == [SEARCH, BUS_DETAIL]


def test_info_logging_omits_private_identifiers_and_magnet_data(network, caplog):
    network({SEARCH: search(card()), DETAIL: db_detail(link())})
    with caplog.at_level(logging.INFO):
        assert av.releases(CODE)[0]
    assert all(part not in caplog.text for part in (CODE, HASH, DB, BUS))


def test_rate_limit_prevents_repeated_requests_and_allows_fallback(network):
    network(
        {
            SEARCH: httpx.Response(429, headers={"retry-after": "120"}),
            BUS_DETAIL: bus_detail("<table><tr><td>" + link() + "</td></tr></table>"),
        }
    )
    assert av.releases(CODE)[0]
    assert av.releases(CODE)[0]
    assert network.calls == [SEARCH, BUS_DETAIL, BUS_DETAIL]


def test_javdb_tries_only_distinct_exact_editions_and_stops_after_first_success(
    network,
):
    network(
        {
            SEARCH: search(
                card("ZZZ-0051", "/v/False"),
                card(),
                card(),
                card(path="/v/second"),
                card(path="/v/third"),
            ),
            DETAIL: db_detail(),
            DB + "/v/second?locale=zh": db_detail(link("ZZZ-005 中文字幕 3GB 2个文件")),
        }
    )
    rows, errors = av.releases(CODE)
    assert not errors and len(rows) == 1 and rows[0]["title"] == CODE + " 中字"
    assert network.calls == [SEARCH, DETAIL, DB + "/v/second?locale=zh"]


def test_private_provider_does_not_trust_opposite_codes_in_detail_and_magnet(network):
    network(
        {
            SEARCH: search(card()),
            DETAIL: db_detail(link(url=MAGNET + "&amp;dn=ZZZ-005A.mkv")),
            BUS_DETAIL: bus_detail("<script>var gid=1; var uc=0;</script>", "ZZZ-004"),
        }
    )
    rows, errors = av.releases(CODE)
    assert not rows and errors == ["JavBus 暂不可用或需验证"]
    assert network.calls == [SEARCH, DETAIL, BUS_DETAIL]


def test_overlong_stream_without_content_length_stops_before_final_chunk(network):
    def chunks():
        yield b"x" * sources._LIMIT
        yield b"+"
        pytest.fail("response limit was ignored")

    network(
        {
            SEARCH: httpx.Response(200, content=chunks()),
            BUS_DETAIL: bus_detail(),
        }
    )
    rows, errors = av.releases(CODE)
    assert not rows and errors == ["JavDB 暂不可用或需验证"]


@pytest.mark.parametrize("attributes", ["", ' class="box"'])
def test_compact_javdb_cards_and_heading_are_checked_independently(network, attributes):
    network(
        {
            SEARCH: (
                '<a href="/v/Other"><strong>ZZZ-006</strong></a>'
                f'<a{attributes} href="/v/Demo"><strong>ZZZ-005</strong></a>'
            ),
            DETAIL: (
                '<html><body><main><h2 class="title"><strong>zzz005</strong>'
                '<strong class="current-title">示例</strong></h2>'
                '<aside><h2 class="title"><strong>ZZZ-006</strong></h2></aside>'
                '<a href="/v/Other"><strong>ZZZ-006</strong></a>'
                '<div class="magnet-name">' + link() + "</div></main></body></html>"
            ),
        }
    )
    rows, errors = av.releases(CODE)
    assert not errors and [row["url"] for row in rows] == [MAGNET]
    assert network.calls == [SEARCH, DETAIL]


@pytest.mark.parametrize(
    "markup",
    [
        '<a href="/v/Demo"><strong>ZZZ-005</strong><strong>ZZZ-006</strong></a>',
        '<a href="/v/Demo"><strong>ZZZ-005</strong></a><a href="/v/Demo?ref=card"><strong>ZZZ-006</strong></a>',
        search(card("ZZZ-006")) + '<a href="/v/Demo"><strong>ZZZ-005</strong></a>',
        '<aside><a href="/v/Demo"><strong>ZZZ-005</strong></a></aside>',
        '<a href="https://wrong.invalid/v/Demo"><strong>ZZZ-005</strong></a>',
    ],
)
def test_compact_results_reject_mixed_ids_and_unrelated_links(network, markup):
    network({SEARCH: markup, BUS_DETAIL: bus_detail()})
    assert not av.releases(CODE)[0]
    assert network.calls == [SEARCH, BUS_DETAIL]


@pytest.mark.parametrize(
    "heading",
    [
        '<h2 class="title"><strong>ZZZ-005</strong><strong>ZZZ-006</strong></h2>',
        '<h2 class="title"><strong>ZZZ-006</strong></h2>',
        '<h2 class="title"><strong class="current-title">ZZZ-005</strong></h2>',
        '<section><h2 class="title"><strong>ZZZ-005</strong></h2></section>',
        '<h2 class="title"><a href="/v/Another"><strong>ZZZ-005</strong></a></h2>',
    ],
)
def test_recommendations_and_conflicting_detail_ids_cannot_authorize_a_release(
    network, heading
):
    network(
        {
            SEARCH: search(card()),
            DETAIL: heading + '<div class="magnet-name">' + link() + "</div>",
            BUS_DETAIL: bus_detail(),
        }
    )
    assert not av.releases(CODE)[0]
    assert network.calls == [SEARCH, DETAIL, BUS_DETAIL]


FC2 = "FC2-PPV-9876543210"
FC2_SEARCH = DB + "/search?q=" + FC2 + "&f=all&locale=zh"
SHORT_SEARCH = DB + "/search?q=9876543210&f=all&locale=zh"
EMPTY = '<div class="empty-message"></div>'


def test_one_short_fc2_query_only_after_explicit_empty_catalogue(network):
    network(
        {
            FC2_SEARCH: EMPTY,
            SHORT_SEARCH: '<a href="/v/Demo"><strong>' + FC2 + "</strong></a>",
            DETAIL: db_detail(link(FC2), identifier=FC2),
        }
    )
    assert av.releases(FC2)[0][0]["url"] == MAGNET
    assert network.calls == [FC2_SEARCH, SHORT_SEARCH, DETAIL]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403),
        httpx.Response(429),
        httpx.Response(404),
        EMPTY + '<div id="challenge-form"></div>',
        EMPTY + '<input type="password">',
        EMPTY + '<div class="g-recaptcha"></div>',
        EMPTY + search(card("ZZZ-999")),
        search(),
        search(card("ZZZ-999")),
    ],
    ids=[
        "forbidden",
        "limit",
        "missing-page",
        "challenge",
        "login",
        "captcha",
        "contradiction",
        "ambiguous",
        "unrelated",
    ],
)
def test_fc2_does_not_retry_blocked_or_ambiguous_searches(network, response):
    bus = BUS + "/" + FC2
    network({FC2_SEARCH: response, bus: bus_detail(identifier=FC2)})
    assert not av.releases(FC2)[0]
    assert network.calls == [FC2_SEARCH, bus]


def test_numeric_fc2_fallback_still_requires_full_code_in_results(network):
    bus = BUS + "/" + FC2
    network(
        {
            FC2_SEARCH: EMPTY,
            SHORT_SEARCH: search(card("9876543210")),
            bus: bus_detail(identifier=FC2),
        }
    )
    assert not av.releases(FC2)[0]
    assert network.calls == [FC2_SEARCH, SHORT_SEARCH, bus]


def test_verified_panel_ignores_recommended_titles_and_release_links(network):
    detail = (
        '<nav class="panel movie-panel-info"><div class="first-block">'
        '<span class="value">ZZZ-005</span></div></nav>'
        '<section class="related">'
        + db_detail(link(url=MAGNET.replace(HASH, "f" * 40)), identifier="ZZZ-006")
        + '</section><div class="magnet-name">'
        + link()
        + "</div>"
    )
    network({SEARCH: search(card()), DETAIL: detail})
    rows, errors = av.releases(CODE)
    assert not errors and [r["url"] for r in rows] == [MAGNET]
    assert network.calls == [SEARCH, DETAIL]


@pytest.mark.parametrize(
    "message",
    [
        '<script src="/cdn-cgi/challenge-platform/example.js"></script>',
        "請先登入",
        "验证码",
        "Too many requests",
    ],
)
def test_empty_notice_on_challenge_page_never_enables_numeric_fallback(
    network, message
):
    bus = BUS + "/" + FC2
    network({FC2_SEARCH: EMPTY + message, bus: bus_detail(identifier=FC2)})
    assert not av.releases(FC2)[0]
    assert network.calls == [FC2_SEARCH, bus]


@pytest.mark.parametrize("code", ["FC2-PPV-123", "FC2-PPV-0123456"])
def test_short_or_ambiguous_fc2_serials_do_not_authorize_a_second_query(network, code):
    search_url = DB + "/search?q=" + code + "&f=all&locale=zh"
    bus = BUS + "/" + code
    network({search_url: EMPTY, bus: bus_detail(identifier=code)})
    assert not av.releases(code)[0]
    assert network.calls == [search_url, bus]


def test_conflicting_visible_and_clipboard_detail_numbers_are_rejected(network):
    network(
        {
            SEARCH: search(card()),
            DETAIL: (
                '<div class="movie-panel-info"><div class="first-block">'
                '<span class="value" data-clipboard-text="ZZZ-005">ZZZ-006</span></div></div>'
                '<div class="magnet-name">' + link() + "</div>"
            ),
            BUS_DETAIL: bus_detail(),
        }
    )
    assert not av.releases(CODE)[0]
    assert network.calls == [SEARCH, DETAIL, BUS_DETAIL]


def test_profile_link_shortcut_revalidates_number(network, monkeypatch):
    monkeypatch.setattr(sources, "_links", {})
    sources.remember_details({CODE: "Demo"})
    network({DETAIL: db_detail(link())})
    assert av.releases(CODE)[0][0]["url"] == MAGNET
    assert network.calls == [DETAIL]
    network({DETAIL: db_detail(link(), identifier="AAA-234"), BUS_DETAIL: bus_detail()})
    assert not av.releases(CODE)[0]


def test_multi_uses_only_exact_public_index_candidates_after_access_denied(
    network, monkeypatch
):
    monkeypatch.setenv("AV_SOURCE", "multi")
    monkeypatch.setenv("AV_LIBRARY", "/private")
    csv = "https://torrents-csv.com/service/search?q=ZZZ-005&size=100"
    bay = "https://apibay.org/q.php?q=ZZZ-005"
    item = dict(name=CODE, category="505", seeders="17", info_hash=HASH)
    network(
        {
            SEARCH: httpx.Response(401),
            BUS_DETAIL: httpx.Response(
                302, headers={"location": BUS + "/doc/driver-verify?referer=secret"}
            ),
            csv: httpx.Response(200, json={"torrents": []}),
            bay: httpx.Response(
                200,
                json=[
                    dict(item, name="ZZZ-0051"),
                    dict(item, category="301"),
                    dict(item, seeders="0"),
                    item,
                ],
            ),
        }
    )
    rows, errors = av.releases(CODE)
    assert (
        not errors
        and len(rows) == 1
        and rows[0]["seeders"] == 17
        and rows[0]["url"] == MAGNET
    )
    assert network.calls == [SEARCH, BUS_DETAIL, csv, bay]
    network(
        {
            bay: httpx.Response(200, json=[]),
            KNABEN: httpx.Response(200, json={"hits": []}),
            TOKYO: rss(""),
        }
    )
    assert av.releases(CODE) == ([], ["JavDB 要求登录或验证", "JavBus 要求登录或验证"])
    assert network.calls[-2:] == [KNABEN, TOKYO]


KNABEN = "https://api.knaben.org/v2/search?q=ZZZ-005&o=seeders&s=100&xxx"
TOKYO = "https://www.tokyotosho.info/rss.php?terms=ZZZ-005&filter=15"


def rss(content):
    return httpx.Response(
        200,
        headers={"Content-Type": "application/rss+xml; charset=UTF-8"},
        text=f"<rss><channel>{content}</channel></rss>",
    )


def test_multi_recovery_skips_tried_hashes_until_a_fresh_public_match(
    network, monkeypatch
):
    monkeypatch.setenv("AV_SOURCE", "multi")
    monkeypatch.setenv("AV_LIBRARY", "/private")
    item = dict(title=CODE, category="XXX", hash="b" * 40, seeders=3, liveSeeders=7)
    fresh = MAGNET.replace(HASH, "c" * 40)

    def entry(url, title=CODE, category="JAV"):
        return (
            f"<item><category>{category}</category><title>{title}</title>"
            f'<description><![CDATA[<a href="{url}">Magnet Link</a>]]></description></item>'
        )

    network(
        {
            SEARCH: search(card()),
            DETAIL: db_detail(link()),
            BUS_DETAIL: bus_detail(),
            "https://torrents-csv.com/service/search?q=ZZZ-005&size=100": httpx.Response(
                200, json={"torrents": [dict(name=CODE, infohash=HASH)]}
            ),
            "https://apibay.org/q.php?q=ZZZ-005": httpx.Response(200, json=[]),
            KNABEN: httpx.Response(
                200,
                json={
                    "hits": [
                        None,
                        dict(item, category="Other"),
                        dict(item, unsafe=True),
                        dict(item, banned=True),
                        dict(item, private=True),
                        dict(item, title=CODE + "1"),
                        item,
                    ]
                },
            ),
            TOKYO: rss(
                entry(MAGNET, category="Batch")
                + entry(MAGNET, title=CODE + "1")
                + entry(MAGNET + "&dn=ZZZ-123")
                + entry("https://invalid.example")
                + entry(fresh + "&amp;tr=https://invalid.example")
            ),
        }
    )
    rows, errors = av.releases(CODE, {HASH})
    assert not errors and len(rows) == 1 and rows[0]["seeders"] == 7
    assert network.calls[-1] == KNABEN
    rows, errors = av.releases(CODE, {HASH, "b" * 40})
    assert not errors and [row["url"] for row in rows] == [fresh]
    assert network.calls[-2:] == [KNABEN, TOKYO]
    network(
        {
            KNABEN: httpx.Response(200, json={}),
            TOKYO: httpx.Response(200, text="sign in"),
        }
    )
    assert av.releases(CODE, {HASH}) == (
        [],
        ["Knaben 暂不可用", "Tokyo Toshokan 暂不可用"],
    )


@pytest.mark.parametrize(
    "body", ["<rss>", "<html/>", "<rss/>", "<!DOCTYPE rss><rss><channel/></rss>"]
)
def test_tokyo_rejects_untrusted_or_malformed_feeds(body):
    with pytest.raises(ValueError):
        candidates.from_tokyo(body, CODE)


def test_restart_keeps_opaque_ids_only_and_revalidates_details(
    network, monkeypatch, tmp_path
):
    path = tmp_path / "private.details.json"
    monkeypatch.setattr(sources, "_link_file", None)
    monkeypatch.setattr(sources, "_links", {})
    sources.load_details(path)
    sources.remember_details({CODE: "Demo", "AAA-001": "../invalid"})
    assert path.stat().st_mode & 0o777 == 0o600
    assert CODE not in path.read_text() and "invalid" not in path.read_text()
    sources._links.clear()
    sources.load_details(path)
    network({DETAIL: db_detail(link())})
    assert av.releases(CODE)[0] and network.calls == [DETAIL]
    network({DETAIL: db_detail(link(), identifier="AAA-002"), BUS_DETAIL: bus_detail()})
    assert not av.releases(CODE)[0]
    path.write_text("bad json")
    sources.load_details(path)
    assert not sources._links
