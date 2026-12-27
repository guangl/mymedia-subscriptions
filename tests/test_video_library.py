"""Local inventory uses existing filenames only, no catalogue or network."""

import os
from pathlib import Path

import pytest

from subscriptions.video import library
from subscriptions.video.model import Video


@pytest.fixture
def roots(tmp_path, monkeypatch):
    base = tmp_path.resolve()
    monkeypatch.delenv("LIBRARY", raising=False)
    monkeypatch.delenv("STAGE", raising=False)
    paths = {}
    for kind, name in library.ENV.items():
        path = base / (library.PRIVATE if kind == "av" else kind)
        path.mkdir()
        (path / library.MARKER).touch()
        monkeypatch.setenv(name, str(path))
        paths[kind] = path
    return paths


@pytest.fixture
def movie():
    return Video(
        kind="movie",
        title="灯塔",
        originalTitle="Demo Beacon",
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
        year=2025,
        ref="tmdb:81",
        total=12,
    )


@pytest.fixture
def private():
    return Video(kind="av", title="ZZZ-005", ref="av:ZZZ-005")


def video(root, name):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"local inventory fixture")
    return path


@pytest.mark.parametrize(
    "name",
    [
        "灯塔 (2025)/灯塔.mkv",
        "灯塔 [tmdbid=71] (2025)/灯塔.mkv",
        "灯塔 (2026) [tmdbid=72]/灯塔.mkv",
        "灯塔 (2026) [tmdbid=71] [tmdbid=72]/灯塔.mkv",
        "灯塔 (2026) [tmdbid=abc]/灯塔.mkv",
        "灯塔 (2026)/灯塔 2025 [tmdbid=71].mkv",
        "灯塔 (2026)/灯塔 2026 [tmdbid=71] [tmdbid=72].mkv",
        "灯塔 (2026)/灯塔.sample [tmdbid=71].mkv",
        "灯塔 (2026)/灯塔 2026 S02E03 [tmdbid=71].mkv",
        "灯塔 (2026)/.灯塔.mkv",
        "灯塔 (2026) Trailer/灯塔.mkv",
    ],
)
def test_folder_and_file_must_not_conflict_with_movie_identity(roots, movie, name):
    video(roots["movie"], name)
    assert not library.inventory(movie)


@pytest.mark.parametrize(
    "name",
    [
        "灯塔（２０２６）[1080p].mkv",
        "[Group] Demo.Beacon.2026.1080p.mp4",
        "灯塔 (2026)/Demo Beacon.mkv",
        "Demo Beacon (2026) [tmdbid=71]/灯塔.mkv",
        "另一个译名 (2026) [tmdbid=71]/另一个译名 (2026) [tmdbid=71].mkv",
        "灯塔 (2026) [tmdbid=71]/灯塔 (2026) [tmdbid=71].mkv",
    ],
)
def test_localized_movies_and_trusted_folders(roots, movie, name):
    path = video(roots["movie"], name)
    assert library.inventory(movie) == {1: [path]}


def test_numeric_title_and_provider_number_are_not_release_years(roots):
    show = Video(kind="movie", title="1917", year=2019, ref="tmdb:2021")
    current = video(roots["movie"], "1917 (2019) [tmdbid=2021]/1917.mkv")
    video(roots["movie"], "1917 (2020) [tmdbid=2021]/1917.mkv")
    assert library.inventory(show) == {1: [current]}


