"""Chinese title lookup with public catalogue response shapes and no network."""

import httpx
import pytest

from subscriptions.video.catalogue import (
    episode_names,
    request,
    search,
    season_info,
    seasons,
    series,
    wikidata,
)
from subscriptions.video.matching import match
from subscriptions.video.model import video_input


@pytest.fixture
def api(monkeypatch):
    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    monkeypatch.setattr(request, "_retry_at", {})
    monkeypatch.setattr(seasons, "_recent", {})
    series._chinese.cache_clear()
    wikidata._search.cache_clear()
    pending, sent = [], []

    def reply(req):
        assert req.method == "GET" and req.url.scheme == "https"
        if req.url.host == "api.themoviedb.org":
            assert req.headers["Authorization"] == "Bearer sample.token"
        else:
            assert req.url.host in {"www.wikidata.org", "api.tvmaze.com"}
            assert "Authorization" not in req.headers
        assert "api_key" not in req.url.params
        sent.append(req.url)
        row = pending.pop(0)
        return row if isinstance(row, httpx.Response) else httpx.Response(200, json=row)

    monkeypatch.setattr(request, "_transport", httpx.MockTransport(reply))
    yield pending, sent
    series._chinese.cache_clear()
    wikidata._search.cache_clear()
    assert pending == []


def claim(value, rank="normal"):
    return dict(rank=rank, mainsnak=dict(datavalue=dict(value=value)))


def show_entity(qid, title="示例剧", name="Example", year=2009, **claims):
    return dict(
        id=qid,
        labels={"zh": {"value": title}, "en": {"value": name}},
        claims={
            "P31": [claim({"id": "Q5398426"})],
            "P580": [claim({"time": f"+{year}-08-05", "precision": 11})],
            **claims,
        },
    )


def queue(pending, *entities):
    pending.extend(
        [
            [],
            {"query": {"search": [{"title": item["id"]} for item in entities]}},
            {"entities": {item["id"]: item for item in entities}},
        ]
    )


def test_ipartment_preserves_both_titles_and_reuses_the_verified_show(api, monkeypatch):
    pending, sent = api
    monkeypatch.setattr(series, "monotonic", lambda: 15)
    item = show_entity(
        "Q1051956",
        "爱情公寓",
        "iPartment",
        P8600=[claim("38192"), claim("9", "deprecated")],
        P345=[claim("tt1862521")],
    )
    movie = show_entity("Q55694158", "爱情公寓", P31=[claim({"id": "Q11424"})])
    season = show_entity("Q15897464", "爱情公寓", P31=[claim({"id": "Q3464665"})])
    queue(pending, movie, season, item)
    pending.append(
        dict(
            id=38192,
            name="iPartment",
            premiered="2009-08-05",
            externals={"imdb": "tt1862521"},
        )
    )
    (row,) = search("series", "爱情公寓")
    assert row["ref"] == "tvmaze:38192" and row["source"] == "TVmaze"
    assert (row["title"], row["originalTitle"]) == ("爱情公寓", "iPartment")
    show = video_input(row)
    assert show.target(1) == "爱情公寓 (2009) S01E01"
    assert match(show, "爱情公寓 第一季 第1集") == 1
    assert match(show, "iPartment.2009.S01E01") == 1
    assert match(show, "爱情公寓 (2018) S01E01") is None
    assert match(show, "iPartment.S02E01") is None
    row["title"] = "本地更改"
    (second,) = search("series", "爱情公寓", 2)
    assert second["title"] == "爱情公寓" and second["season"] == 2
    direct, hits, details, result = sent
    assert direct.params["q"] == "爱情公寓"
    assert "P31=Q5398426" in hits.params["srsearch"]
    assert details.params["ids"] == "Q55694158|Q15897464|Q1051956"
    assert result.path == "/shows/38192"
    monkeypatch.setattr(series, "monotonic", lambda: 316)
    pending.extend([[], {"query": {"search": []}}])
    assert search("series", "爱情公寓") == []


