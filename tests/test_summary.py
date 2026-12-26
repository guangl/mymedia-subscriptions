import pytest

from subscriptions.summary import progress


@pytest.mark.parametrize(
    "kind,label",
    [
        ("movie", "已入库"),
        ("series", "已入库 2 集"),
        ("music", "已入库 2 首"),
        ("novel", "已入库 2 章"),
        ("comic", "已入库 2 话"),
    ],
)
def test_progress_without_weekday(kind, label):
    assert progress(kind, {}, dict(have=[1, 2], available=True)) == label
