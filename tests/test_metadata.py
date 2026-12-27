"""Subscription boundary tests. Set MYMEDIA_TEST_METADATA_BIN for a real Rust process."""

import json
import os
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from runtime import running

from subscriptions import app, management, providers
from subscriptions.engine import Engine
from subscriptions.model import Show
from subscriptions.people import _wikidata, public
from subscriptions.video import catalogue
from subscriptions.video.catalogue import request, seasons, series, wikidata


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    monkeypatch.delenv("MYMEDIA_METADATA_TMDB", raising=False)
    monkeypatch.setenv("MYMEDIA_METADATA_URL", "http://metadata:8789/")
    monkeypatch.setenv("MYMEDIA_METADATA_TOKEN", "internal-only")
    monkeypatch.setattr(request, "_retry_at", {})


@pytest.mark.parametrize(
    "url",
    [
        "ftp://test",
        "https://u@test",
        "https://test/api",
        "http://test?x=1",
        "http://[",
        "http://test:bad",
        "https://test#token",
        "https://host:0",
        "https://a b",
        "http:///",
    ],
)
def test_rejects_invalid_root(configured, monkeypatch, url):
    monkeypatch.setenv("MYMEDIA_METADATA_URL", url)
    with pytest.raises(ValueError, match="地址和令牌"):
        catalogue.search("series", "Orbit")


def test_never_passes_external_key_or_follows_redirect(configured, monkeypatch):
    calls = []

    def handler(req):
        calls.append(req)
        assert str(req.url) == "http://metadata:8789/v1/search"
        assert req.headers["authorization"] == "Bearer internal-only"
        assert json.loads(req.content) == dict(
            kind="movie", provider="tmdb", query="Orbit", language="zh-CN"
        )
        return httpx.Response(302, headers={"Location": "https://other/"})

    monkeypatch.setenv("TMDB_API_KEY", "other-secret")
    monkeypatch.setattr(request, "_transport", httpx.MockTransport(handler))
    with pytest.raises(ValueError, match="302"):
        catalogue.search("movie", "Orbit")
    assert len(calls) == 1
    with pytest.raises(ValueError, match="不支持"):
        request.get("tmdb", "/unknown")
    monkeypatch.delenv("MYMEDIA_METADATA_TOKEN")
    with pytest.raises(ValueError, match="令牌"):
        catalogue.search("series", "Orbit")
    assert len(calls) == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"notes": ["unavailable"], "candidates": []},
        {"notes": [], "candidates": {}},
        {"candidates": [{"provider": "tvmaze", "id": "8"}]},
        {"candidates": [{"provider": "wikidata", "id": "8"}]},
        {"candidates": [None]},
        {},
    ],
)
def test_bad_or_incomplete_results_fail_closed(configured, monkeypatch, payload):
    monkeypatch.setattr(
        request,
        "_transport",
        httpx.MockTransport(lambda _: httpx.Response(200, json=payload)),
    )
    with pytest.raises(ValueError):
        catalogue.search("movie", "Orbit")


def test_retry_and_optional_missing(configured, monkeypatch):
    responses = iter([httpx.Response(404), httpx.Response(429), httpx.Response(200)])
    monkeypatch.setattr(
        request, "_transport", httpx.MockTransport(lambda _: next(responses))
    )
    assert request.remote("subscriptions", {}, optional=True) is None
    for _ in range(2):
        with pytest.raises(ValueError, match="过于频繁"):
            catalogue.search("series", "Orbit")


def test_subscription_uses_original_title_and_local_validation(configured, monkeypatch):
    def handler(req):
        assert json.loads(req.content)["provider"] == "wikidata"
        return httpx.Response(
            200,
            json={
                "candidates": [
                    dict(
                        provider="wikidata",
                        id="Q12",
                        title="星",
                        original_title="Orbit",
                        year=1800,
                        cover_url="https://unknown",
                    )
                ],
                "notes": [],
            },
        )

    monkeypatch.setattr(request, "_transport", httpx.MockTransport(handler))
    (row,) = catalogue.search("movie", "Orbit")
    assert (row["ref"], row["originalTitle"], row["image"], row["year"]) == (
        "wikidata:Q12",
        "Orbit",
        "",
        0,
    )


