"""The optional private index never participates in public title discovery."""

import json
import logging

import httpx
import pytest

from subscriptions.engine import initial
from subscriptions.video import av, catalogue, library, resources, service, state
from subscriptions.video.av import sources
from subscriptions.video.model import parse_show, video_input

CODE = "ZZZ-005"
HASH = "ab" * 20
RAW = "publisher-name"
TOKEN = "test-secret"
LINK = "magnet:?xt=urn:btih:" + HASH


def entry(**changes):
    return dict(name=CODE + " " + RAW, infohash=HASH, seeders=2) | changes


@pytest.fixture
def index(monkeypatch, tmp_path):
    target = tmp_path.resolve() / library.PRIVATE
    target.mkdir()
    (target / library.MARKER).touch()
    monkeypatch.setenv("AV_LIBRARY", str(target))
    monkeypatch.setenv("AV_SOURCE", "torrents-csv")
    monkeypatch.setenv("PROWLARR_URL", "https://index.invalid")
    monkeypatch.setenv("PROWLARR_API_KEY", TOKEN)
    monkeypatch.setenv("PREVIEW", "1")
    monkeypatch.setenv("AV_PREVIEW", "1")

    def reject(*args, **kwargs):
        pytest.fail("Unexpected call outside the private transport")

    def route(request):
        assert request.method == "GET"
        assert request.url.scheme == "https"
        assert request.url.host == "torrents-csv.com"
        assert request.url.path == "/service/search"
        assert list(request.url.params) == ["q", "size"]
        assert request.url.params["size"] == "100"
        assert request.headers["accept"] == "application/json"
        assert not {"authorization", "x-api-key", "cookie", "referer"} & set(
            request.headers
        )
        assert TOKEN not in str(request.url) + str(request.headers)
        assert 0 < request.extensions["timeout"]["connect"] <= 4
        assert 0 < request.extensions["timeout"]["read"] <= 8
        route.trace = request.extensions["trace"]
        route.calls.append(request.url.params["q"])
        if isinstance(route.reply, Exception):
            raise route.reply
        if isinstance(route.reply, httpx.Response):
            return route.reply
        return httpx.Response(200, json={"torrents": route.reply})

    route.calls = []
    route.reply = [entry()]
    route.target = target
    monkeypatch.setattr(catalogue, "search", reject)
    monkeypatch.setattr(resources, "releases", reject)
    monkeypatch.setattr(resources, "_search", reject)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reject)
    monkeypatch.setattr(sources, "_transport", httpx.MockTransport(route))
    monkeypatch.setattr(sources, "_retry_at", {})
    return route


def test_private_index_only_on_review_and_never_caches_or_logs_release_data(
    index, caplog
):
    index.reply = [
        entry(name=CODE + " " + RAW + " 2160p", seeders=0, infohash="d" * 40),
        entry(
            name=CODE + " 1080p-C " + RAW,
            infohash=HASH.upper(),
            downloadUrl="https://not-used.invalid",
        ),
        entry(name=CODE + " 4k", seeders=0),
        entry(name=CODE + " 1080p", seeders=4),
    ]
    scan = service.Scan(releases={"movie": "unchanged"})
    with caplog.at_level(logging.INFO):
        [found] = service.discover("av", "ＺＺＺ００５")
        assert not index.calls
        assert found["source"] == service.sources()["av"] == "Torrents.csv"
        assert "Prowlarr" in service.sources()["series"]
        show = video_input(found)
        result = service.review(show, {}, {}, set(), scan, preview=True)
    assert index.calls == [CODE]
    assert scan.releases == {"movie": "unchanged"}
    assert not result.errors and len(result.rows) == 2
    assert result.picks[1]["title"] == CODE + " 1080p 中字"
    assert result.picks[1]["url"] == LINK
    assert result.picks[1]["seeders"] == 2
    assert result.rows[1]["reason"] == "暂无做种"
    status = result.status(show, set())
    assert status["selected"] and not status["decisions"]
    assert RAW not in str(result) and "not-used" not in str(result)
    for secret in (CODE, RAW, HASH, LINK, TOKEN, "torrents-csv.com"):
        assert secret not in caplog.text
        assert secret not in json.dumps(status)


def test_switching_source_updates_views_without_changing_saved_identity(
    index, monkeypatch
):
    stored = initial()
    [found] = service.discover("av", CODE)
    row = video_input(found).model_dump()
    stored["shows"]["id"] = row
    for value, label in (
        ("javdb-javbus", "JavDB / JavBus"),
        ("torrents-csv", "Torrents.csv"),
    ):
        monkeypatch.setenv("AV_SOURCE", value)
        assert service.sources()["av"] == label
        assert parse_show(row).model_dump() == row
        for compact in (False, True):
            assert (
                state.public_state(stored, compact=compact)["shows"]["id"]["source"]
                == label
            )
        assert row["source"] == "JavDB / JavBus"
    assert not index.calls


def test_preview_flag_without_mounted_private_library_cannot_authorize_lookup(
    index, monkeypatch
):
    [found] = service.discover("av", CODE)
    show = video_input(found)
    (index.target / library.MARKER).unlink()
    assert service.review(show, {}, {}, set(), service.Scan(), preview=True).errors
    monkeypatch.delenv("AV_LIBRARY")
    assert not av.releases(CODE)[0]
    assert service.review(show, {}, {}, set(), service.Scan(), preview=True).errors
    monkeypatch.delenv("AV_PREVIEW")
    assert "av" not in service.sources()
    with pytest.raises(ValueError):
        service.discover("av", CODE)
    assert not index.calls


