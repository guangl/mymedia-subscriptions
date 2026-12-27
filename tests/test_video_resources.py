"""Offline source contracts. No downloader or production index is contacted."""

import base64
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from subscriptions.video import resources
from subscriptions.video.catalogue import wikidata
from subscriptions.video.matching import select
from subscriptions.video.model import Video

TOKEN = "offline-test-secret"
TRACKER = "https://tracker.invalid/only-in-fixture"
DIGEST = "12ab" * 10
MAGNET = "magnet:?xt=urn:btih:" + DIGEST
BASE32 = base64.b32encode(bytes.fromhex(DIGEST)).decode()
INDEXER = dict(id=7, enable=True, privacy="public", protocol="torrent")
FILM = dict(
    title="Sintel (2010) [720p] [BluRay]", infoHash=DIGEST, size=2500, seeders=11
)
RESULT = dict(FILM, protocol="torrent", indexerId=7)


@pytest.fixture
def film():
    return Video(kind="movie", title="Sintel", year=2010, ref="tmdb:42")


@pytest.fixture
def drama():
    return Video(kind="series", title="Example", year=2011, season=2, ref="tvmaze:44")


@pytest.fixture
def network(monkeypatch):
    for key in ("PROWLARR_URL", "PROWLARR_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(resources, "_indexers_cache", None)
    pending, requests = [], []

    def http(_, req):
        assert req.method == "GET" and req.url.host == "prowlarr.invalid"
        requests.append(req)
        item = pending.pop(0)
        if isinstance(item, Exception):
            raise item
        return (
            item if isinstance(item, httpx.Response) else httpx.Response(200, json=item)
        )

    def public(url):
        assert urlsplit(url).hostname == "torrents-csv.com"
        requests.append(url)
        item = pending.pop(0)
        return (
            item if isinstance(item, bytes) else json.dumps({"torrents": item}).encode()
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", http)
    monkeypatch.setattr(resources, "fetch", public)
    yield pending, requests
    assert not pending


@pytest.fixture
def configured(monkeypatch, network):
    monkeypatch.setenv("PROWLARR_URL", "https://prowlarr.invalid/prefix/")
    monkeypatch.setenv("PROWLARR_API_KEY", TOKEN)
    return network


def test_public_search_requires_confirmed_movie_and_reuses_rows(network, film):
    pending, requests = network
    assert resources.label() == "Torrents.csv"
    pending.append(
        [
            dict(FILM, title="Sintel"),
            FILM,
            dict(FILM, title="Sintel (2009)", infoHash="b" * 40),
        ]
    )
    cache = {}
    rows, errors = resources.releases(film, cache)
    assert not errors and rows == [
        dict(title=FILM["title"], url=MAGNET, size=2500, seeders=11)
    ]
    film.year = 2009
    assert resources.releases(film, cache)[0][0]["title"] == "Sintel (2009)"
    (url,) = requests
    assert parse_qs(urlsplit(url).query) == dict(q=["Sintel"], size=["100"])


def test_public_index_drops_dangling_negation_without_changing_identity(network, film):
    pending, requests = network
    film.originalTitle = "超かぐや姫!"
    film.title = "超辉夜姬！"
    film.year = 2026
    pending.extend(
        [
            [dict(FILM, title="超かぐや姫！ (2025)")],
            [dict(FILM, title="超辉夜姬！ (2026)")],
        ]
    )
    rows, errors = resources.releases(film, {})
    assert not errors and [r["title"] for r in rows] == ["超辉夜姬！ (2026)"]
    assert [parse_qs(urlsplit(url).query)["q"][0] for url in requests] == [
        "超かぐや姫",
        "超辉夜姬",
    ]
    assert (film.originalTitle, film.title) == ("超かぐや姫!", "超辉夜姬！")
    with pytest.raises(ValueError):
        list(resources._search("!！", "movie"))


@pytest.mark.parametrize("first", [[], [dict(FILM, seeders=0)]])
def test_release_alias_fallback_and_cache(network, film, first):
    pending, requests = network
    film.originalTitle = film.title
    film.title = "短片与演示"
    pending.extend([first, [dict(FILM, title="短片与演示 (2010)")]])
    cache = {}
    rows, errors = resources.releases(film, cache)
    assert not errors and rows[0]["title"].startswith("短片")
    assert resources.releases(film, cache)[0] == rows
    assert [parse_qs(urlsplit(url).query)["q"][0] for url in requests] == [
        "Sintel",
        "短片与演示",
    ]


def test_no_public_queries_for_private_or_invalid_input(configured):
    private = Video(kind="av", title="ZZZ-005", ref="av:ZZZ-005")
    with pytest.raises(ValueError):
        resources.releases(private, {})
    for q, kind in [
        ("private", "av"),
        ("private", "anime"),
        (TOKEN, "movie"),
        (" ", "series"),
        ("https://example.invalid", "movie"),
    ]:
        with pytest.raises(ValueError):
            list(resources._search(q, kind))
        with pytest.raises(ValueError):
            resources._prowlarr(q, kind)
    assert not configured[1]


def test_prowlarr_filters_public_ids_and_removes_tracker_and_credentials(
    configured, film, caplog
):
    pending, requests = configured
    assert resources.label() == "Prowlarr"
    pending.extend(
        [
            [
                INDEXER,
                dict(INDEXER, id=1, privacy="private"),
                dict(INDEXER, id=2, privacy="semiPrivate"),
                dict(INDEXER, id=8, enable=False),
                dict(INDEXER, id=5, protocol="usenet"),
                dict(INDEXER, id=11),
            ],
            [
                dict(RESULT, indexerId=1),
                dict(RESULT, indexerId=8),
                dict(RESULT, protocol="usenet"),
                dict(RESULT, categories=[{"id": 5000}]),
                dict(RESULT, categories=[{"id": 2000}, {"id": 6000}]),
                dict(
                    RESULT,
                    categories=[{"id": 2040}],
                    tmdbId=42,
                    magnetUrl=MAGNET + "&tr=" + TRACKER,
                    downloadUrl=TRACKER + "?apikey=" + TOKEN,
                    indexer=TOKEN,
                    guid=TRACKER,
                ),
            ],
        ]
    )
    cache = {}
    with caplog.at_level("DEBUG"):
        rows, errors = resources.releases(film, cache)
    assert len(rows) == 1 and not errors and rows[0]["url"] == MAGNET
    for secret in (TOKEN, TRACKER):
        assert secret not in repr((rows, errors, cache, resources._indexers_cache))
        assert secret not in caplog.text
    indexes, query = requests
    assert indexes.url.path == "/prefix/api/v1/indexer"
    assert query.url.path == "/prefix/api/v1/search"
    assert query.url.params.get_list("indexerIds") == ["7", "11"]
    assert query.url.params["categories"] == "2000"
    assert query.url.params["query"] == "Sintel"
    assert all(
        TOKEN not in str(req.url) and req.headers["X-Api-Key"] == TOKEN
        for req in requests
    )


def test_prowlarr_source_cache_expires_on_key_change_or_timeout(
    configured, film, drama, monkeypatch
):
    pending, requests = configured
    monkeypatch.setattr(resources, "monotonic", lambda: 111)
    pending.extend([[INDEXER], [], [], [INDEXER], [], [INDEXER], []])
    assert resources.releases(film, {}) == ([], [])
    assert resources.releases(drama, {}) == ([], [])
    monkeypatch.setenv("PROWLARR_API_KEY", "rotated-test-token")
    assert resources.releases(film, {}) == ([], [])
    monkeypatch.setattr(resources, "monotonic", lambda: 172)
    assert resources.releases(film, {}) == ([], [])
    assert len([r for r in requests if r.url.path.endswith("/indexer")]) == 3
    assert requests[2].url.params["categories"] == "5000"


@pytest.mark.parametrize(
    "host,key",
    [
        ("", TOKEN),
        ("https://prowlarr.invalid", ""),
        ("https://user:pass@prowlarr.invalid", TOKEN),
        ("https://prowlarr.invalid?apikey=bad", TOKEN),
        ("https://prowlarr.invalid#bad", TOKEN),
        ("ftp://prowlarr.invalid", TOKEN),
        ("http://prowlarr.invalid:65599", TOKEN),
        ("https://prowlarr.invalid", "malformed\nkey"),
    ],
)
def test_partial_or_invalid_configuration_does_not_fall_back_to_public(
    network, film, monkeypatch, host, key
):
    monkeypatch.setenv("PROWLARR_URL", host)
    monkeypatch.setenv("PROWLARR_API_KEY", key)
    rows, errors = resources.releases(film, {})
    assert not rows and errors and not network[1] and TOKEN not in repr(errors)


@pytest.mark.parametrize(
    "failure",
    [
        [],
        [dict(INDEXER, privacy="private")],
        dict(result="invalid"),
        httpx.Response(301, headers={"Location": TRACKER}),
        httpx.Response(401, content=TOKEN.encode()),
        httpx.ConnectError(TOKEN),
        httpx.InvalidURL(TOKEN),
        httpx.Response(200, content=b"x" * (4 * 1024 * 1024 + 1)),
    ],
)
def test_indexer_failure_never_echoes_secret_or_queries_other_services(
    configured, film, failure
):
    pending, requests = configured
    pending.append(failure)
    rows, errors = resources.releases(film, {})
    assert rows == [] and len(requests) == 1 and errors
    assert TOKEN not in repr(errors) and TRACKER not in repr(errors)


def test_btih_only_accepts_single_consistent_digest():
    for source in (
        dict(infohash=DIGEST.upper()),
        dict(infoHash=BASE32.lower()),
        dict(magnetUrl=MAGNET + "&dn=title&tr=" + TRACKER),
        dict(infoHash=DIGEST, magnetUrl="magnet:?xt=urn:btih:" + BASE32),
    ):
        assert resources._hash(source) == DIGEST
    for source in (
        {},
        dict(infohash="0" * 40),
        dict(infoHash="x" * 40),
        dict(infoHash=DIGEST[:-1]),
        dict(infoHash=DIGEST, infohash="1" * 40),
        dict(infoHash=DIGEST, magnetUrl=MAGNET.replace(DIGEST, "3" * 40)),
        dict(magnetUrl=MAGNET + "&XT=urn:btih:" + DIGEST),
        dict(magnetUrl=MAGNET + "&x=y" * 80),
        dict(magnetUrl="magnet:?xt=urn:btmh:" + DIGEST),
        dict(magnetUrl=TRACKER),
    ):
        assert resources._hash(source) is None


def test_invalid_counters_identifiers_and_titles_cannot_enter_jobs(configured, film):
    pending, _ = configured
    pending.extend(
        [
            [INDEXER],
            [
                dict(RESULT, seeders=-1),
                dict(RESULT, seeders=True),
                dict(RESULT, seeders=1.3),
                dict(RESULT, size=-1),
                dict(RESULT, size=2**70),
                dict(RESULT, tmdbId=88),
                dict(RESULT, private=True),
                dict(RESULT, tmdbId=-1),
                dict(RESULT, privacy="private"),
                dict(RESULT, tmdbId=42, title="Sintel.2010.tmdbid=57"),
                dict(RESULT, title="Sintel 2010 " + TOKEN),
                dict(RESULT, title="Sintel 2010 passkey=secret"),
                dict(RESULT, title="Sintel 2010 " + TRACKER),
                dict(RESULT, title="Sintel 2010\nunsafe"),
                dict(RESULT, title=123),
                dict(RESULT, title="Sintel 2010 " + "x" * 513),
            ],
        ]
    )
    cache = {}
    assert resources.releases(film, cache) == ([], [])
    assert TOKEN not in str(cache) and TRACKER not in str(cache)


def test_one_hash_cannot_schedule_two_episodes_and_duplicate_sources_are_merged(
    configured, drama
):
    pending, _ = configured
    episode = dict(
        RESULT, title="Example.S02E01.1080p", tvMazeId=44, categories=[dict(id=5040)]
    )
    pending.extend(
        [
            [INDEXER],
            [
                episode,
                dict(episode, seeders=99),
                dict(episode, seeders=6),
                dict(episode, infoHash="a" * 40, title="Example.S02E02"),
                dict(episode, infoHash="a" * 40, title="Example.S02E03"),
                dict(episode, infoHash="a" * 40, title="Example.S02E02"),
                dict(episode, infoHash="b" * 40, title="Example.S02E03", tvMazeId=99),
            ],
        ]
    )
    rows, errors = resources.releases(drama, {})
    assert not errors and len(rows) == 1 and rows[0]["seeders"] == 99
    assert list(select(drama, rows, set(), set())[1]) == [1]


@pytest.mark.parametrize("empty", [b"", b"{}", b"invalid", b'{"torrents":null}', b"[]"])
def test_malformed_public_data_shows_source_error(network, film, empty):
    pending, _ = network
    pending.append(empty)
    rows, errors = resources.releases(film, {})
    assert not rows and errors[0].startswith("Torrents.csv")


def test_prowlarr_local_categories_can_accompany_a_standard_one(configured, film):
    pending, _ = configured
    local = dict(id=100123)
    pending.extend(
        [
            [INDEXER],
            [
                dict(RESULT, categories=[local, dict(id=2040)]),
                dict(RESULT, categories=[local], infoHash="d" * 40),
                dict(RESULT, categories=[local, dict(id=5000)], infoHash="e" * 40),
            ],
        ]
    )
    rows, errors = resources.releases(film, {})
    assert not errors and len(rows) == 1 and rows[0]["url"] == MAGNET


def test_no_public_indexer_is_cached_and_never_means_all(configured, film, drama):
    pending, requests = configured
    pending.append([dict(INDEXER, privacy="semiPrivate")])
    for show in [film, drama]:
        rows, errors = resources.releases(show, {})
        assert not rows and "公开" in errors[0]
    assert len(requests) == 1 and requests[0].url.path.endswith("/indexer")


@pytest.mark.parametrize(
    "wrong", ["", "id", "year", "title", "type", "unsafe", "missing"]
)
def test_fallback_uses_only_an_english_label_for_the_same_film(
    network, monkeypatch, wrong
):
    pending, requests = network
    show = Video(
        kind="movie",
        title="超辉夜姬！",
        originalTitle="超かぐや姫!",
        year=2026,
        ref="wikidata:Q136708889",
    )
    before = show.model_dump()
    qid = "Q136708889"

    def claim(value):
        return [{"mainsnak": {"datavalue": {"value": value}}}]

    entity = dict(
        id="Q99" if wrong == "id" else qid,
        labels={
            "zh-cn": {"value": "其他" if wrong == "title" else show.title},
            "en": {
                "value": "https://invalid.example/"
                if wrong == "unsafe"
                else "Cosmic Princess Kaguya!"
            },
        },
        claims={
            "P31": claim({"id": "Q5" if wrong == "type" else "Q11424"}),
            "P577": claim(
                {
                    "time": "+2025-01-01" if wrong == "year" else "+2026-01-22",
                    "precision": 11,
                }
            ),
            "P1476": claim(
                {"text": "其他" if wrong == "title" else show.originalTitle}
            ),
        },
    )

    def metadata(source, path, **params):
        assert source == "wikidata" and params["ids"] == qid
        assert params["operation"] == {
            "op": "wiki_entities",
            "ids": [qid],
            "aliases": False,
        }
        return {"entities": {} if wrong == "missing" else {qid: entity}}

    wikidata._film_labels.cache_clear()
    monkeypatch.setattr(wikidata, "get", metadata)
    pending.extend([[], [dict(FILM, title="超辉夜姬 超时空辉夜姬 [Movie].mp4")]])
    if not wrong:
        pending.append(
            [
                dict(FILM, title=title)
                for title in (
                    "Cosmic Princess Kaguya! (2025)",
                    "Cosmic Princess Kaguya! (2026) [wikidata:Q123]",
                    "Cosmic Princess Kaguya! (2026) OST",
                    "[Group][Cosmic Princess Kaguya][2026][HEVC-10bit 1080p AAC][CHS_JP][MKV]",
                )
            ]
        )
    rows, errors = resources.releases(show, {})
    wikidata._film_labels.cache_clear()
    assert not errors and show.model_dump() == before
    if wrong:
        assert not rows and len(requests) == 2 and not show._english
    else:
        assert len(rows) == 1 and "CHS_JP" in rows[0]["title"]
        assert parse_qs(urlsplit(requests[-1]).query)["q"] == ["Cosmic Princess Kaguya"]
        assert select(show, rows, set(), set())[1][1]["url"] == MAGNET