def test_imdb_lookup_requires_the_same_external_id_and_a_verified_alias(api):
    pending, sent = api
    show = show_entity("Q1", title="其他譯名", name="", P345=[claim("tt1234567")])
    show["aliases"] = {"zh-hant": [{"value": "示例劇"}]}
    queue(pending, show)
    pending.extend(
        [
            httpx.Response(301, headers={"Location": "https://api.tvmaze.com/shows/7"}),
            dict(
                id=7,
                name="Example",
                premiered=None,
                externals={"imdb": "tt1234567"},
            ),
        ]
    )
    (row,) = search("series", "示例剧")
    assert row["ref"] == "tvmaze:7" and row["year"] == 2009
    assert row["title"] == "示例劇" and row["originalTitle"] == "Example"
    assert sent[3].path == "/lookup/shows" and sent[3].params["imdb"] == "tt1234567"
    assert sent[4].path == "/shows/7"


@pytest.mark.parametrize(
    "url",
    [
        "https://api.tvmaze.com.evil.invalid/shows/7",
        "https://api.tvmaze.com/shows/7?next=other",
        "https://api.tvmaze.com/shows/7/episodes",
        "https://api.tvmaze.com/shows/0",
        "http://api.tvmaze.com/shows/7",
    ],
)
def test_never_follows_provider_redirects(api, url):
    pending, sent = api
    queue(pending, show_entity("Q1", P345=[claim("tt1234567")]))
    pending.append(httpx.Response(301, headers={"Location": url}))
    with pytest.raises(ValueError, match="TVmaze"):
        search("series", "示例剧")
    assert sent[-1].path == "/lookup/shows"


@pytest.mark.parametrize(
    "override",
    [
        dict(id=42),
        dict(id=True),
        dict(externals={"imdb": "tt1234568"}),
        dict(premiered="2020-01-01"),
        dict(premiered="2009-not-a-date"),
    ],
)
def test_wrong_identity_cannot_inherit_the_local_title(api, override):
    pending, _ = api
    queue(pending, show_entity("Q1", P8600=[claim("1")], P345=[claim("tt1234567")]))
    pending.append(
        dict(
            id=1,
            name="Example",
            premiered="2009-08-05",
            externals={"imdb": "tt1234567"},
        )
        | override
    )
    assert search("series", "示例剧") == []


def test_exact_english_title_and_year_must_identify_a_unique_show(api):
    pending, sent = api
    queue(
        pending,
        show_entity("Q1", year=2009),
        show_entity("Q2", year=2011),
        show_entity("Q3", year=2016),
    )
    pending.append(
        [
            dict(show=dict(id=1, name="Example Show", premiered="2009-08-05")),
            dict(show=dict(id=2, name="Example", premiered="2009-08-05")),
            dict(show=dict(id=3, name="Example", premiered="2011-08-05")),
            dict(show=dict(id=4, name="Example", premiered="2011-10-03")),
            dict(show=dict(id=5, name="Example", premiered=None)),
        ]
    )
    (row,) = search("series", "示例剧")
    assert row["ref"] == "tvmaze:2" and row["year"] == 2009
    assert len(sent) == 4 and sent[-1].params["q"] == "Example"


def test_invalid_or_ambiguous_entities_do_not_trigger_any_show_request(api):
    pending, sent = api
    queue(
        pending,
        show_entity("Q1", title="示例剧续篇"),
        show_entity("Q2", P345=[claim("tt1234567"), claim("tt1234568")]),
        show_entity("Q3", P8600=[claim("22"), claim("23")]),
        show_entity("Q4", P8600=[claim("../../foo")]),
        show_entity("Q5", P345=[claim("invalid")]),
        show_entity("Q6", P31=[claim({"id": "Q5398426"}, "deprecated")]),
        show_entity("Q7", P580=[claim({"time": "+2000-00-00", "precision": 8})]),
        show_entity("Q8", name=""),
    )
    assert search("series", "示例剧") == []
    assert len(sent) == 3


