"""Exercise provider request handling and identity checks without any network."""

import httpx
import pytest

from subscriptions.people import public
from subscriptions.video.catalogue import request
from subscriptions.video.model import video_input


@pytest.fixture
def api(monkeypatch):
    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    monkeypatch.setattr(request, "_retry_at", {})
    pending, sent = [], []

    def reply(req):
        sent.append(req)
        row = pending.pop(0)
        return row if isinstance(row, httpx.Response) else httpx.Response(200, json=row)

    monkeypatch.setattr(request, "_transport", httpx.MockTransport(reply))
    yield pending, sent
    assert not pending


def test_invalid_queries_and_private_sources_never_leave_the_service(api):
    for kind, role, ref in [
        ("av", "actress", "javbus:a"),
        ("anime", "actor", "tmdb:1"),
        ("series", "director", "tvmaze:2"),
        ("movie", "actress", "tmdb:1"),
    ]:
        with pytest.raises(ValueError):
            public.search(kind, role, "private")
        with pytest.raises(ValueError):
            public.credits(kind, role, ref)
    for q in (None, "  ", "a\0b", "a" * 121, "\nx"):
        with pytest.raises(ValueError):
            public.search("movie", "actor", q)
    for ref in ("tmdb:1/foo", "tmdb:0", "tvmaze:2", "wikidata:Q3|Q4", "javdb:x", None):
        with pytest.raises(ValueError):
            public.credits("movie", "actor", ref)
    with pytest.raises(ValueError, match="配置 TMDB"):
        public.credits("series", "actor", "tmdb:10")
    assert not api[1]


def test_tmdb_distinguishes_namesakes_and_never_exposes_credentials(api, monkeypatch):
    monkeypatch.setenv("TMDB_API_KEY", "opaque.token")
    pending, sent = api
    pending.append(
        dict(
            results=[
                dict(
                    id=4,
                    name="  张  三 ",
                    known_for=[dict(title="作品"), dict(name="隐藏", adult=True)],
                ),
                dict(id=7, name="张 三", known_for_department="Acting"),
                dict(id=8, name="其他", adult=True),
                dict(id=True, name="错误"),
                dict(id=0, name="错误"),
            ]
        )
    )
    assert public.search("movie", "director", "X & Y") == [
        dict(ref="tmdb:4", name="张 三", hint="作品"),
        dict(ref="tmdb:7", name="张 三", hint="Acting"),
    ]
    (req,) = sent
    assert req.url.path == "/3/search/person"
    assert req.url.params["query"] == "X & Y"
    assert req.url.params["include_adult"] == "false"
    assert req.headers["authorization"] == "Bearer opaque.token"


def test_tmdb_movie_uses_role_not_department_and_filters_self_and_adult(
    api, monkeypatch
):
    monkeypatch.setenv("TMDB_API_KEY", "token")
    pending, sent = api
    movie = dict(
        id=10,
        title="示例",
        release_date="2023-02-03",
        original_title="Demo",
        poster_path="/poster.jpg",
    )
    person = dict(
        id=3,
        movie_credits=dict(
            cast=[
                dict(movie, id=11),
                dict(movie, id=12, character="Self"),
                dict(movie, id=13, adult=True),
            ],
            crew=[
                dict(movie, job="Director"),
                dict(movie, job="Director"),
                dict(movie, id=7, job="Writer"),
                dict(movie, id=8, job="Assistant Director", department="Directing"),
                dict(movie, id=9, job="Director", adult=True),
                dict(movie, id=1, title="...", job="Director"),
            ],
        ),
    )
    pending.extend([person, person])
    (directed,) = public.credits("movie", "director", "tmdb:3")
    (acted,) = public.credits("movie", "actor", "tmdb:3")
    assert directed == dict(
        kind="movie",
        ref="tmdb:10",
        title="示例",
        originalTitle="Demo",
        image="https://image.tmdb.org/t/p/w342/poster.jpg",
        year=2023,
        season=1,
    )
    assert acted == dict(directed, ref="tmdb:11")
    assert all(
        r.url.path == "/3/person/3"
        and r.url.params["append_to_response"] == "movie_credits"
        for r in sent
    )


def tmdb_cast(number):
    return dict(
        id=number, credit_id=f"{number:024x}", name="剧集", first_air_date="2023-02-03"
    )


def tmdb_credit(number, **fields):
    return dict(
        id=tmdb_cast(number)["credit_id"],
        credit_type="cast",
        media_type="tv",
        person=dict(id=3),
        media=dict(id=number, **fields),
    )