def claim(value):
    return [{"mainsnak": {"datavalue": {"value": value}}}]


def fixtures(path, params):
    show = dict(
        id=21,
        name="Orbit",
        premiered="2020-01-01",
        externals={"imdb": "tt1234567"},
        _embedded={"seasons": [dict(id=2, number=1)]},
    )
    anime = dict(type=2, id=37, name="Orbit", name_cn="星", eps_count=12)
    if path in ("/TVmaze/search/shows", "/tvmaze/search/shows"):
        return [] if params["q"] == ["星"] else [dict(show=show)]
    if path == "/wikidata/w/api.php":
        if params["action"] == ["query"]:
            return {"query": {"search": [{"title": "Q8"}]}}
        return {
            "entities": {
                "Q8": dict(
                    id="Q8",
                    labels={"zh": {"value": "星"}},
                    claims={
                        "P31": claim({"id": "Q5398426"}),
                        "P345": claim("tt1234567"),
                    },
                )
            }
        }
    if path == "/Wikidata/w/api.php":
        return {"query": {"search": [{"title": "Q9"}]}}
    if path == "/Wikidata/wiki/Special:EntityData/Q9.json":
        return {
            "entities": {
                "Q9": dict(
                    id="Q9",
                    labels={"zh": {"value": "星"}, "en": {"value": "Orbit"}},
                    claims={"P31": claim({"id": "Q11424"})},
                )
            }
        }
    return {
        "/tvmaze/shows/21": show,
        "/tvmaze/seasons/2/episodes": [],
        "/tvmaze/search/people": [{"person": dict(id=7, name="Alex")}],
        "/tvmaze/people/7/castcredits": [],
        "/tvmaze/people/7/guestcastcredits": [],
        "/TMDB/3/search/movie": {
            "results": [
                dict(
                    id=42, title="星", original_title="Orbit", release_date="2021-09-12"
                ),
                dict(id=43, title="Private", adult=True),
            ]
        },
        "/tmdb/search/person": {"results": [dict(id=9, name="Alex")]},
        "/tmdb/person/9": dict(id=9, movie_credits={"cast": []}),
        "/tmdb/tv/22": dict(id=22, seasons=[dict(id=4, season_number=1)]),
        "/tmdb/tv/22/season/1": dict(id=4, season_number=1, episodes=[]),
        "/bangumi/subjects/37": {"id": 37, "eps": 12},
        "/bangumi/v0/episodes": {"data": [{"sort": 1, "airdate": "2020-01-01"}]},
        "/bangumi/v0/subjects/37/subjects": [{"id": 38, "relation": "续集", "type": 2}],
        "/bangumi/subjects/38": {"id": 38, "platform": "TV"},
        "/bangumi/calendar": [{"items": [anime]}],
        "/bangumi/search/subject/Orbit": {"list": [anime]},
    }[path]


@pytest.fixture
def rust(configured, monkeypatch):
    binary = os.getenv("MYMEDIA_TEST_METADATA_BIN")
    if not binary:
        pytest.skip("Rust integration requires MYMEDIA_TEST_METADATA_BIN")
    calls = []

    class Upstream(BaseHTTPRequestHandler):
        def do_GET(self):
            parts = urlsplit(self.path)
            calls.append((parts.path, self.headers.get("authorization")))
            if parts.path == "/tvmaze/lookup/shows":
                self.send_response(301)
                self.send_header("Location", "https://api.tvmaze.com/shows/21")
                self.end_headers()
                return
            data = fixtures(parts.path, parse_qs(parts.query))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        env = dict(
            os.environ,
            MYMEDIA_BIND="127.0.0.1:0",
            MYMEDIA_FIXTURE_PORT=str(server.server_port),
            MYMEDIA_TMDB_API_KEY="fixture",
            NO_PROXY="127.0.0.1",
        )
        with subprocess.Popen(
            [binary], env=env, stderr=subprocess.PIPE, text=True
        ) as child:
            try:
                address = child.stderr.readline().strip().split()[-1]
                assert address.startswith("127.0.0.1:")
                monkeypatch.setenv("MYMEDIA_METADATA_URL", "http://" + address)
                yield calls
                assert all(token != "Bearer internal-only" for _, token in calls)
            finally:
                child.terminate()
                server.shutdown()
                worker.join()


