"""Film identity, single-episode evidence and release selection."""

import pytest

from subscriptions.video.library import folder_keys
from subscriptions.video.matching import (
    EPISODE,
    canonical,
    episode_number,
    match,
    rank,
    select,
    work_names,
)
from subscriptions.video.model import Video


@pytest.fixture
def movie():
    return Video(
        kind="movie",
        title="灯塔",
        originalTitle="Demo: Beacon",
        year=2026,
        ref="tmdb:71",
    )


@pytest.fixture
def series():
    return Video(
        kind="series",
        title="试播剧",
        originalTitle="Demo Orbit",
        season=2,
        ref="tmdb:81",
        year=2025,
    )


@pytest.mark.parametrize(
    "name",
    [
        "灯塔（２０２６）[1080p] 中字",
        "Demo.Beacon.2026.1080p.BluRay.x265-GROUP.mkv",
        "【字幕组】灯塔.Demo.Beacon.2026 [720p]",
        "[Group] [灯塔] [2026] 4K",
        "Demo - Beacon [tmdbid=71] [1080p]",
        "灯塔 (2026) [tmdbid=71]",
        "[灯塔].2026",
        "Demo.Beacon {tmdb-71} 2026",
        "Demo.Beacon.2026.1920x1080.BluRay",
    ],
)
def test_movie_needs_full_localized_or_original_name(movie, name):
    assert match(movie, name) == 1


@pytest.mark.parametrize(
    "name",
    [
        "灯塔",
        "灯塔.2025.1080p",
        "灯塔 2026 (2027)",
        "灯塔 2025 [tmdbid=71]",
        "Demo.Beacon.2026.tmdbid_72",
        "灯塔 [tmdbid=71] [tmdbid=72]",
        "灯塔.2026.tmdbid=abc",
        "灯塔.2026_tmdbid=0",
        "灯塔 2026 预告片",
        "灯塔 2026 Sample.mkv",
        "灯塔 2026 Part.2",
        "灯塔 2026 S01E01",
        "灯塔 2026 S01E01E02",
        "灯塔.2026.S01",
        "灯塔.2026.EP03",
        "灯塔.2026.OST",
        "灯塔.2026.SOUNDTRACK",
        "灯塔.2026.720p.exe",
        "[Trailer] 灯塔.2026",
        "Demo.Beacon.II.2026",
        "Demo.Beacon.2026.Part.Two",
        "Demo Beacon 2 2026",
        "灯塔2.2026",
        "The.Demo.Beacon.2026",
        "2026.mkv",
        "1080p [tmdbid=71]",
        "Demo Beacon [tmdbid=71] 2024",
        "灯塔.2026.完整合集",
        "灯塔.2026.1080p.花絮",
        None,
        " ",
        "x" * 513,
    ],
)
def test_wrong_year_identity_or_supplement_must_not_download(movie, name):
    assert match(movie, name) is None


def test_implicit_year_or_identifier_never_uses_the_first_name_hit(movie):
    movie.year = 0
    assert match(movie, "灯塔 2026") is None
    assert match(movie, "灯塔 2026 [tmdbid=71]") == 1
    movie.ref = "wikidata:Q71"
    assert match(movie, "灯塔 [tmdbid=71]") is None


def test_numeric_and_punctuated_original_titles():
    movie = Video(kind="movie", title="1917", year=2019, ref="wikidata:Q11")
    assert match(movie, "1917.2019.1080p") == 1
    assert match(movie, "1917.2020") is None
    assert canonical("The Director’s Cut") == canonical("The.Directors_Cut")
    assert canonical("流浪地球2") == canonical("流浪地球 ２")
    titled = Video(kind="movie", title="The Collection", year=2013, ref="tmdb:1")
    assert match(titled, "The.Collection.2013.1080p") == 1


@pytest.mark.parametrize(
    "name,n",
    [
        ("Demo.Orbit.S02E04.1080p", 4),
        ("Demo.Orbit.2025.2x07.WEB-DL", 7),
        ("[发布组] Demo Orbit Season 2 Episode 10", 10),
        ("Demo.Orbit.S02.EP02v2-x265", 2),
        ("试播剧.Ｓ０２Ｅ０３.1080P", 3),
        ("试播剧 第2季 第16集", 16),
        ("试播剧第二季第十一集", 11),
        ("试播剧（2025）第 二 季 · 第两百零三集", 203),
        ("试播剧第二季 第一百二十三話", 123),
        ("试播剧 (2025) S02E03 [tmdbid=81]", 3),
        ("【组名】试播剧 Demo Orbit S02E02-1080p", 2),
        ("试播剧.S02E02.2160p", 2),
    ],
)
def test_episode_token_is_unambiguous(series, name, n):
    assert match(series, name) == n


