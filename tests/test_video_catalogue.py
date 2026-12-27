"""Exercise the real catalogue adapters with fixed, completely offline HTTP replies."""

import httpx
import pytest

from subscriptions.video.catalogue import (
    label,
    request,
    search,
    season_info,
    series,
    wikidata,
)
from subscriptions.video.catalogue.seasons import season_numbers
from subscriptions.video.model import video_input


@pytest.fixture
def api(monkeypatch):
    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    monkeypatch.setattr(request, "_retry_at", {})
    wikidata._search.cache_clear()
    pending, sent = [], []

    def reply(req):
        sent.append(req)
        assert req.method == "GET" and req.url.scheme == "https"
        assert req.extensions["timeout"]["connect"] <= 5
        row = pending.pop(0)
        if isinstance(row, Exception):
            raise row
        return row if isinstance(row, httpx.Response) else httpx.Response(200, json=row)

    monkeypatch.setattr(request, "_transport", httpx.MockTransport(reply))
    yield pending, sent
    assert pending == []
    wikidata._search.cache_clear()


def test_rejects_private_and_invalid_identifiers_without_requests(api):
    assert label("movie") == "Wikidata" and label("series") == "TVmaze"
    assert search("movie", "  ") == search("series", "") == []
    for kind in ["av", "anime", "other", None]:
        with pytest.raises(ValueError):
            search(kind, "private")
    for invalid in [0, 1000, False, 1.5, "1", None]:
        with pytest.raises(ValueError):
            search("series", "work", invalid)
        with pytest.raises(ValueError):
            season_info("tvmaze:123", invalid)
    for ref in ["tmdb:0", "wikidata:Q4", "tvmaze:123/other", "tvmaze:123?x", None]:
        with pytest.raises(ValueError):
            season_info(ref, 1)
    for q in [None, "a" * 121, "title\x00"]:
        with pytest.raises(ValueError):
            search("movie", q)
    with pytest.raises(ValueError):
        request.get("tmdb", "//untrusted.invalid")
    assert api[1] == []


def test_tmdb_key_and_movie_result(api, monkeypatch, caplog):
    pending, sent = api
    key = "A1" * 16
    monkeypatch.setenv("TMDB_API_KEY", key)
    assert label("movie") == label("series") == "TMDB"
    row = dict(
        id=123,
        title="  示例",
        original_title="Test / Film",
        poster_path="/Ab-12.jpg",
        release_date="2011-05-01",
    )
    pending.append(
        {
            "results": [
                row,
                row,
                {},
                {**row, "id": 0},
                {**row, "id": True},
                {**row, "id": 7, "adult": True},
            ]
        }
    )
    (result,) = search("movie", "电影 & original? /", season=2)
    assert result == dict(
        kind="movie",
        title="示例",
        originalTitle="Test / Film",
        ref="tmdb:123",
        source="TMDB",
        year=2011,
        season=1,
        day=0,
        bgm=0,
        enabled=True,
        total=1,
        image="https://image.tmdb.org/t/p/w342/Ab-12.jpg",
    )
    assert video_input(result).ref == result["ref"]
    (req,) = sent
    assert req.url.host == "api.themoviedb.org" and req.url.path == "/3/search/movie"
    assert req.url.params["query"] == "电影 & original? /"
    assert req.url.params["api_key"] == key and "Authorization" not in req.headers
    assert req.url.params["include_adult"] == "false"
    assert key not in repr(result) and key not in caplog.text


@pytest.mark.parametrize("prefix", ["Bearer ", ""])
def test_tmdb_series_without_per_result_requests(api, monkeypatch, prefix):
    pending, sent = api
    monkeypatch.setenv("TMDB_API_KEY", prefix + "abc.def-gh.123")
    pending.append(
        {
            "results": [
                dict(
                    id=n,
                    name=f"Series {n}",
                    first_air_date=None,
                    poster_path="/../untrusted.jpg",
                )
                for n in range(1, 14)
            ]
        }
    )
    result = search("series", "Series", season=3)
    assert len(result) == 13
    assert {r["season"] for r in result} == {3}
    assert all(r["year"] == r["total"] == 0 and r["image"] == "" for r in result)
    assert result[2]["ref"] == "tmdb:3"
    (req,) = sent
    assert req.url.path == "/3/search/tv"
    assert req.headers["Authorization"] == "Bearer abc.def-gh.123"
    assert "api_key" not in req.url.params and req.url.params["language"] == "zh-CN"