def test_live_public_catalogues_and_chinese_aliases(rust):
    assert catalogue.search("series", "Orbit", 2)[0]["season"] == 2
    assert catalogue.search("series", "星")[0]["ref"] == "tvmaze:21"
    assert catalogue.search("movie", "星")[0]["originalTitle"] == "Orbit"
    assert catalogue.season_info("tvmaze:21", 1) == (0, [])
    assert public.search("series", "actor", "Alex")[0]["ref"] == "tvmaze:7"
    assert public.credits("series", "actor", "tvmaze:7") == []
    assert providers.bangumi("Orbit")[0]["bgm"] == 37
    assert providers.bangumi("")[0]["total"] == 12
    assert "/tvmaze/lookup/shows" in dict(rust)


def test_reference_season_contract_with_partial_and_mixed_results(
    monkeypatch, tmp_path
):
    with pytest.raises(ValueError, match="剧集编号"):
        app.command("seasons", {"ref": "tvmaze:0"})
    with pytest.raises(ValueError, match="请选择电视剧"):
        app.command("saveSeasons", {"show": {"kind": "movie"}})
    monkeypatch.setattr(seasons, "get", lambda *a, **kw: {"id": 12})
    with pytest.raises(ValueError, match="格式无效"):
        app.command("seasons", {"ref": "tvmaze:12"})
    engine = Engine(str(tmp_path / "state.json"))
    management.save(engine, "", dict(kind="movie", ref="tmdb:12", title="海岸"))
    show = dict(kind="series", ref="tvmaze:12", title="海岸")
    assert management.save_seasons(engine, show, [1]) == 1
    assert len(engine.state["shows"]) == 2


def test_rust_service_with_metadata(rust, tmp_path):
    binary = os.getenv("MYMEDIA_TEST_SUBSCRIPTIONS_BIN")
    if not binary:
        pytest.skip("Rust service integration requires MYMEDIA_TEST_SUBSCRIPTIONS_BIN")
    env = dict(
        PATH=os.environ["PATH"],
        STATE=str(tmp_path / "state.json"),
        TOKEN="test-subscriptions-only",
        PREVIEW="1",
        MYMEDIA_BIND="127.0.0.1:0",
        MYMEDIA_METADATA_URL=os.environ["MYMEDIA_METADATA_URL"],
        MYMEDIA_METADATA_TOKEN=os.environ["MYMEDIA_METADATA_TOKEN"],
    )
    with running(binary, env) as post:
        [show] = post("discover", dict(kind="series", q="Orbit", season=2))
        assert show["ref"] == "tvmaze:21" and show["season"] == 2
        [alias] = post("discover", dict(kind="series", q="星"))
        assert alias["ref"] == show["ref"] and alias["title"] == "星"
        assert (
            post("seasons", {"ref": show["ref"]})
            == app.command("seasons", {"ref": show["ref"]})
            == {"seasons": [1]}
        )
        post("seasons", {"ref": "tvmaze:0"}, 400)
        post("saveSeasons", {"show": {"kind": "movie"}}, 400)
        assert post("saveSeasons", {"show": show, "seasons": [1]}) == {
            "ok": True,
            "added": 1,
        }
        assert post("saveSeasons", {"show": show, "seasons": [1]}) == {
            "ok": True,
            "added": 0,
        }
        [film] = post("discover", dict(kind="movie", q="星"))
        assert film["ref"] == "wikidata:Q9" and film["originalTitle"] == "Orbit"


