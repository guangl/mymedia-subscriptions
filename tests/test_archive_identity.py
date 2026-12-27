"""Check Archive catalogue, physical originals and derivatives without any network."""

import pytest

from subscriptions.video import archive, matching
from subscriptions.video.model import Video

MOVIE = Video(
    kind="movie",
    ref="tmdb:26",
    title="北城燈火",
    originalTitle="Northern Lights",
    year=1941,
)
SERIES = Video(
    kind="series",
    ref="tvmaze:29",
    title="北城公寓",
    originalTitle="iHouse",
    year=2009,
    total=20,
)
KEY = "fixture"
SHA1 = "a" * 40


def file(name, *, original=None, **fields):
    record = dict(
        name=name,
        source="original",
        height="480",
        length="4000",
        size="8555",
        sha1=SHA1,
    )
    if original:
        record.update(source="derivative", original=original)
    return dict(record, **fields)


def item(title, *files, date="1941"):
    return dict(
        metadata=dict(identifier=KEY, title=title, date=date),
        files=[
            dict(name=KEY + "_archive.torrent", format="Archive BitTorrent"),
            *files,
        ],
    )


def dvd(
    *,
    title="北城公寓 I House 2009 DVD",
    name="I House.iso",
    date="2009-08-05",
    extra=(),
):
    return item(
        title,
        file(name, format="ISO Image", height=None, length=None),
        *extra,
        date=date,
    )


@pytest.mark.parametrize(
    "title,name",
    [
        ("Northern Lights 北城燈火 1941", "Northern Lights 北城燈火 1941.mp4"),
        (
            "Northern Lights (Bei Cheng Deng Huo)",
            "Northern_Lights_1941_divx5_denoised.avi",
        ),
        ("Northern Lights", "Northern.Lights.1941.1080p.WEB-DL.x264.AAC.mkv"),
        ("北城灯火", "北城燈火 (1941) [tmdbid=26].mp4"),
    ],
)
def test_title_and_encoding_must_agree_before_synthesizing_a_release(title, name):
    release = archive._item(MOVIE, item(title, file(name)))
    assert release["_file"] == dict(path=f"{KEY}/{name}", size=8555, sha1=SHA1)
    assert matching.match(MOVIE, release["title"]) == 1
    assert "_disc" not in release


def test_catalogue_and_transcoded_media_have_one_verified_origin(monkeypatch):
    name = "northern_lights.mpeg"
    data = item(
        "Northern Lights (北城燈火)",
        file(name),
        file("northern_lights_512kb.mp4", original=name, height="240"),
        file("northern_lights.mp4", original=name),
        file("northern_lights.ogv", original=name),
        file("northern_lights-zh-hans.srt"),
    )
    monkeypatch.setattr(
        archive.transport,
        "query",
        lambda q: [dict(data["metadata"], year=1941)],
    )
    monkeypatch.setattr(archive.transport, "metadata", lambda key: data)
    [release], errors = archive.releases(MOVIE)
    assert not errors and release["_file"]["path"] == KEY + "/northern_lights.mp4"


@pytest.mark.parametrize(
    "name",
    [
        "Another Film (1941).mp4",
        "North ernLights (1941).mp4",
        "Northern 1941 Lights.mp4",
        "Northern Lights 1941 Alternate Movie.avi",
        "Northern Lights 1966.mp4",
        "Northern Lights 1941 [tmdbid=87].mp4",
        "Northern Lights 1941 [tmdbid=26] [tmdbid=87].mp4",
        "Northern Lights 1941 [tmdbid=bad].mp4",
        "Northern Lights 1941 [tvmaze=29].mp4",
        "Northern Lights 1941 S01E01.mkv",
        "Northern Lights 1941 Part 1.mp4",
        "Northern Lights 1941 trailer.mp4",
    ],
)
def test_catalogue_identity_cannot_override_a_contradictory_filename(name):
    assert archive._item(MOVIE, item("Northern Lights", file(name))) is None


@pytest.mark.parametrize("field", ["tmdbId", "tmdb-id", "tmdb_id"])
def test_explicit_source_ids_must_also_match_in_metadata_and_file_records(field):
    data = item("Northern Lights", file("Northern Lights 1941.mp4"))
    data["metadata"][field] = 87
    assert archive._item(MOVIE, data) is None
    data["metadata"][field] = "26"
    data["files"][1][field] = 87
    assert archive._item(MOVIE, data) is None
    data["files"][1][field] = 26
    assert archive._item(MOVIE, data)