def test_tvmaze_search_handles_namesakes_and_untrusted_images(api):
    pending, sent = api
    poster = "https://static.tvmaze.com/uploads/images/medium_portrait/99/123.jpg"
    pending.append(
        [
            dict(
                show=dict(
                    id=2,
                    name="Example",
                    premiered="2012-04-01",
                    image=dict(medium=poster),
                )
            ),
            dict(
                show=dict(
                    id=3,
                    name="Example",
                    premiered="2021-02-02",
                    image=dict(medium=poster + "?q=bad"),
                )
            ),
        ]
    )
    first, second = search("series", "示例", 2)
    assert first["title"] == first["originalTitle"] == "Example"
    assert (
        first["ref"] == "tvmaze:2"
        and first["year"] == 2012
        and first["image"] == poster
    )
    assert (
        second["ref"] == "tvmaze:3" and second["year"] == 2021 and not second["image"]
    )
    assert video_input(first).season == 2
    (req,) = sent
    assert req.url.host == "api.tvmaze.com" and req.url.params["q"] == "示例"


def claim(value, rank="normal"):
    return dict(rank=rank, mainsnak=dict(datavalue=dict(value=value)))


def film(qid, title):
    return dict(
        id=qid,
        labels={"zh-hans": {"value": title}, "en": {"value": "English title"}},
        claims={"P31": [claim({"id": "Q11424"})]},
    )


@pytest.mark.parametrize("film_class", ["Q17517379", "Q917641"])
def test_wikidata_discovers_animated_shorts_and_open_films(api, film_class):
    pending, sent = api
    short = film("Q925587", "Sintel")
    short["claims"].update(
        P31=[claim({"id": film_class})],
        P577=[claim({"time": "+2010-09-27", "precision": 11})],
    )
    unrelated = film("Q2", "Sintel")
    unrelated["claims"]["P31"] = [
        claim({"id": "Q5398426"}),
        claim({"id": film_class}, "deprecated"),
    ]
    pending.extend(
        [
            {"query": {"search": [{"title": "Q925587"}, {"title": "Q2"}]}},
            {"entities": {"Q925587": short, "Q2": unrelated}},
        ]
    )
    (movie,) = search("movie", "Sintel")
    assert movie["ref"] == "wikidata:Q925587" and movie["year"] == 2010
    assert f"P31={film_class}" in sent[0].url.params["srsearch"]


def test_wikidata_batch_lookup_keeps_search_order_and_original_title(api, monkeypatch):
    pending, sent = api
    monkeypatch.setattr(wikidata, "monotonic", lambda: 310)
    items = {
        qid: film(qid, title)
        for qid, title in [("Q2", "第二项"), ("Q1", "第一项"), ("Q3", "非电影")]
    }
    items["Q1"]["claims"].update(
        P1476=[claim({"text": "原題"})],
        P577=[
            claim({"time": "+2022-05-01", "precision": 11}),
            claim({"time": "+2020-02-20", "precision": 11}),
            claim({"time": "+1990-00-00", "precision": 8}),
            claim({"time": "+1960-00-00", "precision": 9}, "deprecated"),
        ],
    )
    items["Q3"]["claims"]["P31"] = [claim({"id": "Q5398426"})]
    pending.extend(
        [
            {"query": {"search": [dict(title=h) for h in ("Q1", "Q2", "Q3", "Q7|Q2")]}},
            {"entities": items},
        ]
    )
    one, two = search("movie", "示例")
    assert (
        one["ref"] == "wikidata:Q1"
        and one["title"] == "第一项"
        and one["originalTitle"] == "原題"
        and one["year"] == 2020
    )
    assert (
        two["originalTitle"] == "English title"
        and two["year"] == 0
        and not two["image"]
    )
    assert video_input(one).title == "第一项"
    one["title"] = "本地编辑"
    assert search("movie", "示例")[0]["title"] == "第一项"
    hit, details = sent
    assert (
        hit.url.host == "www.wikidata.org"
        and "P31=Q11424" in hit.url.params["srsearch"]
    )
    assert (
        details.url.params["ids"] == "Q1|Q2|Q3"
        and details.url.params["action"] == "wbgetentities"
    )
    monkeypatch.setattr(wikidata, "monotonic", lambda: 630)
    pending.append({"query": {"search": []}})
    assert search("movie", "示例") == [] and len(sent) == 3


