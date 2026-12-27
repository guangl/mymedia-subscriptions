import pytest

from subscriptions import transfers

ARCHIVED = dict(
    category="ani-rss",
    save_path="/media/番剧/示例/Season 1",
    state="missingFiles",
    added_on=100,
    completion_on=200,
    downloaded=11000,
    size=10000,
    progress=0,
    completed=0,
    dlspeed=0,
    upspeed=0,
)


def test_historical_completion_is_not_a_concurrent_writer():
    before = ARCHIVED.copy()
    assert not transfers.blocks_anime_start(ARCHIVED, set())
    assert not transfers.blocks_anime_start(dict(ARCHIVED, progress=0.0), set())
    assert ARCHIVED == before


@pytest.mark.parametrize(
    "changed",
    [
        dict(state="downloading"),
        dict(state="stalledDL"),
        dict(state="pausedDL"),
        dict(state="stoppedDL"),
        dict(state="checkingDL"),
        dict(state="queuedDL"),
        dict(category="unrelated"),
        dict(added_on=0),
        dict(completion_on=99),
        dict(completion_on=10**15),
        dict(downloaded=9999),
        dict(size=0),
        dict(dlspeed=1),
        dict(upspeed=1),
        dict(completed=1),
        dict(progress=0.3),
        dict(progress=True),
        dict(progress=-1),
        dict(progress=float("nan")),
    ],
)
def test_unconfirmed_external_task_prevents_start(changed):
    assert transfers.blocks_anime_start({**ARCHIVED, **changed}, set())


@pytest.mark.parametrize("field", set(ARCHIVED) - {"save_path"})
def test_missing_receipt_field_cannot_unlock_migration(field):
    assert transfers.blocks_anime_start(
        {k: v for k, v in ARCHIVED.items() if k != field}, set()
    )


def test_preserves_ownership_and_directory_boundaries():
    task = dict(ARCHIVED, state="downloading", tags="other, owned")
    assert transfers.blocks_anime_start(task, {"own"})
    assert not transfers.blocks_anime_start(task, {"owned"})
    assert not transfers.blocks_anime_start(dict(task, progress=1.0), set())
    assert not transfers.blocks_anime_start(dict(task, save_path="/media/番剧2"), set())
    assert transfers.blocks_anime_start(dict(task, save_path="/media/番剧"), set())