@pytest.mark.parametrize(
    "records",
    [
        [file("Northern Lights.mp4", original="missing.mpeg")],
        [
            file("Another Film.mpeg"),
            file("Northern Lights.mp4", original="Another Film.mpeg"),
        ],
        [
            file("Northern Lights.mpeg"),
            file("Another Film.mp4", original="Northern Lights.mpeg"),
        ],
        [
            file("Northern Lights.mpeg"),
            file("Northern Lights.mp4", original="different.mpeg"),
        ],
        [file("Northern Lights.mp4"), file("Another Film.avi", height=0)],
        [file("Northern Lights.mp4"), file("Northern Lights.mkv")],
        [file("Northern Lights.mp4", private=True)],
    ],
)
def test_orphans_compilations_and_conflicting_derivatives_are_rejected(records):
    assert archive._item(MOVIE, item("Northern Lights", *records)) is None


@pytest.mark.parametrize(
    "title,filename",
    [
        ("北城公寓 S02E03", "北城公寓 S01E03.mp4"),
        ("北城公寓 S01E03", "北城公寓 S02E03.mp4"),
        ("北城公寓 S01E03", "北城公寓 S01E04.mp4"),
        ("北城公寓 S01E03-E04", "北城公寓 S01E03.mp4"),
        ("北城公寓 S01E03", "北城公寓 S01E03-E04.mp4"),
        ("北城公寓 S01E03", "北城公寓 S01E03 [tvmazeid=30].mp4"),
    ],
)
def test_exact_episode_required_for_both_title_and_file(title, filename):
    assert archive._item(SERIES, item(title, file(filename), date=2009)) is None


def test_a_derivative_cannot_switch_to_another_episode():
    name = "北城公寓 S01E03.mpeg"
    record = file("北城公寓 S01E03.mp4", original=name)
    data = item("北城公寓 S01E03", file(name), record, date=2009)
    assert matching.match(SERIES, archive._item(SERIES, data)["title"]) == 3
    record["name"] = "北城公寓 S01E04.mp4"
    assert archive._item(SERIES, data) is None


@pytest.mark.parametrize(
    "total,skip,expected", [(20, [1, 3], 2), (0, [1, 2], 3), (0, [], 1)]
)
def test_disc_is_only_a_pending_target_for_the_first_requested_episode(
    monkeypatch, total, skip, expected
):
    monkeypatch.setenv("VIDEO_DVD_EPISODES", "1")
    show = SERIES.model_copy(update=dict(total=total, skip=skip))
    release = archive._item(show, dvd())
    assert release["_disc"] is True and "待核对片头" in release["title"]
    assert release["_file"]["path"] == KEY + "/I House.iso"
    assert matching.match(show, release["title"]) == expected


@pytest.mark.parametrize(
    "data",
    [
        dvd(title="北城公寓 S02E08 2009 DVD"),
        dvd(title="北城公寓 2009 S01E01 DVD"),
        dvd(title="北城公寓 第一季第二集 2009 DVD"),
        dvd(title="北城公寓 2009 DVD S01E01-E03"),
        dvd(title="北城公寓 2009 DVD 第1季"),
        dvd(title="北城公寓 2009"),
        dvd(date="2010"),
        dvd(name="北城公寓 S01E02.iso"),
        dvd(name="Other.iso"),
        dvd(extra=[file("I House 2.iso", format="ISO Image")]),
        dvd(extra=[file("sample.iso", format="ISO Image")]),
        dvd(extra=[file("I House S01E02.mp4")]),
    ],
)
def test_labeled_or_ambiguous_disc_is_not_an_unmarked_season_container(
    monkeypatch, data
):
    monkeypatch.setenv("VIDEO_DVD_EPISODES", "1")
    assert archive._item(SERIES, data) is None


def test_disc_requires_explicit_opt_in_first_season_and_remaining_episode(monkeypatch):
    monkeypatch.delenv("VIDEO_DVD_EPISODES", raising=False)
    assert archive._item(SERIES, dvd()) is None
    monkeypatch.setenv("VIDEO_DVD_EPISODES", "1")
    for change in (dict(season=2), dict(year=0), dict(total=2, skip=[1, 2])):
        assert archive._item(SERIES.model_copy(update=change), dvd()) is None


def test_conflicting_episode_in_search_and_detail_pages_is_never_accepted(monkeypatch):
    result = dict(identifier=KEY, title="北城公寓 S01E02", year=2009)
    data = item("北城公寓 S01E03", file("北城公寓 S01E03.mp4"), date=2009)
    monkeypatch.setattr(archive.transport, "query", lambda query: [result])
    monkeypatch.setattr(archive.transport, "metadata", lambda key: data)
    assert archive.releases(SERIES) == ([], [])