@pytest.mark.parametrize(
    "missing", [{"P345": [claim("tt1234567")]}, {"P8600": [claim("8")]}]
)
def test_a_missing_record_does_not_mask_a_second_verified_show(api, missing):
    pending, _ = api
    queue(
        pending,
        show_entity("Q1", **missing),
        show_entity("Q2", name="Second", P8600=[claim("9")]),
    )
    pending.extend([httpx.Response(404), dict(id=9, name="Second")])
    (row,) = search("series", "示例剧")
    assert row["ref"] == "tvmaze:9"


def test_wikidata_outages_do_not_cache_as_a_no_match(api):
    pending, _ = api
    pending.extend([[], httpx.Response(503), [], {"query": {"search": []}}])
    with pytest.raises(ValueError, match="Wikidata"):
        search("series", "示例剧")
    assert search("series", "示例剧") == []


def test_same_named_films_use_the_english_label_but_keep_their_year(api):
    pending, sent = api
    titles = {}
    for qid, year in [("Q2143858", 1941), ("Q7244650", 1966)]:
        titles[qid] = dict(
            id=qid,
            labels={"zh": {"value": "鐵扇公主"}, "en": {"value": "Princess Iron Fan"}},
            claims={
                "P31": [claim({"id": "Q11424"})],
                "P577": [claim({"time": f"+{year}-01-01", "precision": 11})],
                "P1476": [claim({"text": "鐵扇公主"})] if year == 1941 else [],
            },
        )
    pending.extend(
        [
            {"query": {"search": [{"title": qid} for qid in titles]}},
            {"entities": titles},
        ]
    )
    first, second = map(video_input, search("movie", "铁扇公主"))
    assert first.title == second.title == "鐵扇公主"
    assert first.originalTitle == second.originalTitle == "Princess Iron Fan"
    assert first.ref == "wikidata:Q2143858" and first.year == 1941
    assert second.ref == "wikidata:Q7244650" and second.year == 1966
    assert match(first, "Princess.Iron.Fan.1941") == 1
    assert match(second, "Princess.Iron.Fan.1941") is None
    assert len(sent) == 2


@pytest.mark.parametrize(
    "original, english, expected",
    [
        ("原題", "English", "原題"),
        ("本地标题", "", "本地标题"),
        ("本地标题", "  ", "本地标题"),
        ("本地标题", "本文\x00", "本地标题"),
        ("本地标题", "本地标题", "本地标题"),
    ],
)
def test_film_fallback_preserves_a_distinct_original_and_ignores_empty_labels(
    original, english, expected
):
    film = dict(
        labels={"zh": {"value": "本地标题"}, "en": {"value": english}},
        claims={"P31": [claim({"id": "Q11424"})], "P1476": [claim({"text": original})]},
    )
    assert wikidata.film_metadata(film)["originalTitle"] == expected


def tvmaze_show(*items):
    return dict(id=38192, status="Ended", _embedded={"seasons": list(items)})


def tvmaze_episode(n, name, **changes):
    uid = changes.pop("id", 1511789 + n)
    return (
        dict(
            id=uid,
            name=name,
            type="regular",
            number=n,
            season=1,
            airdate="2009-08-05",
            _links={
                "show": {"href": "https://api.tvmaze.com/shows/38192"},
                "self": {"href": f"https://api.tvmaze.com/episodes/{uid}"},
            },
        )
        | changes
    )


def test_uses_one_season_snapshot_for_airdates_and_disc_titles(api, monkeypatch):
    pending, sent = api
    monkeypatch.setattr(seasons, "monotonic", lambda: 12)
    show = tvmaze_show(dict(id=87890, number=1))
    ep = tvmaze_episode(1, "婚礼大乱斗")
    pending.extend([show, [tvmaze_episode(2, "特大丑闻"), ep]])
    assert season_info("tvmaze:38192", 1) == (2, [1, 2])
    names = episode_names("tvmaze:38192", 1)
    assert list(names.items()) == [(1, "婚礼大乱斗"), (2, "特大丑闻")]
    names.clear()
    assert episode_names("tvmaze:38192", 1)[1] == "婚礼大乱斗"
    with pytest.raises(ValueError, match="季号"):
        episode_names("tvmaze:38192", True)
    assert [url.path for url in sent] == ["/shows/38192", "/seasons/87890/episodes"]
    monkeypatch.setattr(seasons, "monotonic", lambda: 313)
    pending.extend([show, [ep], show])
    assert episode_names("tvmaze:38192", 1) == {1: "婚礼大乱斗"}
    assert episode_names("tvmaze:38192", 2) == {}
    assert len(sent) == 5