def test_tmdb_confirmed_seasons_including_guest_excludes_specials_and_wrong_show(
    api, monkeypatch
):
    monkeypatch.setenv("TMDB_API_KEY", "token")
    pending, sent = api
    cast = tmdb_cast(8)
    pending.extend(
        [
            dict(
                id=3,
                tv_credits=dict(
                    cast=[
                        cast,
                        cast,
                        dict(cast, credit_id="../../"),
                        dict(tmdb_cast(9), genre_ids=[10767]),
                        dict(tmdb_cast(11), adult=True),
                    ]
                ),
            ),
            tmdb_credit(
                8,
                seasons=[
                    dict(season_number=0),
                    dict(season_number=True),
                    dict(season_number=4, show_id=8),
                ],
                episodes=[
                    dict(season_number=2),
                    dict(season_number=4),
                    dict(season_number=1, show_id=99),
                    dict(season_number=5, episode_type="special"),
                ],
            ),
        ]
    )
    rows = public.credits("series", "actor", "tmdb:3")
    assert [(row["ref"], video_input(row).season) for row in rows] == [
        ("tmdb:8", 4),
        ("tmdb:8", 2),
    ]
    assert [r.url.path for r in sent] == [
        "/3/person/3",
        "/3/credit/" + cast["credit_id"],
    ]
    assert sent[0].url.params["append_to_response"] == "tv_credits"


def test_tmdb_root_level_credit_seasons_are_also_matched(api, monkeypatch):
    monkeypatch.setenv("TMDB_API_KEY", "token")
    pending, _ = api
    top = dict(id=3, tv_credits=dict(cast=[tmdb_cast(5)]))
    detail = tmdb_credit(5)
    pending.extend(
        [
            top,
            dict(
                detail,
                seasons=[dict(season_number=2)],
                episodes=[dict(season_number=1)],
            ),
            top,
            detail,
        ]
    )
    rows = public.credits("series", "actor", "tmdb:3")
    assert [r["season"] for r in rows] == [2, 1]
    with pytest.raises(ValueError, match="缺少演出季"):
        public.credits("series", "actor", "tmdb:3")


def test_tmdb_credit_mismatches_and_errors_do_not_return_a_partial_baseline(
    api, monkeypatch
):
    monkeypatch.setenv("TMDB_API_KEY", "token")
    pending, _ = api
    top = dict(id=3, tv_credits=dict(cast=[tmdb_cast(5), tmdb_cast(6)]))
    for bad in (
        dict(person=dict(id=1)),
        dict(credit_type="crew"),
        dict(media=dict(id=6)),
        dict(media_type="movie"),
        dict(id="wrong"),
    ):
        pending.extend(
            [
                top,
                tmdb_credit(6, seasons=[dict(season_number=1)]),
                dict(tmdb_credit(5), **bad),
            ]
        )
        with pytest.raises(ValueError, match="演出资料不匹配"):
            public.credits("series", "actor", "tmdb:3")
    pending.extend(
        [
            dict(id=9),
            dict(id=3, tv_credits=dict(id=20)),
            dict(id=3),
            top,
            httpx.Response(429),
        ]
    )
    for reason in (
        "人物资料不匹配",
        "作品编号不匹配",
        "格式无效",
        "请求过于频繁",
        "请求过于频繁",
    ):
        with pytest.raises(ValueError, match=reason):
            public.credits("series", "actor", "tmdb:3")


def test_tmdb_bounds_requests_and_checks_deadline(api, monkeypatch):
    monkeypatch.setenv("TMDB_API_KEY", "token")
    pending, sent = api
    top = dict(id=3, tv_credits=dict(cast=[tmdb_cast(i) for i in range(1, 101)]))
    pending.append(top)
    pending.extend(
        tmdb_credit(i, seasons=[dict(season_number=2)]) for i in range(100, 90, -1)
    )
    assert len(public.credits("series", "actor", "tmdb:3")) == 10
    assert len(sent) == 11
    timer = iter([0, 3, 28])
    monkeypatch.setattr(public, "monotonic", lambda: next(timer))
    pending.append(top)
    with pytest.raises(ValueError, match="超时"):
        public.credits("series", "actor", "tmdb:3")
    assert len(sent) == 12


def claim(qid, rank="normal"):
    return dict(rank=rank, mainsnak=dict(datavalue=dict(value=dict(id=qid))))


def wikidata(entries):
    return [
        dict(query=dict(search=[dict(title=qid) for qid in [*entries, "Q2|Q9"]])),
        dict(entities=entries),
    ]


