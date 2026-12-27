"""Discovery limits and operator-visible outcomes without external traffic."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from test_archive_identity import MOVIE, SERIES

from subscriptions.video import (
    archive,
    catalogue,
    library,
    matching,
    resources,
    selection,
    service,
    state,
    trackers,
)


def test_index_deadline_response_and_public_index_policy(monkeypatch):
    args = ("http://fixture.invalid", "token", "search")
    with pytest.raises(resources._Unavailable, match="超时"):
        resources._request(*args, deadline=0)
    for code, error in [(404, resources._Unavailable), (200, resources._BatchFailure)]:
        monkeypatch.setattr(
            httpx,
            "stream",
            Mock(return_value=nullcontext(httpx.Response(code, content=b"bad json"))),
        )
        with pytest.raises(error) as exc:
            resources._request(*args)
        assert type(exc.value) is error
    monkeypatch.setattr(resources, "_public_indexers", lambda *a: [])
    with pytest.raises(resources._Stop):
        resources._prowlarr("Demo", "movie", args[:2])
    for categories in ["movie", [{"id": True}]]:
        assert not resources._category_matches(categories, "movie")


def test_bad_index_identity_and_submission_receipts(monkeypatch):
    assert not resources._digest(3)
    assert resources._hash(dict(magnetUrl="magnet:bad")) is None
    assert resources._count("10") == 10
    monkeypatch.setattr(resources, "prowlarr", lambda: False)
    monkeypatch.setattr(
        resources, "fetch", lambda url: '{"torrents":[{"name":"Demo"}]}'
    )
    assert not list(resources._search("Demo", "movie"))
    monkeypatch.setenv("VIDEO_PUBLIC_TRACKERS", "udp://test.invalid/announce")
    with pytest.raises(ValueError, match="TRACKERS"):
        trackers.submission_url(dict(kind="movie", url="magnet:bad"))
    with pytest.raises(ValueError, match="核实"):
        selection._receipt({}, None)
    assert list(matching.title_prefixes("[a][b][c][d]Demo"))[-1] == "Demo"
    assert matching.match(SimpleNamespace(kind="unknown"), "Demo") is None


def test_archive_fallback_stops_on_active_movie_and_unsafe_queries(monkeypatch):
    monkeypatch.setattr(archive, "enabled", lambda: True)
    fallback = Mock(return_value=([], ["secondary", "primary"]))
    monkeypatch.setattr(archive, "releases", fallback)
    indexed = Mock(return_value=([{"seeders": 3}], []))
    monkeypatch.setattr(resources, "_indexed", indexed)
    assert resources.releases(MOVIE, {}) == indexed.return_value
    indexed.return_value = ([], ["primary"])
    assert (
        resources.releases(MOVIE.model_copy(update={"title": "\n"}), {})
        == indexed.return_value
    )
    fallback.assert_not_called()
    assert resources.releases(MOVIE, {}) == ([], ["primary", "secondary"])
    fallback.assert_called_once_with(MOVIE)


def test_catalogue_search_episode_error_and_incomplete_season(monkeypatch):
    monkeypatch.setattr(archive, "enabled", lambda: True)
    assert "Internet Archive" in service.sources()["movie"]
    search = Mock(return_value=[MOVIE])
    monkeypatch.setattr(catalogue, "search", search)
    assert service.discover("movie", "Demo") == [MOVIE]
    search.assert_called_once_with("movie", "Demo", 1)
    assert service.disc_key(dict(sha1="b" * 40, size=0)) is None
    monkeypatch.setattr(library, "private_enabled", lambda: False)
    assert service.review(
        SimpleNamespace(kind="av", total=1), {}, {}, set(), service.Scan()
    ).errors
    monkeypatch.setattr(catalogue, "season_info", Mock(side_effect=OSError()))
    result = service.review(SERIES, {}, {}, set(), service.Scan(), preview=True)
    assert "暂停本次匹配" in state.hint("series", dict(errors=result.errors), "异常")
    assert not result.picks
    assert not service.finish(dict(total=2, skip=[]), dict(have=[2]), set())
    assert "暂无" in state.hint("series", dict(at=1), "")
    assert "跟上" in state.hint("series", dict(at=1, aired=[1]), "")
    assert "尚未找到" in state.hint("movie", dict(at=1), "")