def test_tmdb_credentials_are_never_forwarded_or_echoed(api, monkeypatch, caplog):
    pending, sent = api
    key = "A1" * 16
    monkeypatch.setenv("TMDB_API_KEY", key)
    pending.extend(
        [
            httpx.Response(302, headers={"location": "https://example.invalid"}),
            httpx.Response(401, content=key.encode()),
            httpx.ReadTimeout("failed " + key),
            {"id": 8, "_embedded": {"seasons": []}},
        ]
    )
    with caplog.at_level("DEBUG"):
        for reason in ["302", "TMDB API Key", "暂时无法"]:
            with pytest.raises(ValueError, match=reason) as info:
                search("movie", "Test")
            assert key not in str(info.value)
    assert season_info("tvmaze:8", 1) == (0, [])
    assert len(sent) == 4 and key not in caplog.text
    assert sent[-1].url.host == "api.tvmaze.com"
    assert key not in str(sent[-1].url) and "Authorization" not in sent[-1].headers
    monkeypatch.setenv("TMDB_API_KEY", "x\nkey")
    with pytest.raises(ValueError, match="令牌格式"):
        search("movie", "Test")
    monkeypatch.delenv("TMDB_API_KEY")
    with pytest.raises(ValueError, match="配置 TMDB"):
        season_info("tmdb:123", 1)


def test_malformed_oversized_and_rate_limited_responses(api, monkeypatch):
    pending, sent = api
    monkeypatch.setattr(request, "_LIMIT", 40)
    monkeypatch.setattr(request, "monotonic", lambda: 3)
    pending.extend(
        [
            httpx.Response(200, content=b"not json"),
            {},
            httpx.Response(200, content=b"x" * 41),
            httpx.Response(200, stream=httpx.ByteStream(b"y" * 41)),
            httpx.Response(429, headers={"Retry-After": "8"}),
            [],
        ]
    )
    for reason in [
        "格式无效",
        "格式无效",
        "响应过大",
        "响应过大",
        "请求过于频繁",
        "请求过于频繁",
    ]:
        with pytest.raises(ValueError, match=reason):
            search("series", "test")
    assert len(sent) == 5
    monkeypatch.setattr(request, "monotonic", lambda: 12)
    assert search("series", "test") == []


@pytest.mark.parametrize("next_date,total", [("2199-01-01", 0), ("2002-01-01", 3)])
def test_tvmaze_regular_episodes_only_and_future_seasons(api, next_date, total):
    pending, sent = api
    show = dict(
        id=19,
        status="Running",
        _embedded={
            "seasons": [
                {"id": 42, "number": 2, "episodeOrder": 3},
                {"id": 61, "number": 3, "premiereDate": next_date},
            ]
        },
    )
    ep = dict(season=2, type="regular", number=1, airdate="2001-01-01")
    pending.extend(
        [
            show,
            [
                dict(ep, number=3, airstamp="2199-10-10T16:00:00+00:00"),
                dict(ep, number=2, airstamp="2001-03-03T23:00:00-04:00"),
                ep,
                ep,
                dict(ep, season=1, number=4),
                dict(ep, type="significant_special", number=5),
                dict(ep, number=0),
                dict(ep, number=None),
                dict(ep, number=True),
            ],
        ]
    )
    assert season_info("tvmaze:19", 2) == (total, [1, 2])
    assert [r.url.path for r in sent] == ["/shows/19", "/seasons/42/episodes"]