def test_wikidata_person_and_current_film_claims_by_role_after_key_change(
    api, monkeypatch
):
    pending, sent = api
    person = dict(
        id="Q1",
        labels={"zh": {"value": "测试"}},
        descriptions={"en": {"value": "Filmmaker"}},
        claims=dict(P31=[claim("Q5")]),
    )
    pending.extend(
        wikidata(dict(Q1=person, Q2=dict(person, id="Q2", claims={}), Q3=person))
    )
    assert public.search("movie", "actor", "测试") == [
        dict(ref="wikidata:Q1", name="测试", hint="Filmmaker")
    ]
    assert 'inlabel:"测试"' in sent[0].url.params["srsearch"]
    assert sent[1].url.params["ids"] == "Q1|Q2|Q3"
    monkeypatch.setenv("TMDB_API_KEY", "token")
    film = [claim("Q11424")]
    entries = {
        "Q3": dict(
            person,
            id="Q3",
            claims=dict(P31=film, P57=[claim("Q1")], P161=[claim("Q1", "deprecated")]),
        ),
        "Q4": dict(
            person,
            id="Q4",
            claims=dict(P31=film, P161=[claim("Q1")], P57=[claim("Q2")]),
        ),
        "Q5": dict(
            person,
            id="Q5",
            claims=dict(P31=[claim("Q5")], P57=[claim("Q1")], P161=[claim("Q1")]),
        ),
    }
    for role, prop, ref in (
        ("director", "P57", "wikidata:Q3"),
        ("actor", "P161", "wikidata:Q4"),
    ):
        pending.extend(wikidata(entries))
        (item,) = public.credits("movie", role, "wikidata:Q1")
        assert item["ref"] == ref and item["season"] == 1 and not item["image"]
        assert f"haswbstatement:{prop}=Q1" in sent[-2].url.params["srsearch"]
        assert sent[-2].url.params["srsort"] == "create_timestamp_desc"
    assert all(
        r.url.host == "www.wikidata.org" and "authorization" not in r.headers
        for r in sent
    )


def test_wikidata_bounded_batches(api):
    pending, sent = api
    pending.append(
        dict(query=dict(search=[dict(title=f"Q{i}") for i in range(1, 100)]))
    )
    pending.extend(
        dict(entities={f"Q{i}": {"missing": ""} for i in range(start, start + 12)})
        for start in range(1, 49, 12)
    )
    assert public.credits("movie", "actor", "wikidata:Q1") == []
    assert len(sent) == 5 and all(
        len(r.url.params["ids"].split("|")) == 12 for r in sent[1:]
    )


def test_wikidata_incomplete_batch_rejects_the_entire_baseline(api):
    pending, _ = api
    pending.extend(
        [
            dict(query=dict(search=[dict(title="Q1"), dict(title="Q2")])),
            dict(
                entities=dict(
                    Q1=dict(
                        id="Q1",
                        labels={"zh": {"value": "测试"}},
                        claims=dict(P31=[claim("Q11424")], P161=[claim("Q3")]),
                    )
                )
            ),
        ]
    )
    with pytest.raises(ValueError, match="格式无效"):
        public.credits("movie", "actor", "wikidata:Q3")


def test_tvmaze_explicit_guest_seasons_and_single_season_main_cast_only(api):
    pending, sent = api

    def links(uid):
        return dict(show=dict(href=f"https://api.tvmaze.com/shows/{uid}"))

    def show(uid, numbers):
        return dict(
            id=uid,
            name="测试",
            type="Scripted",
            premiered="2022-01-01",
            image=dict(medium="https://invalid.invalid/x.jpg"),
            _embedded=dict(seasons=[dict(number=n) for n in numbers]),
        )

    def cast(uid):
        return dict(_links=links(uid), _embedded=dict(show=dict(id=uid)))

    def guest(uid, season, kind="regular"):
        return dict(
            _embedded=dict(episode=dict(type=kind, season=season, _links=links(uid)))
        )

    pending.extend(
        [
            [
                dict(
                    person=dict(
                        id=1,
                        name="演 员",
                        country={"name": "Canada"},
                        birthday="1988-11-01",
                    )
                )
            ],
            [
                cast(7),
                cast(9),
                cast(12),
                dict(cast(8), self=True),
                dict(cast(8), _links=links(999)),
            ],
            [
                guest(7, 2),
                guest(7, 2),
                guest(7, 3, "special"),
                guest(7, 9),
                guest(8, True),
                guest(13, 1),
                guest("../../", 1),
            ],
            dict(show(13, [1]), type="Talk Show"),
            show(12, [1, 2]),
            show(9, [1]),
            show(7, [1, 2, 3]),
        ]
    )
    assert public.search("series", "actor", "演员") == [
        dict(ref="tvmaze:1", name="演 员", hint="Canada · 1988-11-01")
    ]
    rows = public.credits("series", "actor", "tvmaze:1")
    assert {(r["ref"], r["season"]) for r in rows} == {("tvmaze:9", 1), ("tvmaze:7", 2)}
    assert all(r["year"] == 2022 and not r["image"] for r in rows)
    assert [r.url.path for r in sent[:3]] == [
        "/search/people",
        "/people/1/castcredits",
        "/people/1/guestcastcredits",
    ]
    assert all(r.url.host == "api.tvmaze.com" for r in sent)
