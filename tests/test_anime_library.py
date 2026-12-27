"""Split legacy subscriptions and organized episodes, all under disposable roots."""

from contextlib import contextmanager
from pathlib import Path

import pytest
from test_recovery import FEED, Fixture, release

from subscriptions import anime_library, engine, io, recovery, torrents
from subscriptions.model import Show
from subscriptions.video import publication

TITLE = "片名 (2026) [tmdbid=12345]"


@pytest.fixture
def box(tmp_path, monkeypatch):
    case = Fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(torrents, "stats", lambda *_: None)
    monkeypatch.setattr(io, "probe", lambda *_, **kw: 1080)
    case.worker.cache[FEED] = (
        case.now,
        [dict(release("anime", i), ep=12, title="片名 - 12 [1080p]") for i in range(2)],
    )
    try:
        yield case
    finally:
        case.qb.client.close()


def show(box, title=TITLE, **fields):
    s = Show(title=title, feeds=[dict(url=FEED)], **fields)
    box.worker.state["shows"]["k"] = s.model_dump()
    return s


def video(path, data=b"existing"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def organized():
    return io.ROOT / "片名" / "Season 01" / "片名 S01E12.mp4"


def local(s):
    return anime_library.inventory(io.directory(s), s)


def test_legacy_and_organized_episodes_finish_one_subscription_without_downloading(box):
    s = show(box, total=12)
    original = io.ROOT / TITLE / "Season 1"
    for n in range(1, 12):
        video(original / f"[字幕组] Alternate.Name.S01E{n:02} [1080p].mkv")
    last = video(organized())
    rows, picks, errors, have, _ = box.worker.evaluate("k", s)
    assert not picks and not errors and all(r["reason"] == "已入库" for r in rows)
    assert sorted(have) == list(range(1, 13)) and have[12] == [last]
    assert box.worker.scan("k", box.qb, 5) == 5
    info = box.worker.state["status"]["k"]
    assert info["finished"] and info["have"] == list(range(1, 13))
    assert (
        not info["gaps"]
        and not box.adds
        and io.directory(s) == io.ROOT / "片名" / "Season 1"
    )


@pytest.mark.parametrize(
    "folder,stem",
    [
        ("片名/Season 1", "片名 S1E12"),
        ("片名/Season 01", "片名.S01E12"),
        (TITLE + "/Season 01", "片名 S01E12"),
        ("片名/Season 01", "片名 (2026) S01E12 [tmdbid=12345]"),
    ],
)
def test_either_season_format_and_matching_metadata_are_recognized(box, folder, stem):
    s = show(box)
    path = video(io.ROOT / folder / (stem + ".MKV"))
    assert local(s) == {12: [path]}


@pytest.mark.parametrize(
    "title",
    ["片名！ (2026) [tmdbid=12345]", "片名！ （２０２６） ［tmdbid＝１２３４５］"],
)
def test_width_normalization_only_changes_the_read_candidates(box, title):
    s = show(box, title=title)
    moved = video(io.ROOT / "片名!" / "Season 01" / "片名！ S01E12.mp4")
    assert local(s) == {12: [moved]}
    assert io.directory(s) == io.ROOT / "片名！" / "Season 1"


def test_automatic_and_imported_names_can_coexist_without_mixing_bangumi_ids(box):
    s = show(box, title="片名！", bgm=52, automatic=True)
    old = video(io.ROOT / s.title / "Season 1" / "[组] Other.S01E01-1080p.mkv")
    assert io.directory(s) == old.parent
    current = video(io.ROOT / "片名!" / "Season 01" / (s.target(12) + ".mp4"))
    video(current.parent / "片名! S01E13 [bangumiid=53].mkv")
    video(old.parent / "片名！ S01E14 [bangumiid=53].mkv")
    assert io.directory(s) == current.parent
    assert local(s) == {1: [old], 12: [current]}
    assert s.target(12) == "片名！ S01E12 [bangumiid=52]"


def test_legacy_fansub_filenames_keep_unicode_numbers_and_reject_explicit_wrong_year(
    box,
):
    s = show(box)
    old = video(io.directory(s) / "[字幕组] Other.Name.S０１E１１ [1080p].mkv")
    video(io.directory(s) / "片名 (2025) S01E12.mkv")
    assert local(s) == {11: [old]}


@pytest.mark.parametrize(
    "relative",
    [
        "片名 (2025)/Season 01/片名 S01E12.mp4",
        "片名 (2026) [tmdbid=9]/Season 01/片名 S01E12.mp4",
        "片名/Season 02/片名 S01E12.mp4",
        "片名/Season 01/片名 S02E12.mp4",
        "片名/Season 01/别的片名 S01E12.mp4",
        "片名/Season 01/片名2 S01E12.mp4",
        "片名/Season 01/片名 (2025) S01E12.mp4",
        "片名/Season 01/片名 S01E12 [tmdbid=7].mp4",
        "片名/Season 01/片名 S01E12 [bangumiid=9].mp4",
        "片名/Season 01/S01E12.mp4",
        "片名/Season 01/片名 S01E12-E13.mkv",
        "片名/Season 01/片名 S01E12.sample.mkv",
        "片名/Season 01/片名 S01E12v2.mp4",
        "片名/Season 01/片名 S01E12.srt",
        "片名/Season 01/Sample/片名 S01E12.mp4",
        "片名/Season 01/.片名 S01E12.mp4",
    ],
)
def test_aliases_require_one_exact_named_episode(box, relative):
    s = show(box)
    video(io.ROOT / relative)
    assert not local(s)


@pytest.mark.parametrize("link", ["title", "season", "file", "legacy"])
def test_inventory_does_not_accept_symlinks_or_empty_files(box, link):
    s = show(box)
    external = video(box.folder / "outside" / "Season 01" / organized().name)
    video(io.ROOT / TITLE / "Season 1" / "片名 S01E01.mkv", b"")
    if link == "title":
        (io.ROOT / "片名").symlink_to(external.parent.parent, target_is_directory=True)
    elif link == "season":
        (io.ROOT / "片名").mkdir()
        organized().parent.symlink_to(external.parent, target_is_directory=True)
    else:
        path = io.directory(s) / organized().name if link == "legacy" else organized()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(external)
    if link == "title":
        with pytest.raises(ValueError):
            local(s)
    else:
        assert not local(s)


@pytest.mark.parametrize("name", ["．．／outside", "．private-video", "片名＼特别篇"])
def test_compatibility_characters_cannot_form_an_extra_path(box, name):
    s = show(box, title=name + " (2026) [tmdbid=12345]")
    normalized = {
        "．．／outside": "../outside",
        "．private-video": ".private-video",
        "片名＼特别篇": "片名\\特别篇",
    }[name]
    video(io.ROOT / normalized / "Season 01" / (name + " S01E12.mp4"))
    assert not local(s)


def test_preview_reads_only_its_snapshot_even_if_the_real_library_is_present(
    box, monkeypatch
):
    s = show(box)
    video(organized())
    box.worker.state["inventory"] = {TITLE + "/1": ["[组] old.S01E11.mkv"]}
    monkeypatch.setenv("PREVIEW", "1")
    monkeypatch.setattr(engine, "directory", box.forbid)
    monkeypatch.setattr(anime_library, "inventory", box.forbid)
    _, picks, _, have, _ = box.worker.evaluate("k", s)
    assert set(have) == {11} and set(picks) == {12}


@pytest.mark.parametrize("upgrade", [False, True])
def test_arrival_after_evaluate_is_rechecked_before_queueing(box, upgrade):
    s = show(box, upgrade=upgrade)
    _, picks, _, have, _ = box.worker.evaluate("k", s)
    assert set(picks) == {12} and not have
    video(organized())
    assert box.worker.submit("k", s, box.qb, 5, picks, have) == 5
    assert not box.adds and not box.worker.state["jobs"]
    box.worker.state["history"]["k"] = {"12": dict(score=1, url="old")}
    assert not box.worker.evaluate("k", s)[1]


def test_planned_upgrade_only_applies_to_the_single_original_destination(box):
    s = show(box, upgrade=True)
    old = video(io.directory(s) / (s.target(12) + ".mkv"))
    box.worker.state["history"]["k"] = {"12": dict(score=1, url="old", path=str(old))}
    _, picks, _, have, _ = box.worker.evaluate("k", s)
    assert set(picks) == {12} and have == {12: [old]}
    new = video(organized())
    assert local(s) == {12: [old, new]}
    assert box.worker.submit("k", s, box.qb, 5, picks, have) == 5
    assert not box.worker.evaluate("k", s)[1]
    assert not box.adds and not box.worker.state["jobs"]


def test_moved_episode_blocks_a_stalled_download_from_switching_sources(box):
    s = show(box)
    _, picks, _, have, _ = box.worker.evaluate("k", s)
    assert box.worker.submit("k", s, box.qb, 5, picks, have) == 4
    box.sync()
    video(organized())
    assert not recovery.missing(s, 12, {})
    box.sync(10)
    assert len(box.adds) == 1 and not box.control


@pytest.mark.parametrize("during_copy", [False, True])
def test_delivery_never_publishes_a_second_copy_across_folders(
    box, monkeypatch, during_copy
):
    s = show(box, upgrade=True)
    job = dict(tag="one", n=12, score=99, url="new")
    src = video(io.STAGE / "one" / "source.mp4", b"new")
    if during_copy:
        staged = publication.staged

        @contextmanager
        def raced(*args):
            with staged(*args) as commits:
                video(organized())
                yield commits

        monkeypatch.setattr(publication, "staged", raced)
    else:
        video(organized())
    with pytest.raises(ValueError, match="冲突|变化"):
        io.install(s, job, None)
    assert src.read_bytes() == b"new" and organized().read_bytes() == b"existing"
    assert not (io.directory(s) / (s.target(12) + ".mp4")).exists()
    assert not list(io.ROOT.rglob("*.part"))


def test_nonautomatic_write_path_does_not_follow_organized_episodes(box):
    s = show(box)
    video(organized())
    video(io.STAGE / "one" / "source.mkv", b"new episode")
    receipt = io.install(s, dict(tag="one", n=13, score=99, url="new"), None)
    assert Path(receipt["path"]) == io.ROOT / "片名" / "Season 1" / "片名 S01E13.mkv"
    assert set(local(s)) == {12, 13}


def test_disabled_import_tracks_local_files_without_fetching_or_resuming(box):
    show(box, enabled=False, total=2)
    folder = organized().parent
    video(folder / "片名 S01E01.mp4")
    video(folder / "片名 S01E03.mp4")
    box.worker.cycle()
    st = box.worker.state
    info = st["status"]["k"]
    assert info["have"] == [1] and info["gaps"] == [2] and not info["finished"]
    video(folder / "片名 S01E02.mp4")
    box.worker.cycle()
    assert not info["finished"]
    box.now += 60 * st["interval"]
    box.worker.cycle()
    assert info["finished"] and info["have"] == [1, 2] and info["gaps"] == []
    assert not st["shows"]["k"]["enabled"] and not box.adds and not st["outbox"]


@pytest.mark.parametrize(
    "options",
    [
        dict(total=0),
        dict(total=1, renew=True),
        dict(total=1, upgrade=True),
        dict(total=2, skip=[2]),
    ],
)
def test_paused_does_not_assume_completion(box, options):
    show(box, enabled=False, **options)
    video(organized().parent / "片名 S01E01.mp4")
    box.worker.cycle()
    assert not box.worker.state["status"]["k"]["finished"]


def test_resumed_during_inventory_is_not_overwritten(box, monkeypatch):
    show(box, enabled=False, total=1)

    def resume(*args):
        box.worker.state["shows"]["k"]["enabled"] = True
        return {1: []}

    monkeypatch.setattr(anime_library, "inventory", resume)
    box.worker.check_paused("k")
    assert "k" not in box.worker.state["status"]