def test_live_central_tmdb_and_authorization(rust, monkeypatch):
    monkeypatch.setenv("MYMEDIA_METADATA_TMDB", "1")
    (row,) = catalogue.search("movie", "Orbit")
    assert (row["ref"], row["originalTitle"], row["year"]) == ("tmdb:42", "Orbit", 2021)
    assert public.search("movie", "actor", "Alex")[0]["ref"] == "tmdb:9"
    assert public.credits("movie", "actor", "tmdb:9") == []
    assert catalogue.season_info("tmdb:22", 1) == (0, [])
    assert "/tmdb/tv/22/season/1" in dict(rust)
    count = len(rust)
    monkeypatch.setenv("MYMEDIA_METADATA_TOKEN", "wrong")
    with pytest.raises(ValueError, match="401"):
        catalogue.search("movie", "Orbit")
    assert len(rust) == count


def replies(monkeypatch, *bodies):
    pending = iter(bodies)
    monkeypatch.setattr(
        request,
        "_transport",
        httpx.MockTransport(lambda req: httpx.Response(200, json=next(pending))),
    )


def test_lookup_rejects_invalid_ids_and_caps_alias_fanout(configured, monkeypatch):
    replies(monkeypatch, {"id": True})
    assert not series._lookup("imdb", "tt1234567")
    assert not list(catalogue._tvmaze([({"id": False}, "bad", 0)]))
    assert not list(wikidata.entities('"', ""))
    entries = [
        dict(
            id=f"Q{i}",
            labels={"zh": {"value": "星"}},
            claims={"P31": claim({"id": "Q5398426"}), "P8600": claim(str(i))},
        )
        for i in range(1, 4)
    ]
    hits = {"query": {"search": [{"title": f"Q{i}"} for i in range(1, 5)]}}
    replies(
        monkeypatch,
        hits,
        {"entities": {x["id"]: x for x in entries}},
        dict(id=1, name="a"),
        dict(id=2, name="b"),
    )
    assert [s["id"] for s, _, _ in series.localized("星")] == [1, 2]


def test_direct_time_budget_slots_and_imdb_body(monkeypatch):
    monkeypatch.delenv("MYMEDIA_METADATA_URL", raising=False)
    replies(monkeypatch, {"id": 1}, [])
    assert request.get("tvmaze", "/lookup/shows", imdb="tt1234567") == {"id": 1}
    with pytest.raises(ValueError, match="超时"):
        request._read("tvmaze", httpx.Response(200, json=[]), request.monotonic() - 13)
    monkeypatch.setattr(request._slots, "acquire", lambda **kw: False)
    with pytest.raises(ValueError, match="繁忙"):
        request.get("tvmaze", "/search/shows")


def test_season_identity_and_eviction(configured, monkeypatch):
    monkeypatch.setattr(
        seasons, "_recent", {("tmdb:" + str(n + 100), 1): (0, {}) for n in range(32)}
    )
    replies(
        monkeypatch,
        {"id": 9},
        {"id": 1, "seasons": [dict(season_number=1)], "season/1": {"season_number": 2}},
        {"id": 2, "_embedded": {"seasons": [dict(number=1, id=None)]}},
        {"id": 33, "seasons": []},
    )
    for ref, why in [
        ("tmdb:1", "剧集编号"),
        ("tmdb:1", "季号"),
        ("tvmaze:2", "季编号"),
    ]:
        with pytest.raises(ValueError, match=why):
            catalogue.season_info(ref, 1)
    assert catalogue.episode_names("tmdb:33", 1) == {}
    assert len(seasons._recent) == 32 and ("tmdb:100", 1) not in seasons._recent
    with pytest.raises(ValueError, match="剧集编号"):
        catalogue.episode_names(None, 1)
    row = dict(
        id=2,
        _links=dict(
            show=dict(href="https://api.tvmaze.com/shows/2"),
            self=dict(href="https://api.tvmaze.com/episodes/3"),
        ),
    )
    assert seasons._episode_id(row, 2, False) is None