def test_episode_titles_reject_duplicates_even_before_airdate_filtering(api):
    pending, _ = api
    pending.extend(
        [
            tvmaze_show(dict(id=87890, number=1)),
            [
                tvmaze_episode(1, "婚礼大乱斗"),
                tvmaze_episode(2, "同号上"),
                tvmaze_episode(2, "同号下", id=90001),
                tvmaze_episode(3, "同编号上", id=90100),
                tvmaze_episode(4, "同编号下", id=90100),
                tvmaze_episode(5, "重複！"),
                tvmaze_episode(6, "重 复", airdate="2199-01-01"),
                tvmaze_episode(7, "待播", airstamp="2199-01-01T00:00:00+08:00"),
                tvmaze_episode(8, "未定", airdate=None),
                tvmaze_episode(9, "特辑", type="significant_special"),
                tvmaze_episode(10, "其他季", season=2),
                tvmaze_episode(11, "编号错误", number=True),
                tvmaze_episode(12, "标识缺失", id=None),
                tvmaze_episode(13, "无归属", _links={}),
                tvmaze_episode(
                    14,
                    "其他剧",
                    _links={"show": {"href": "https://api.tvmaze.com/shows/9"}},
                ),
                tvmaze_episode(15, "Episode 15"),
                tvmaze_episode(16, "第十六集"),
                tvmaze_episode(17, "非法\x00标题"),
                tvmaze_episode(18, "伪季", season=True),
                tvmaze_episode(19, "第19集", id=True),
                tvmaze_episode(20, " 谁动了我的情人节 "),
            ],
        ]
    )
    assert episode_names("tvmaze:38192", 1) == {1: "婚礼大乱斗", 20: "谁动了我的情人节"}


@pytest.mark.parametrize("item", [dict(id=123, number=1), dict(id=87890, number=2)])
def test_conflicting_season_aborts_before_loading_episode_list(api, item):
    pending, sent = api
    pending.append(tvmaze_show(dict(id=87890, number=1), item))
    with pytest.raises(ValueError, match="重复"):
        episode_names("tvmaze:38192", 1)
    assert len(sent) == 1


def test_tmdb_titles_check_the_appended_season_and_every_episode(api, monkeypatch):
    pending, sent = api
    monkeypatch.setenv("TMDB_API_KEY", "sample.token")
    first = dict(
        id=10,
        show_id=37,
        season_number=2,
        episode_number=1,
        episode_type="standard",
        name="片头对应",
        air_date="2010-01-01",
    )
    rows = [
        first,
        dict(first, id=11, episode_number=2, episode_type="special"),
        dict(first, id=12, episode_number=3, show_id=1),
        dict(first, id=13, episode_number=4, season_number=3),
        dict(first, id=14, episode_number=5, name="下周预告", air_date="2199-01-01"),
        dict(first, id=15, episode_number=6, name="终集", episode_type="finale"),
    ]
    detail = dict(id=501, season_number=2, episodes=rows)
    show = {"id": 37, "seasons": [dict(id=501, season_number=2)], "season/2": detail}
    pending.append(show)
    assert season_info("tmdb:37", 2) == (0, [1, 6])
    assert episode_names("tmdb:37", 2) == {1: "片头对应", 6: "终集"}
    assert len(sent) == 1 and sent[0].params["append_to_response"] == "season/2"
    pending.extend([show | {"season/2": dict(detail, id=1)}, show])
    with pytest.raises(ValueError, match="季编号不匹配"):
        season_info("tmdb:37", 2)
    assert episode_names("tmdb:37", 2)[6] == "终集"
    assert len(sent) == 3
