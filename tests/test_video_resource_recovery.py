"""Offline degradation and cache contracts for the selected public video index."""

import json
from socket import gaierror
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from subscriptions import io, recovery
from subscriptions.engine import Engine
from subscriptions.video import library, resources, service
from subscriptions.video.model import Video

SECRET = "private-header-only"
URL = "https://selected.invalid"
INDEX = dict(id=7, enable=True, protocol="torrent", privacy="public")
MOVIE = dict(
    title="Coast (2022)", infoHash="a" * 40, seeders=4, protocol="torrent", indexerId=7
)


@pytest.fixture
def movie():
    return Video(
        kind="movie", title="海岸", originalTitle="Coast", year=2022, ref="tmdb:42"
    )


@pytest.fixture
def index(monkeypatch):
    fixture = SimpleNamespace(
        now=100, indexes=[INDEX], requests=[], replies=[], timeouts=[]
    )
    monkeypatch.setenv("PROWLARR_URL", URL)
    monkeypatch.setenv("PROWLARR_API_KEY", SECRET)
    monkeypatch.setattr(resources, "_indexers_cache", None)
    monkeypatch.setattr(resources, "monotonic", lambda: fixture.now)

    def respond(query, ids):
        fixture.requests.append((query, ids))
        item = fixture.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item() if callable(item) else item

    def request(_, req):
        assert req.url.host == "selected.invalid"
        assert req.headers["X-Api-Key"].startswith(SECRET)
        assert SECRET not in str(req.url)
        if req.url.path.endswith("/indexer"):
            fixture.requests.append(("indexers", ()))
            if isinstance(fixture.indexes, httpx.Response):
                return fixture.indexes
            return httpx.Response(200, json=fixture.indexes)
        assert req.url.path.endswith("/search")
        fixture.timeouts.append(req.extensions["timeout"]["read"])
        ids = tuple(map(int, req.url.params.get_list("indexerIds")))
        assert ids and set(ids) <= {
            item["id"]
            for item in fixture.indexes
            if item.get("enable") and item.get("privacy") == "public"
        }
        item = respond(req.url.params["query"], ids)
        return (
            item if isinstance(item, httpx.Response) else httpx.Response(200, json=item)
        )

    def public(url):
        assert not resources.prowlarr()
        assert urlsplit(url).hostname == "torrents-csv.com"
        item = respond(parse_qs(urlsplit(url).query)["q"][0], ())
        return (
            item if isinstance(item, bytes) else json.dumps({"torrents": item}).encode()
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", request)
    monkeypatch.setattr(resources, "fetch", public)
    yield fixture
    assert not fixture.replies


@pytest.mark.parametrize("public", [False, True])
def test_alias_outage_still_allows_a_verified_alternative_and_switch_candidates(
    index, movie, monkeypatch, public
):
    if public:
        monkeypatch.delenv("PROWLARR_URL")
        monkeypatch.delenv("PROWLARR_API_KEY")
    index.replies = [
        httpx.ReadTimeout(SECRET),
        [
            dict(MOVIE, title="海岸 (2022)"),
            dict(MOVIE, infoHash="b" * 40, seeders=None),
            dict(MOVIE, infoHash="c" * 40, title="Coast (2021)"),
            dict(MOVIE, infoHash="d" * 40, tmdbId=12),
        ],
    ]
    scan = service.Scan()
    for _ in range(2):
        review = service.review(movie, {}, {}, set(), scan, preview=True)
        assert not review.errors and set(review.picks) == {1}
        assert {row["url"][-40:] for row in review.rows} == {"a" * 40, "b" * 40}
    assert [query for query, _ in index.requests if query != "indexers"] == [
        "Coast",
        "海岸",
    ]
    assert SECRET not in repr(scan)


def test_failed_groups_stay_public_and_reject_conflicts_across_replies(index):
    show = Video(
        kind="series", title="Harbor", season=2, total=4, ref="tvmaze:5", year=2020
    )
    index.indexes += [
        dict(INDEX, id=11),
        dict(INDEX, id=15, enable=False),
        dict(INDEX, id=17),
        dict(INDEX, id=19, privacy="private"),
    ]
    episode = dict(MOVIE, title="Harbor.S02E01", tvMazeId=5, categories=[{"id": 5040}])
    index.replies = [
        httpx.Response(502, content=SECRET.encode()),
        [
            episode,
            dict(episode, infoHash="b" * 40, seeders=0),
            dict(episode, indexerId=17, infoHash="d" * 40),
        ],
        {"malformed": SECRET},
        httpx.Response(503),
        [
            dict(episode, indexerId=17, title="Harbor.S02E02"),
            dict(episode, indexerId=17, infoHash="b" * 40, seeders=None),
            dict(episode, indexerId=17, infoHash="c" * 40, title="Harbor.S02E04"),
            dict(episode, indexerId=17, infoHash="1" * 40, title="Harbor.S01E01"),
            dict(episode, indexerId=17, infoHash="2" * 40, title="Harbor.S02E05"),
            dict(episode, indexerId=17, infoHash="3" * 40, title="Harbor.2019.S02E01"),
            dict(episode, indexerId=17, infoHash="4" * 40, tvMazeId=42),
            dict(episode, indexerId=17, infoHash="5" * 40, privacy="private"),
            dict(episode, indexerId=17, infoHash="6" * 40, categories=[{"id": 2040}]),
        ],
    ]
    cache = {}
    for _ in range(2):
        rows, errors = resources.releases(show, cache)
        assert not errors and {r["url"][-40:] for r in rows} == {"b" * 40, "c" * 40}
        assert all(r.get("seeders") != 0 for r in rows)
    assert [ids for _, ids in index.requests[1:]] == [
        (7, 11, 17),
        (7,),
        (11, 17),
        (11,),
        (17,),
    ]
    assert SECRET not in repr(cache)


def test_partial_results_do_not_hide_a_failure_for_the_wrong_season_or_no_seeds(index):
    show = Video(kind="series", title="Harbor", season=2, ref="tvmaze:5")
    index.indexes.append(dict(INDEX, id=11))
    show_row = dict(MOVIE, title="Harbor.S01E02")
    index.replies = [
        httpx.Response(500),
        [show_row, dict(MOVIE, title="Harbor.S02E02", infoHash="b" * 40, seeders=0)],
        httpx.Response(502),
    ]
    cache = {}
    inactive, errors = resources.releases(show, cache)
    assert errors and len(inactive) == 1 and inactive[0]["seeders"] == 0
    show.season = 1
    active, errors = resources.releases(show, cache)
    assert not errors and active[0]["title"] == show_row["title"]
    assert len(index.requests) == 4


def test_failed_search_budget_is_shared_and_full_outage_can_be_retried(index, movie):
    index.indexes = [dict(INDEX, id=i) for i in range(1, 17)]
    index.replies = [httpx.Response(502, content=SECRET.encode()) for _ in range(6)]
    cache = {}
    for _ in range(10):
        rows, errors = resources.releases(movie, cache)
        assert not rows and errors == ["Prowlarr 索引请求失败（HTTP 502）"]
    assert len(index.requests) == 7
    assert SECRET not in repr((cache, errors))
    index.now += 16
    index.replies = [[MOVIE]]
    rows, errors = resources.releases(movie, cache)
    assert not errors and rows[0]["title"] == MOVIE["title"]
    assert len(index.requests) == 8


def test_indexer_discovery_failure_has_a_cooldown_but_does_not_poison_cache(
    index, movie
):
    index.indexes = httpx.Response(503, content=SECRET.encode())
    cache = {}
    for _ in range(5):
        rows, errors = resources.releases(movie, cache)
        assert not rows and errors == ["Prowlarr 索引请求失败（HTTP 503）"]
        index.now += 3
    assert index.requests == [("indexers", ())]
    assert SECRET not in repr(cache)
    index.indexes = [INDEX]
    index.replies = [[MOVIE]]
    rows, errors = resources.releases(movie, cache)
    assert rows and not errors
    assert index.requests[1:] == [("indexers", ()), ("Coast", (7,))]


def test_slow_public_index_leaves_time_for_its_healthy_sibling(index, movie):
    index.indexes.append(dict(INDEX, id=11))

    def delayed():
        index.now += index.timeouts[-1]
        raise httpx.ReadTimeout(SECRET)

    index.replies = [delayed, delayed, [dict(MOVIE, indexerId=11)]]
    rows, errors = resources.releases(movie, {})
    assert rows and not errors and index.timeouts == [15, 4, 4]
    assert index.requests[1:] == [("Coast", (7, 11)), ("Coast", (7,)), ("Coast", (11,))]


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(401),
        httpx.Response(403),
        httpx.Response(429),
        httpx.ConnectError(SECRET),
    ],
)
def test_provider_outage_does_not_fan_out_or_switch_providers(index, movie, failure):
    index.indexes.append(dict(INDEX, id=11))
    index.replies = [failure]
    cache = {}
    for i in range(4):
        movie.title = f"Film {i}"
        rows, errors = resources.releases(movie, cache)
        assert not rows and errors and SECRET not in repr(errors)
    assert len(index.requests) == 2
    index.now += 16
    index.replies = [[MOVIE]]
    assert resources.releases(movie, cache)[0]