def test_people_skip_bad_rows_and_keep_identity(configured, monkeypatch):
    replies(
        monkeypatch,
        [dict(person=dict(id=True)), dict(person=dict(id=2, name=""))],
        [{}],
        [
            dict(
                _links=dict(show=dict(href="https://api.tvmaze.com/shows/2")),
                _embedded={"show": {"id": 2}},
            )
        ],
        [{"self": True}],
        dict(id=3),
        dict(id=2, movie_credits=dict(cast=[dict(id=1, title=" ")])),
    )
    assert not public.search("series", "actor", "Alex")
    with pytest.raises(ValueError, match="人物资料"):
        public.search("series", "actor", "Alex")
    with pytest.raises(ValueError, match="剧集编号"):
        public.credits("series", "actor", "tvmaze:1")
    assert not public.credits("movie", "actor", "tmdb:2")
    assert not list(_wikidata.search(None, '"'))
    assert not _wikidata._localized({}, "labels")


def test_calendar_routes_and_direct_fallback(monkeypatch):
    monkeypatch.delenv("MYMEDIA_METADATA_URL", raising=False)
    monkeypatch.setattr(providers, "localize", lambda rows: rows)
    anime = dict(id=2, type=2, name="Orbit")

    def fetch(url):
        return json.dumps(
            {"list": [anime]} if "search" in url else [{"items": [anime]}]
        )

    def fail(*args):
        raise ValueError

    monkeypatch.setattr(providers, "fetch", fetch)
    monkeypatch.setattr(providers.anibt, "search", lambda q: [{"title": q}])
    assert providers.discover("anime", "Orbit") == [dict(title="Orbit")]
    with pytest.raises(ValueError):
        providers.discover("bad", "")
    with pytest.raises(ValueError):
        providers.anime_search("x" * 121)
    monkeypatch.setattr(providers.anibt, "search", fail)
    assert providers.anime_search("Orbit")[0]["bgm"] == 2
    now = providers.china_now()
    quarter = now.year * 4 + (now.month - 1) // 3
    monkeypatch.setattr(
        providers.calendar,
        "load",
        lambda fallback, feed: [dict(fallback()[0], episode=5)],
    )
    monkeypatch.setattr(
        providers.calendar, "season", lambda n: [dict(bgm=2), dict(bgm=3)]
    )
    assert providers.discover("anime", "", quarter) == [
        dict(bgm=2, episode=5),
        dict(bgm=3),
    ]
    assert providers.discover("anime", "", quarter - 1) == [dict(bgm=2), dict(bgm=3)]
    monkeypatch.setattr(providers.calendar, "load", fail)
    assert providers.discover("anime", "", quarter) == [dict(bgm=2), dict(bgm=3)]
    monkeypatch.setattr(
        providers.calendar,
        "load",
        lambda *a: [dict(bgm=2, title="星", originalTitle="Orbit")],
    )
    monkeypatch.setattr(providers.calendar, "season", fail)
    monkeypatch.setattr(providers, "fetch", fail)
    assert providers.anime_search("orbit")[0]["title"] == "星"
    with pytest.raises(ValueError, match="没有匹配"):
        providers.anime_search("Rain")


@pytest.mark.parametrize("remote", [True, False])
def test_live_bangumi_scheduling_and_renewal(rust, tmp_path, monkeypatch, remote):
    if not remote:
        monkeypatch.delenv("MYMEDIA_METADATA_URL")

        def fetch(url, **options):
            path = urlsplit(url).path
            if path.endswith("/37") or path.endswith("/38"):
                path = path.removeprefix("/v0")
            return json.dumps(fixtures("/bangumi" + path, {}))

        monkeypatch.setattr(providers, "fetch", fetch)
    engine = Engine(tmp_path / "anime.json")
    show = Show(title="Orbit", bgm=37, feeds=[{"url": providers.feed(37)}], renew=True)
    engine.state["shows"]["a"] = show.model_dump()
    engine.metadata("a", show)
    assert engine.state["status"]["a"]["aired"] == [1]
    assert show.total == 12
    assert sorted((s["bgm"], s["season"]) for s in engine.state["shows"].values()) == [
        (37, 1),
        (38, 2),
    ]
    assert bool(rust) == remote