@pytest.mark.parametrize(
    "name",
    [
        "Demo Orbit (2024)/Demo Orbit S02E02.mkv",
        "Demo Orbit [tmdbid=81] (2024)/S02E02.mkv",
        "试播剧 (2025) [tmdbid=99]/S02E02.mkv",
        "试播剧/Season 01/Demo Orbit S02E02.mkv",
        "试播剧/Season 02/Demo Orbit S01E02.mkv",
        "试播剧/Season 02/Another Orbit S02E02.mkv",
        "试播剧/Season 02/Demo Orbit (2024) S02E02.mkv",
        "试播剧/Season 02/S02E02 [tmdbid=99].mkv",
        "试播剧/Season 02/S02E02 [tmdbid=81] [tmdbid=99].mkv",
        "试播剧/Season 02/S02E02.SAMPLE.mkv",
        "试播剧/Season 02/S02E02-E03.mkv",
        "试播剧/Season 02/S02E13.mkv",
        "试播剧/Season 02/.S02E02.mkv",
        "试播剧/Season 02/预告 S02E02.mkv",
        "Demo Orbit S02E01/S02E02.mkv",
        "Demo Orbit (2025) Season 03/S02E02.mkv",
    ],
)
def test_series_reject_other_works_wrong_seasons_and_non_episodes(roots, series, name):
    video(roots["series"], name)
    assert not library.inventory(series)


@pytest.mark.parametrize(
    "name",
    [
        "Demo Orbit/Season 02/S02E02.mkv",
        "Demo Orbit/S02/[Group] S02E02.mkv",
        "试播剧/第二季/试播剧第二季第二集.mkv",
        "试播剧第二季/试播剧第二季第二集.mkv",
        "Demo Orbit Season 02/S02E02.mkv",
        "Demo Orbit S02E02/S02E02.mkv",
        "Demo Orbit (2025) Season 02/S02E02.mkv",
        "试播剧/第2季/Ｓ０２Ｅ０２.mkv",
        "试播剧 (2025) [tmdbid=81]/S02E02 [tmdbid=81].mkv",
        "试播剧 (2025)/Demo Orbit S02E02.mkv",
        "【发布组】试播剧.Ｓ０２Ｅ０２.1080p.mkv",
    ],
)
def test_series_accept_known_titles_and_bare_episode_under_work_folder(
    roots, series, name
):
    path = video(roots["series"], name)
    assert library.inventory(series) == {2: [path]}


def test_private_library_retains_parts_not_samples_or_ordinary_files(roots, private):
    folder = roots["av"]
    parts = [video(folder, "ZZZ-005/ZZZ-005-CD1.mkv"), video(folder, "zzz005-CD2.mkv")]
    for name in (
        "ZZZ-005/ZZZ-006.mkv",
        "ZZZ-005/ZZZ-005.sample.mkv",
        "ZZZ-005/.ZZZ-005.mkv",
        "ZZZ-005/ZZZ-005 [tmdbid=71].mkv",
        "ZZZ-005 S02E02.mkv",
        "ZZZ-005 [bangumiid=81].mkv",
        "ZZZ-005 预告片.mkv",
        "ZZZ-005-ABC-123.mkv",
    ):
        video(folder, name)
    video(folder, "ZZZ-005.mp4").write_bytes(b"")
    assert set(library.inventory(private)[1]) == set(parts)