@pytest.mark.parametrize(
    "name",
    [
        "Demo.Orbit.2012.S02E03",
        "Demo.Orbit.S02E03.(2012)",
        "Demo.Orbit.S02E03[tmdbid=1]",
        "Demo.Orbit.S01E01",
        "Demo.Orbit.S02E00",
        "Demo.Orbit.S02E5001",
        "Demo.Orbit.S02E02E03",
        "Demo.Orbit.S02E02.E03",
        "Demo.Orbit.S02E02+E03",
        "Demo.Orbit.S02E02-04",
        "Demo.Orbit.S02E02 - 04",
        "Demo.Orbit.S02E02~04",
        "Demo.Orbit.S02E02.–.04",
        "Demo.Orbit.S02E02 to E04",
        "Demo.Orbit.S02E02 04",
        "Demo.Orbit.S02E02.S02E04",
        "Demo.Orbit.2x3-2x4",
        "Demo.Orbit.S02E02 Complete",
        "Demo.Orbit.S02E02.Season.03",
        "Demo.Orbit.S02E02 (S02E04)",
        "Demo.Orbit.S02E02.Sample",
        "Demo.Orbit.E02",
        "S02E02",
        "Episode 1",
        "2x1",
        "1080p",
        "试播剧 第2季第1集 至 第2集",
        "试播剧第2季第1集 全十二集",
        "试播剧第一季第三集",
        "试播剧第二季1-2集",
        "试播剧 第2季 第3集~4集",
        "试播剧第2季第23集特别篇",
        "试播剧2 S02E03",
        "试播剧.S02E01.合集",
    ],
)
def test_episodes_reject_ranges_packs_and_ambiguous_filenames(series, name):
    assert match(series, name) is None


def test_catalogue_reuses_the_same_identity_and_season_parser(series):
    series.total = 12
    assert match(series, series.target(12)) == 12
    assert match(series, series.target(13)) is None
    assert match(series, "S02E12 [tmdbid=81]") is None
    assert work_names(series) & folder_keys(series.target(5))
    assert "tmdb:81" in folder_keys(series.target(5))
    assert episode_number(EPISODE.search("标题第十二季第九十九集")) == (12, 99)


def test_quality_seeders_and_exclusions(series):
    series.skip = [2]

    def release(n, quality, seeders=None):
        row = dict(title=f"Demo.Orbit.S02E{n:02}.{quality}")
        if seeders is not None:
            row["seeders"] = seeders
        return row

    candidates = [
        release(1, "1080p", 5),
        release(2, "720p", 2),
        release(3, "1080p", 4),
        release(4, "2160p", 0),
        release(4, "1080p", 200),
        release(4, "1080p.简中", 20),
        release(4, "1080p.简中.HEVC", 3),
        release(4, "1080p.CHS.x265", 10),
        release(4, "2160p"),
        release(5, "2160p", 0),
        release(6, "1080p"),
    ]
    rows, picks = select(series, candidates, {1}, {3})
    assert set(picks) == {4, 6} and picks[4]["title"] == candidates[7]["title"]
    assert [r["reason"] for r in rows[:4]] == [
        "已入库",
        "已忽略",
        "任务未结束",
        "暂无做种",
    ]
    assert all(r["reason"] == "有更优版本" for r in rows[4:7])
    assert not rows[7]["reason"]
    assert rank("4K") > rank("1080p_CHS_HEVC") > rank("1080p") > rank("720p.简中")
    assert all("reason" not in x for x in candidates)


def test_other_provider_markers_cannot_override_identity(series, movie):
    series.ref = "tvmaze:11"
    assert match(series, "试播剧 S02E01 [tvmaze:11]") == 1
    assert match(series, "试播剧 S02E01 [tvmazeid=12]") is None
    assert match(series, "试播剧 S02E01 [tvmazeid=abc]") is None
    movie.ref = "wikidata:Q88"
    assert match(movie, "灯塔 (2026) [wikidata:Q89]") is None
    assert match(movie, "灯塔 (2026) [wikidata:Q88]") == 1
    assert match(movie, "灯塔 (2026) [tvmaze:11]") is None