def test_cached_success_survives_a_sibling_rate_limit_but_not_disabling_the_indexer(
    index, movie
):
    index.indexes.append(dict(INDEX, id=11))
    index.replies = [httpx.Response(500), [MOVIE], httpx.Response(429)]
    cache = {}
    for _ in range(2):
        rows, errors = resources.releases(movie, cache)
        assert rows and not errors
    index.indexes = [dict(INDEX, enable=False)]
    index.now += 61
    rows, errors = resources.releases(movie, cache)
    assert not rows and "公开" in errors[0]
    assert len(index.requests) == 5


def test_cache_rotation_and_illegal_aliases_cannot_reuse_another_scope(
    index, movie, monkeypatch
):
    movie.originalTitle = SECRET
    index.replies = [[dict(MOVIE, title="海岸 (2022)")]]
    cache = {}
    assert resources.releases(movie, cache)[0]
    monkeypatch.setenv("PROWLARR_API_KEY", SECRET + "-rotated")
    movie.originalTitle = SECRET + "-rotated"
    index.replies = [[]]
    assert not resources.releases(movie, cache)[0]
    assert [query for query, _ in index.requests] == [
        "indexers",
        "海岸",
        "indexers",
        "海岸",
    ]
    assert SECRET not in repr(cache)
    movie.title = "https://invalid.example/passkey=secret"
    assert not resources.releases(movie, cache)[0]
    assert len(index.requests) == 4


