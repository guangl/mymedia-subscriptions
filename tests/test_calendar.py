from contextlib import nullcontext

import httpx
import pytest

from subscriptions import anibt, calendar_feed, providers


def test_fallback_and_cache(monkeypatch):
    calls = []

    def primary():
        calls.append(1)
        raise OSError()

    html = '<h2>周二</h2><div class="anibt-weekly-slot"><img src="https://r2.anibt.net/a.webp"><a href="/anime/123"><h3 title="示例">示例</h3></a></div>'
    monkeypatch.setattr(calendar_feed, "fetch", lambda url: html.encode())
    cache = calendar_feed.Calendar()
    assert cache.load(primary, str)[0]["day"] == 2
    assert cache.load(primary, str)[0]["bgm"] == 123
    assert not calls


def test_no_empty_fallback(monkeypatch):
    monkeypatch.setattr(calendar_feed, "fetch", lambda url: b"")
    with pytest.raises(ValueError):
        calendar_feed.Calendar().load(list, str)


def test_airing_times_and_episode():
    parser = calendar_feed.Weekly()
    parser.feed(
        '<h2>周六</h2><div class="anibt-weekly-slot"><span>00:00</span><a href="/anime/2"><h3 title="作品">作品</h3><span>第13集</span></a></div><div class="anibt-weekly-slot"><span>待公布</span><a href="/anime/3"><h3 title="未定">未定</h3></a></div>'
    )
    assert parser.rows[0]["episode"] == 13 and parser.rows[0]["airTime"] == "00:00"
    assert "airTime" not in parser.rows[1]


def test_seasons(monkeypatch):
    monkeypatch.setattr(
        calendar_feed, "china_now", lambda: calendar_feed.datetime(2026, 12, 31)
    )

    def response(path):
        if "2027-WINTER" not in path:
            raise ValueError("unknown")
        return {
            "byWeekday": [
                {
                    "animes": [
                        {
                            "kind": "TV",
                            "title": {"chinese": "作品", "japanese": "アニメ"},
                            "bgmId": 1,
                            "episodes": 12,
                            "airingAt": 1798215780,
                            "scheduleStatus": "scheduled",
                            "weekday": 0,
                        }
                    ]
                }
            ]
        }

    monkeypatch.setattr(anibt.api, "get", response)
    cache = calendar_feed.Calendar()
    row = cache.season(2027 * 4)[0]
    assert (row["total"], row["day"], row["airTime"]) == (12, 7, "00:23")
    for key in (2027 * 4 + 1, 2026 * 4 + 2, "invalid"):
        with pytest.raises(ValueError):
            cache.season(key)


def test_poster_fields():
    parser = calendar_feed.Weekly()
    parser.feed(
        '<h2>周六</h2><div class="anibt-weekly-slot"><span>00:23</span><a href="/anime/12"><h3 title="中文 / 原名">中文</h3><span>第13集</span><span class="anibt-poster-rating" title="评分 5.7"></span><span>15 条资源</span></a></div>'
    )
    item = parser.rows[0]
    assert (
        item["airTime"],
        item["originalTitle"],
        item["episode"],
        item["rating"],
        item["resourceStatus"],
    ) == ("00:23", "原名", 13, 5.7, "15 条资源")


def test_anibt_cache_and_backoff(monkeypatch):
    client = anibt.Public(30)
    calls = []

    def request(method, url, **kwargs):
        calls.append(dict(kwargs["headers"]))
        status = [200, 304, 429][len(calls) - 1]
        return httpx.Response(
            status,
            request=httpx.Request(method, url),
            json={"ok": True, "data": {"total": 1}},
            headers={"etag": "version", "Retry-After": "30"},
        )

    monkeypatch.setattr(
        httpx, "stream", lambda *a, **kw: nullcontext(request(*a, **kw))
    )
    key = "/api/seasons/anime"
    assert client.get(key) == client.get(key) == client.get(key, ttl=0)
    assert len(calls) == 2 and calls[1]["If-None-Match"] == "version"
    with pytest.raises(httpx.HTTPStatusError):
        client.get(key + "?query=demo")
    with pytest.raises(ValueError):
        client.get(key + "?query=demo")
    assert len(calls) == 3


def test_official_series_numbers():
    rows = [{"ep": n} for n in (1, 171, 182, 184)]
    result = anibt.mapped(
        rows, [{"seriesFrom": 171, "seriesTo": 183, "episodeFrom": 1}]
    )
    assert [r["ep"] for r in result] == [1, 1, 12, 184]
    assert rows[1]["ep"] == 171


def test_calendar_keeps_preview_and_prefers_full_poster(monkeypatch):
    base = "https://r2.anibt.net/anime_covers/bgm12/" + "a" * 64
    thumb = base + "/v4/w240.webp"
    row = {"bgm": 12, "image": thumb, "title": "示例"}
    monkeypatch.setattr(providers.calendar, "load", lambda *_: [row])
    monkeypatch.setattr(
        providers.calendar, "season", lambda _: [{"bgm": 12, "image": base + ".png"}]
    )
    show = providers.anime_search("")[0]
    assert show["image"] == thumb
    assert show["poster"] == base + ".png"
    assert providers.poster_url(row, {}) == base + ".jpg"
    assert providers.poster_url({"image": "other.webp"}, {}) == "other.webp"