def test_replaced_directory_with_same_mtime_invalidates_scan_cache(roots, movie):
    root = roots["movie"]
    cache = {}
    assert not library.inventory(movie, cache)
    previous = root.stat()
    root.rename(root.with_name("previous"))
    root.mkdir()
    (root / library.MARKER).touch()
    new = video(root, "灯塔 (2026).mkv")
    os.utime(root, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    assert library.inventory(movie, cache) == {1: [new]}


def test_unchanged_top_level_reuses_index_but_reads_nested_changes(
    roots, series, monkeypatch
):
    root = roots["series"]
    (root / "试播剧").mkdir()
    cache = {}
    real = os.scandir
    calls = []

    def track(path):
        if path == root:
            calls.append(path)
        return real(path)

    monkeypatch.setattr(os, "scandir", track)
    assert not library.inventory(series, cache)
    current = video(root, "试播剧/Season 02/S02E01.mkv")
    assert library.inventory(series, cache) == {1: [current]}
    current.unlink()
    assert not library.inventory(series, cache)
    assert len(calls) == 1


def test_cached_private_directory_cannot_be_swapped_for_a_link(roots, private):
    root = roots["av"]
    folder = root / private.title
    folder.mkdir()
    index = library.LibraryIndex("av", root)
    folder.rmdir()
    outside = root.parent / "outside"
    video(outside, "ZZZ-005.mkv")
    folder.symlink_to(outside, target_is_directory=True)
    assert not list(index.files(private))


def test_symlinks_on_season_and_file_are_not_media(roots, series):
    root = roots["series"]
    folder = root / series.title
    folder.mkdir()
    target = video(root.parent / "outside", "S02E02.mkv")
    (folder / "Season 02").symlink_to(target.parent, target_is_directory=True)
    (folder / "S02E03.mkv").symlink_to(target)
    assert not library.inventory(series)


def test_separate_bind_paths_to_the_same_physical_directory_are_rejected(
    roots, monkeypatch
):
    original = Path.samefile
    aliases = {roots["movie"], roots["av"]}

    def samefile(self, other):
        if {self, other} == aliases:
            return True
        return original(self, other)

    monkeypatch.setattr(Path, "samefile", samefile)
    for kind in ("av", "movie"):
        with pytest.raises(ValueError):
            library.root(kind)


def test_private_marker_and_root_aliases_cannot_authorize_ordinary_library(
    roots, monkeypatch
):
    path = roots["movie"].parent / "other" / ".PRIVATE-VIDEO" / "movies"
    path.mkdir(parents=True)
    (path / library.MARKER).touch()
    monkeypatch.setenv("MOVIE_LIBRARY", str(path))
    with pytest.raises(ValueError):
        library.root("movie")
    marker = roots["av"] / library.MARKER
    marker.unlink()
    marker.symlink_to(path / library.MARKER)
    with pytest.raises(ValueError):
        library.root("av")


def test_stored_discs_do_not_change_remote_release_matching(roots, movie, series):
    first = video(roots["movie"], "Demo Beacon (2026) CD1.mkv")
    second = video(roots["movie"], "灯塔 (2026)/灯塔 (2026) Disc 02.mkv")
    video(roots["movie"], "Demo Beacon Disc 2 (2026).mkv")
    video(roots["movie"], "Demo Beacon (2026) Part Two.mkv")
    assert set(library.inventory(movie)[1]) == {first, second}
    episode = video(roots["series"], "试播剧/S02E01-CD1.mkv")
    assert library.inventory(series) == {1: [episode]}
    assert library.match(movie, first.stem) is None
    assert library.match(series, "试播剧 S02E01-CD1") is None


def test_only_named_parts_can_inherit_a_private_folder_number(roots, private):
    folder = roots["av"] / private.title
    parts = [video(folder, name) for name in ("part.mkv", "CD2.mp4", "Disc 03.mkv")]
    for name in ("sample.mkv", "电影 (2026).mkv", "ABC-999.mkv", "part-trailer.mkv"):
        video(folder, name)
    assert set(library.inventory(private)[1]) == set(parts)


def test_tagged_season_directory_still_checks_season(roots, series):
    current = video(roots["series"], "Demo Orbit Season 02 [tmdbid=81]/S02E02.mkv")
    video(roots["series"], "Demo Orbit Season 03 [tmdbid=81]/S02E01.mkv")
    assert library.inventory(series) == {2: [current]}


def test_marker_removal_blocks_even_a_cached_inventory(roots, movie):
    cache = {}
    video(roots["movie"], "灯塔 (2026).mkv")
    assert library.inventory(movie, cache)
    (roots["movie"] / library.MARKER).unlink()
    with pytest.raises(ValueError):
        library.inventory(movie, cache)


def test_verified_directory_attribute_replaces_marker(roots, monkeypatch):
    path = roots["av"]
    monkeypatch.delattr(os, "getxattr", raising=False)
    assert library.root("av") == path
    (path / library.MARKER).unlink()
    with pytest.raises(ValueError, match="挂载标记"):
        library.root("av")
    monkeypatch.setattr(os, "getxattr", lambda *a, **kw: b"1", raising=False)
    assert library.root("av") == path
    monkeypatch.setattr(os, "getxattr", lambda *a, **kw: b"0")
    with pytest.raises(ValueError):
        library.root("av")