def test_inactive_alias_and_localized_result_cannot_reuse_a_hash_for_different_episodes(
    index,
):
    show = Video(
        kind="series", title="海港", originalTitle="Harbor", season=2, ref="tvmaze:5"
    )
    index.replies = [
        [dict(MOVIE, title="Harbor.S02E01", seeders=0)],
        [dict(MOVIE, title="海港.S02E02")],
    ]
    assert resources.releases(show, {}) == ([], [])


def test_excluded_alias_cannot_authorize_a_match_after_normalization(index, movie):
    movie.originalTitle = "https://untrusted.invalid"
    index.replies = [
        [
            dict(MOVIE, title="https untrusted invalid (2022)"),
            dict(MOVIE, title="海岸 (2022)", infoHash="b" * 40),
        ]
    ]
    rows, errors = resources.releases(movie, {})
    assert not errors and [row["url"][-40:] for row in rows] == ["b" * 40]
    assert index.requests == [("indexers", ()), ("海岸", (7,))]
    assert movie.originalTitle == "https://untrusted.invalid"


def test_only_recovery_queries_both_active_aliases_and_keeps_one_episode(index):
    show = Video(
        kind="series", title="海港", originalTitle="Harbor", season=2, ref="tvmaze:5"
    )
    stalled = dict(MOVIE, title="Harbor.S02E03")
    backup = dict(MOVIE, title="海港.S02E03", infoHash="b" * 40)
    index.replies = [
        [stalled],
        [stalled, dict(stalled, title="Harbor.S02E02", infoHash="d" * 40)],
        [
            backup,
            dict(backup, title="海港.S02E02", infoHash="c" * 40),
            dict(backup, title="海港.S02E03", infoHash="d" * 40),
            dict(backup, title="海港.S01E03", infoHash="e" * 40),
        ],
    ]
    regular, errors = resources.releases(show, {})
    assert not errors and len(regular) == 1
    assert len(index.requests) == 2
    cache = resources.recovery_cache(3)
    for _ in range(2):
        rows, errors = resources.releases(show, cache)
        assert not errors and {row["url"][-40:] for row in rows} == {"a" * 40, "b" * 40}
    assert [q for q, _ in index.requests] == ["indexers", "Harbor", "Harbor", "海港"]


def test_recovery_preserves_a_healthy_alias_when_its_sibling_fails(index, movie):
    index.replies = [[MOVIE], httpx.ReadTimeout(SECRET)]
    rows, errors = resources.releases(movie, resources.recovery_cache(1))
    assert not errors and [r["title"] for r in rows] == [MOVIE["title"]]
    assert len(index.requests) == 3