@pytest.mark.parametrize(
    "query", ["123456", "zzz-005/movie", "ZZZ005 AAA-001", "ZZZ005 4k", CODE + "?foo=1"]
)
def test_invalid_queries_never_reach_index(index, query):
    assert av.releases(query) == ([], ["无效的订阅番号"])
    assert not index.calls


def test_full_fc2_identifier_no_secondary_lookup_when_empty(index):
    index.reply = []
    assert av.releases("fc2.7654321") == ([], [])
    assert index.calls == ["FC2-PPV-7654321"]


def test_unknown_source_does_not_fall_back_or_echo_the_setting(index, monkeypatch):
    monkeypatch.setenv("AV_SOURCE", TOKEN)
    assert av.releases(CODE) == ([], [sources.CONFIG_ERROR])
    assert TOKEN not in service.sources()["av"]
    assert not index.calls


def test_mismatches_unsafe_names_or_invalid_index_fields_are_dropped(index):
    index.reply = [None, {}, "x"]
    index.reply += [
        entry(name=name)
        for name in (
            "ZZZ-0050",
            "ZZZ-005 ABC-333",
            "ZZZ-005-CD1",
            "ZZZ-005 preview",
            "ZZZ-005 [合集]",
            "ZZZ-005 sample",
            "ZZZ-005.rar",
            CODE + " " * 520,
            "ZZZ-005 magnet:?",
            CODE + " https://example.invalid",
            CODE + " passkey=private",
        )
    ]
    index.reply += [
        entry(infohash=digest)
        for digest in (None, 0, "0" * 40, "g" * 40, HASH + "&tr=x", LINK)
    ]
    index.reply += [entry(seeders=n) for n in (True, -1, "12", 2**31)]
    index.reply += [
        entry(private=True),
        entry(privacy="private"),
        entry(protocol="usenet"),
    ]
    assert av.releases(CODE) == ([], [])
    assert index.calls == [CODE]


def test_bounds_candidates_and_deduplicates_by_hash(index):
    index.reply = [entry(infohash=f"{n:040x}", seeders=n) for n in range(1, 130)]
    rows, errors = av.releases(CODE)
    assert not errors and len(rows) == 32
    assert rows[0]["seeders"] == 100 and rows[-1]["seeders"] == 69
    assert index.calls == [CODE]


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(302, headers={"Location": "https://redirect.invalid/" + CODE}),
        httpx.Response(404),
        httpx.Response(403),
        httpx.Response(200, text="<html>" + RAW),
        httpx.Response(200, json=["invalid"]),
        httpx.Response(200, json={"torrents": {}}),
        httpx.Response(200, headers={"content-type": "application/json"}, content=RAW),
        httpx.Response(
            200,
            headers={"content-length": str(sources._LIMIT + 1)},
            json={"torrents": []},
        ),
        httpx.ReadTimeout(f"{TOKEN}/{CODE}/{HASH}"),
    ],
)
def test_failure_is_safe_and_never_switches_sites(index, caplog, reply):
    index.reply = reply
    with caplog.at_level(logging.INFO):
        rows, errors = av.releases(CODE)
    assert not rows and errors == [sources.INDEX_ERROR]
    assert state.hint("av", dict(errors=errors), "异常") == sources.INDEX_ERROR
    assert index.calls == [CODE]
    assert all(
        x not in caplog.text + str(errors) for x in (RAW, TOKEN, CODE, HASH, "https://")
    )


def test_private_index_backoff_does_not_try_another_host(index):
    index.reply = httpx.Response(429, headers={"retry-after": "60"})
    for _ in range(2):
        assert av.releases(CODE) == ([], [sources.INDEX_ERROR])
    assert index.calls == [CODE]


def test_index_size_limit_applies_without_content_length(index):
    def chunks():
        yield b" " * sources._LIMIT
        yield b"+"
        pytest.fail("stream continued beyond the response limit")

    index.reply = httpx.Response(
        200, headers={"content-type": "application/json"}, content=chunks()
    )
    assert av.releases(CODE) == ([], [sources.INDEX_ERROR])
    assert index.calls == [CODE]


def test_transport_diagnostics_cannot_echo_the_private_query(index):
    index.reply = []
    assert av.releases(CODE) == ([], [])
    kwargs = {"request": object()}
    index.trace("http11.receive_response_headers.started", kwargs)
    assert "request" in kwargs
    headers = [(b"location", ("/?q=" + CODE).encode())]
    result = {"return_value": (b"HTTP/1.1", 302, b"", headers)}
    index.trace("http11.receive_response_headers.complete", result)
    assert not result and headers
    error = {"exception": httpx.ReadError(CODE)}
    index.trace("http11.receive_response_headers.failed", error)
    assert not error


def test_ordinary_review_skips_local_completed_and_busy_items(index):
    [found] = service.discover("av", CODE)
    show = video_input(found)
    scan = service.Scan()
    assert not service.review(show, {}, {"1": {}}, set(), scan).picks
    assert not service.review(show, {}, {}, {1}, scan).picks
    file = index.target / (CODE + ".mkv")
    file.write_bytes(b"synthetic")
    assert service.review(show, {}, {}, set(), scan).have == {1}
    assert not index.calls
    file.unlink()
    assert service.review(show, {}, {}, set(), service.Scan()).picks
    assert index.calls == [CODE]