@pytest.mark.parametrize(
    "status,episode_type,count,total",
    [
        ("Returning Series", "standard", 2, 0),
        ("Ended", "standard", 2, 2),
        ("Returning Series", "finale", 2, 2),
        ("Ended", "finale", 7, 0),
    ],
)
def test_tmdb_running_or_confirmed_season(
    api, monkeypatch, status, episode_type, count, total
):
    pending, sent = api
    monkeypatch.setenv("TMDB_API_KEY", "sample.token")
    ep = dict(season_number=4, show_id=19, episode_number=1, air_date="2001-01-01")
    show = {
        "status": status,
        "id": 19,
        "seasons": [dict(season_number=4, episode_count=count)],
        "season/4": dict(
            season_number=4,
            episodes=[
                ep,
                dict(ep, episode_number=2, episode_type=episode_type, air_date=None),
                dict(ep, episode_number=3, episode_type="special"),
                dict(ep, show_id=21, episode_number=5),
                dict(ep, season_number=5, episode_number=6),
            ],
        ),
    }
    pending.append(show)
    assert season_info("tmdb:19", 4) == (total, [1])
    (req,) = sent
    assert (
        req.url.path == "/3/tv/19"
        and req.url.params["append_to_response"] == "season/4"
    )


def test_missing_season_or_gap_cannot_complete_a_subscription(api, monkeypatch):
    pending, sent = api
    monkeypatch.setenv("TMDB_API_KEY", "sample.token")
    show = {"status": "Ended", "id": 4, "seasons": [{"season_number": 1}]}
    pending.extend(
        [
            show,
            show,
            dict(
                season_number=1,
                episodes=[
                    dict(season_number=1, episode_number=1, air_date="bad"),
                    dict(season_number=1, episode_number=3, air_date="2002-03-02"),
                ],
            ),
        ]
    )
    assert season_info("tmdb:4", 5) == (0, [])
    assert season_info("tmdb:4", 1) == (0, [3])
    assert len(sent) == 3 and sent[-1].url.path == "/3/tv/4/season/1"


def test_mismatched_identity_and_invalid_seasons_do_not_trigger_arbitrary_urls(api):
    pending, sent = api
    pending.extend(
        [
            dict(id=2),
            dict(id=1, _embedded={"seasons": [dict(number=1, id="../../")]}),
            {},
        ]
    )
    for _ in range(3):
        with pytest.raises(ValueError):
            season_info("tvmaze:1", 1)
    assert [r.url.path for r in sent] == ["/shows/1"] * 3


@pytest.mark.parametrize(
    "order, end, expected",
    [(None, "2001-01-01", 0), (5, "2001-01-01", 0), (2, None, 0), (2, "2001-01-01", 2)],
)
def test_tvmaze_renewed_show_needs_order_and_confirmed_dates(api, order, end, expected):
    pending, _ = api
    season = dict(id=21, number=1, endDate=end, episodeOrder=order)
    pending.extend(
        [
            dict(
                id=7,
                status="Running",
                _embedded={
                    "seasons": [season, dict(id=22, number=2, premiereDate=None)]
                },
            ),
            [
                dict(type="regular", season=1, number=n, airdate="2001-01-01")
                for n in (1, 2)
            ],
        ]
    )
    assert season_info("tvmaze:7", 1) == (expected, [1, 2])


def test_season_listing_excludes_specials_and_does_not_guess_gaps(api):
    pending, _ = api
    pending.append(
        {"id": 42, "_embedded": {"seasons": [{"number": n} for n in [0, 3, 1]]}}
    )
    assert season_numbers("tvmaze:42") == [1, 3]
    pending.append({"id": 99, "_embedded": {"seasons": []}})
    with pytest.raises(ValueError, match="编号"):
        season_numbers("tvmaze:42")


def test_decimal_series_uses_exact_numeric_candidate_only(monkeypatch):
    monkeypatch.setattr(series, "localized", lambda q: [])
    monkeypatch.setattr(
        series,
        "_by_name",
        lambda q: [{"name": "99.9"}, {"name": "999"}] if q == "99.9" else [],
    )
    assert series._chinese("99.9% 的刑辩律师", -1) == [({"name": "99.9"}, "", 0)]