@pytest.mark.parametrize("number", [0, 5001, True, "2"])
def test_recovery_rejects_invalid_episode_numbers(number):
    with pytest.raises(ValueError, match="换源集数"):
        resources.recovery_cache(number)


def test_recovery_engine_finds_a_new_hash_only_under_the_local_title_after_batch_failure(
    index, movie, tmp_path, monkeypatch
):
    engine = Engine(tmp_path / "isolated.json")
    monkeypatch.setattr(io, "guard", lambda _: None)
    monkeypatch.setattr(library, "inventory", lambda *_: set())
    job = dict(
        key="film",
        n=1,
        state="下载中",
        url="magnet:?xt=urn:btih:" + "a" * 40,
        hash="a" * 40,
        _tried=["c" * 40],
    )
    engine.state["jobs"]["old"] = job.copy()
    index.indexes.append(dict(INDEX, id=11))
    local = dict(MOVIE, indexerId=11, title="海岸 (2022)")
    index.replies = [
        [MOVIE],
        httpx.Response(502),
        httpx.Response(503),
        [
            dict(local, infoHash="e" * 40, title="海岸 (2023)", seeders=70),
            dict(local, infoHash="c" * 40, seeders=60),
            dict(local, infoHash="d" * 40, seeders=50),
            dict(local, infoHash="b" * 40),
        ],
    ]
    tasks = SimpleNamespace(hashes={"a" * 40, "d" * 40})
    row, identity, payload = recovery.candidate(engine, job, movie, tasks)
    assert identity == "b" * 40 and row["n"] == 1 and payload is None
    assert engine.state["jobs"] == {"old": job}
    assert index.requests[1:] == [
        ("Coast", (7, 11)),
        ("海岸", (7, 11)),
        ("海岸", (7,)),
        ("海岸", (11,)),
    ]


def test_split_deadline_prevents_more_requests_even_after_a_slow_failure(index, movie):
    movie.originalTitle = ""
    index.indexes.append(dict(INDEX, id=11))

    def slow_failure():
        index.now += 10
        return httpx.Response(503)

    index.replies = [httpx.Response(502), slow_failure]
    rows, errors = resources.releases(movie, {})
    assert not rows and errors
    assert index.requests == [("indexers", ()), ("海岸", (7, 11)), ("海岸", (7,))]


def test_disable_one_of_two_indexes_invalidates_previously_verified_rows(index, movie):
    index.indexes.append(dict(INDEX, id=11))
    index.replies = [[MOVIE], [dict(MOVIE, indexerId=11, infoHash="d" * 40)]]
    cache = {}
    assert resources.releases(movie, cache)[0][0]["url"].endswith("a" * 40)
    index.indexes = [dict(INDEX, enable=False), dict(INDEX, id=11)]
    index.now += 61
    rows, errors = resources.releases(movie, cache)
    assert not errors and [r["url"][-40:] for r in rows] == ["d" * 40]
    assert index.requests[-1] == ("Coast", (11,))


def test_public_outage_is_redacted_and_deduplicated_then_same_scan_can_retry(
    index, movie, monkeypatch
):
    monkeypatch.delenv("PROWLARR_URL")
    monkeypatch.delenv("PROWLARR_API_KEY")
    index.replies = [b"invalid", b"{}"]
    cache = {}
    for _ in range(3):
        rows, errors = resources.releases(movie, cache)
        assert not rows and len(errors) == 1 and errors[0].startswith("Torrents.csv")
        assert SECRET not in repr((cache, errors))
    assert index.requests == [("Coast", ()), ("海岸", ())]
    index.now += 16
    index.replies = [[MOVIE]]
    rows, errors = resources.releases(movie, cache)
    assert rows and not errors and len(index.requests) == 3


@pytest.mark.parametrize("status", [None, 302, 407, 429])
def test_public_connection_failure_blocks_other_titles_in_same_scan(
    index, movie, monkeypatch, status
):
    monkeypatch.delenv("PROWLARR_URL")
    monkeypatch.delenv("PROWLARR_API_KEY")
    request = httpx.Request("GET", URL)
    failure = (
        gaierror(SECRET)
        if status is None
        else httpx.HTTPStatusError(
            SECRET, request=request, response=httpx.Response(status)
        )
    )
    index.replies = [failure]
    cache = {}
    for i in range(3):
        movie.title = f"Film {i}"
        rows, errors = resources.releases(movie, cache)
        assert not rows and len(errors) == 1 and SECRET not in repr((errors, cache))
        assert ("无法连接" if status is None else f"HTTP {status}") in errors[0]
    assert index.requests == [("Coast", ())]
