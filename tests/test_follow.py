import errno
import json
import os
import subprocess
import time

import httpx
import pytest

from subscriptions import anibt, app, engine, io, providers
from subscriptions.engine import Engine
from subscriptions.localization import localize
from subscriptions.model import Show, inventory, migrate, parse, select
from subscriptions.summary import progress

URL = "https://example.org/feed"
XML = b'<rss><channel><item><title>[Team] Test - 28v2 [1080P]</title><enclosure url="https://example.org/28.torrent" /></item></channel></rss>'


def show(**kw):
    return Show(
        title="Test (2026) [tmdbid=4]",
        season=2,
        feeds=[dict(url=URL, offset=-27)],
        **kw,
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in ["ROOT", "STAGE"]:
        p = tmp_path / name
        p.mkdir()
        (p / io.MARKER).touch()
        monkeypatch.setattr(io, name, p)
    monkeypatch.setenv("TOKEN", "0123456789abcdef")
    engine = Engine(tmp_path / "state.json")
    monkeypatch.setattr(app, "engine", engine)
    monkeypatch.setattr(app, "st", engine.state)
    engine.state["shows"]["x"] = show().model_dump()
    return engine


def test_migrate():
    row = dict(
        title="番剧",
        season=1,
        url=URL,
        enable=True,
        notDownload=[2.0],
        weekLabel="星期一",
        standbyRssList=[{"url": URL + "2", "offset": -27}],
    )
    s = next(iter(migrate([row]).values()))
    assert s["day"] == 1 and s["skip"] == [2] and s["feeds"][1]["offset"] == -27
    with pytest.raises(ValueError):
        migrate([row, row])


def test_filter():
    rows = list(parse(XML))
    for s, have, busy, yes in [
        (show(), {}, set(), True),
        (show(skip=[1]), {}, set(), False),
        (show(), {1: []}, set(), False),
        (show(), {}, {1}, False),
        (show(include=["{{Team}}:CHS"]), {}, set(), True),
        (show(include=["{{Team}}:CHS", "内封", "简|繁"]), {}, set(), True),
        (show(include=["{{Team}}:CHS", "2160p"]), {}, set(), False),
    ]:
        _, p = select(s, [rows], have, busy, {}, {})
        assert bool(p) == yes
    assert rows[0]["ep"] == 28
    alt = {**rows[0], "title": rows[0]["title"] + " CHT"}
    _, picks = select(
        show(include=["{{Team}}:CHT"]), [[rows[0], alt]], {}, set(), {}, {}
    )
    assert picks[1]["title"] == alt["title"]


def test_backup_wait():
    s = show(wait=1)
    s.feeds.append(s.feeds[0])
    seen = {}
    for t, yes in [(1, False), (3602, True)]:
        _, p = select(s, [[], list(parse(XML))], {}, set(), {}, seen, t)
        assert bool(p) == yes


def test_guard(env):
    (io.ROOT / io.MARKER).unlink()
    with pytest.raises(ValueError):
        io.guard()
    with pytest.raises(ValueError):
        Show(title="../escape", feeds=[dict(url=URL)])


def sample(path, color):
    path.mkdir()
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color={color}:size=320x240:duration=1",
            "-c:v",
            "mpeg4",
            str(path / "test.mkv"),
        ],
        check=True,
    )


def test_restart_upgrade_rollback(env):
    class Fake:
        def add(self, j):
            self.j = j

    qb = Fake()
    env.state["live"] = True
    env.cache[URL] = (time.time(), list(parse(XML)))
    assert env.scan("x", qb, 5) == 4
    assert env.scan("x", qb, 5) == 5
    j = qb.j
    stage = io.STAGE / j["tag"]
    sample(stage, "blue")
    (stage / "test.chs.ass").write_text("subtitle")
    restored = Engine(env.file)
    task = dict(
        tags=j["tag"],
        save_path=io.REMOTE + "/" + j["tag"],
        state="stalledUP",
        hash="hash",
        progress=1,
    )
    restored.sync(qb, [task])
    assert restored.state["jobs"][j["tag"]]["state"] == "完成"
    folder = io.directory(show())
    dest = inventory(folder, 2)[1][0]
    assert dest.name == "Test S02E01.mkv"
    assert (folder / "Subs/Test S02E01.chs.ass").read_text() == "subtitle"
    old = io.identity(dest)
    hist = restored.state["history"]["x"]
    sample(io.STAGE / "revision", "red")
    hist["1"] = io.install(
        show(upgrade=True),
        dict(tag="revision", n=1, score=j["score"] + 1, url="new"),
        hist["1"],
    )
    assert io.identity(dest) != old
    env.state.update(restored.state)
    app.command("rollback", dict(key="x", n=1))
    assert io.identity(dest) == old and env.state["shows"]["x"]["locked"] == [1]


def test_legacy_anime_recovers_first_copy_then_upgrades_and_rolls_back(
    env, monkeypatch
):
    # Old jobs have no kind. The feed offset is already applied to n.
    job = dict(key="x", tag="legacy", n=1, score=100, url=URL, state="等待下载器")
    env.state.update(live=True, jobs={"legacy": job})
    env.save()
    stage = io.STAGE / job["tag"]
    sample(stage, "blue")
    original = stage / "test.mkv"
    (stage / "test.chs.ass").write_text("original caption")
    dest = io.directory(show()) / "Test S02E01.mkv"
    caption = dest.parent / "Subs" / "Test S02E01.chs.ass"

    def unsupported(*args, **kwargs):
        raise OSError(errno.EOPNOTSUPP, "no hard links")

    with monkeypatch.context() as limited:
        limited.setattr(os, "link", unsupported)
        first = io.install(show(), job, None)
        assert not dest.samefile(original)
        assert dest.read_bytes() == original.read_bytes()
        # Simulate losing the state save and one sidecar after publication.
        caption.unlink()
        restored = Engine(env.file)
        task = dict(
            tags=job["tag"],
            save_path=io.REMOTE + "/" + job["tag"],
            state="stalledUP",
            hash="fixture",
            progress=1,
        )
        restored.sync(object(), [task])
    assert restored.state["jobs"]["legacy"]["state"] == "完成"
    history = restored.state["history"]["x"]
    assert history["1"] == first and "device" not in first
    assert caption.read_text() == "original caption"
    assert not list(dest.parent.rglob("*.part"))

    sample(io.STAGE / "revision", "red")
    history["1"] = io.install(
        show(upgrade=True),
        dict(tag="revision", n=1, score=101, url="new"),
        first,
    )
    assert io.identity(dest) != first["identity"]
    env.state.update(restored.state)
    app.command("rollback", dict(key="x", n=1))
    assert io.identity(dest) == first["identity"]
    assert dest.read_bytes() == original.read_bytes()
    assert env.state["shows"]["x"]["locked"] == [1]


@pytest.mark.parametrize("locked", [False, True])
def test_anime_first_delivery_preserves_existing_or_locked_episode(env, locked):
    s = show(locked=[1] if locked else [])
    job = dict(tag="legacy", n=1, score=100, url=URL)
    stage = io.STAGE / job["tag"]
    sample(stage, "blue")
    original = (stage / "test.mkv").read_bytes()
    dest = io.directory(s) / "Test S02E01.mkv"
    dest.parent.mkdir(parents=True)
    before = original if locked else b"x" * len(original)
    dest.write_bytes(before)
    with pytest.raises(ValueError, match="冲突"):
        io.install(s, job, None)
    assert dest.read_bytes() == before
    assert (stage / "test.mkv").read_bytes() == original


@pytest.mark.parametrize("failure", ["no-link", "backup-conflict", "interrupted"])
def test_anime_upgrade_requires_verified_backup_and_never_cleans_unowned_files(
    env, monkeypatch, failure
):
    sample(io.STAGE / "initial", "blue")
    previous = io.install(show(), dict(tag="initial", n=1, score=1, url=URL), None)
    folder = io.directory(show())
    dest = folder / "Test S02E01.mkv"
    original = dest.read_bytes()
    sample(io.STAGE / "upgrade", "red")
    job = dict(tag="upgrade", n=1, score=2, url="new")
    scratch = folder / ".upgrade.part"
    scratch.write_bytes(b"not ours")
    backup = folder / ".upgrade.bak"
    if failure == "backup-conflict":
        backup.write_bytes(b"user backup")
    if failure == "interrupted":
        os.link(dest, backup)

    def unsupported(*args, **kwargs):
        raise OSError(errno.EPERM, "no hard links")

    if failure == "interrupted":
        receipt = io.install(show(upgrade=True), job, previous)
        assert receipt["backup"] == str(backup)
        assert io.identity(backup) == previous["identity"]
        assert backup.read_bytes() == original and dest.read_bytes() != original
    else:
        if failure == "no-link":
            monkeypatch.setattr(os, "link", unsupported)
        with pytest.raises(ValueError):
            io.install(show(upgrade=True), job, previous)
        assert dest.read_bytes() == original
        assert io.identity(dest) == previous["identity"]
        if failure == "backup-conflict":
            assert backup.read_bytes() == b"user backup"
        else:
            assert not backup.exists()
    assert scratch.read_bytes() == b"not ours"
    assert not list(folder.glob(".delivery-*.part"))


@pytest.mark.anyio
async def test_api(env):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.app), base_url="http://testserver"
    ) as client:
        assert (await client.post("/api/state", json={})).status_code == 401
        client.headers["Authorization"] = "Bearer 0123456789abcdef"
        assert not (await client.post("/api/state", json={})).json()["live"]
        assert (
            await client.post("/api/save", json={"show": show().model_dump()})
        ).status_code == 400
        assert (
            await client.post("/api/toggle", json={"keys": ["x"], "enabled": False})
        ).is_success
    assert not Engine(env.file).state["shows"]["x"]["enabled"]


def test_preview_rejects_all_download_controls(env, monkeypatch):
    monkeypatch.setattr(app, "PREVIEW", True)
    for action in [
        "start",
        "cutover",
        "stop",
        "rollback",
        "startTask",
        "deleteTask",
        "retry",
    ]:
        with pytest.raises(ValueError, match="验收副本"):
            app.command(action, {})
    assert not env.state["live"]


def test_summary_keeps_library_identity(env):
    data = app.command("state", {})
    assert b'"title":"Test"' in data.body
    assert env.state["shows"]["x"]["title"] == "Test (2026) [tmdbid=4]"


def test_discovery_requires_an_explicit_supported_type(env):
    with pytest.raises(ValueError, match="请选择媒体类型"):
        app.command("discover", {"q": "作品"})
    with pytest.raises(ValueError, match="暂不支持"):
        app.command("discover", {"kind": "music", "q": "作品"})


def test_one_tap(env):
    item = {
        "kind": "anime",
        "title": "测试 第二季",
        "bgm": 123,
        "include": ["ignore"],
        "enabled": False,
    }
    app.command("save", {"show": item})
    new = next(s for s in env.state["shows"].values() if s["bgm"] == 123)
    assert new["automatic"] and new["enabled"] and not new["include"]
    assert new["season"] == 2 and new["feeds"][0]["url"].endswith("bgmId=123")
    with pytest.raises(ValueError, match="已订阅"):
        app.command("save", {"show": item})


def test_calendar_translation():
    raw = "ニンジャラ / 泡泡糖忍戰"
    row = localize([dict(title=raw, bgm=111)])[0]
    assert row["title"] == "泡泡糖忍战" and row["originalTitle"] == raw


def test_automatic_selection():
    base = next(parse(XML))
    rows = [
        {**base, "title": "Season 2 - 28 " + name}
        for name in [
            "720p CHS",
            "1080p RAW",
            "1080p 合集 CHS",
            "1080p EN",
            "1080p CHS",
            "2160p CHT",
        ]
    ]
    results, picks = select(show(automatic=True), [rows], {}, set(), {}, {})
    assert results[0]["reason"] and results[2]["reason"]
    for row in [rows[1], rows[3], {**base, "title": "1080p 生肉", "subtitle": "NONE"}]:
        assert (
            select(show(automatic=True), [[row]], {}, set(), {}, {})[1][1]["title"]
            == row["title"]
        )
    assert select(show(automatic=True), [[rows[1], rows[3]]], {}, set(), {}, {})[1][1][
        "title"
    ].endswith("EN")
    assert picks[1]["title"].endswith("1080p CHS")


def test_weekly_offsets():
    s = Show(title="测试", feeds=[dict(url=URL)], automatic=True)
    rows = [
        {
            **next(parse(XML)),
            "title": f"Season 2 - {n + d} [1080p CHS]",
            "ep": n + d,
            "group": str(d),
            "published": n * 604800 + d,
        }
        for n in range(13, 16)
        for d in (0, 27)
    ]
    assert set(select(s, [rows], {}, set(), {}, {})[1]) == {13, 14, 15}
    assert set(select(s, [rows[:4]], {}, set(), {}, {})[1]) == {13, 14, 40, 41}


def test_auto_delivery(env):
    s = show(automatic=True)
    job = dict(tag="sample", n=1, score=100, url=URL, subtitle="INTERNAL")
    stage = io.STAGE / job["tag"]
    sample(stage, "black")
    with pytest.raises(ValueError, match="分辨率"):
        io.install(s, {**job, "subtitle": "EMBEDDED"}, None)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=size=1920x1080:duration=0.2",
            "-c:v",
            "mpeg4",
            str(stage / "test.mkv"),
        ],
        check=True,
    )
    io.install(s, {**job, "subtitle": "NONE", "n": 2}, None)
    assert (io.directory(s) / (s.target(2) + ".mkv")).is_file()
    (stage / "test.chs.srt").write_text("1\n00:00:00,000 --> 00:00:00,100\n字幕\n")
    io.install(s, job, None)
    folder = io.directory(s)
    assert (folder / (s.target(1) + ".mkv")).is_file()
    assert "字幕" in (folder / "Subs" / (s.target(1) + ".chs.srt")).read_text()


def test_automatic_intake_identity_and_legacy_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(io, "ROOT", tmp_path)
    s = Show(title="作品！", automatic=True, bgm=123, feeds=[dict(url=URL)])
    assert s.target(14) == "作品！ S01E14 [bangumiid=123]"
    canonical = tmp_path / "作品!" / "Season 01"
    assert io.directory(s) == canonical
    legacy = tmp_path / s.title / "Season 1"
    legacy.mkdir(parents=True)
    assert io.directory(s) == legacy
    canonical.mkdir(parents=True)
    assert io.directory(s) == canonical


def test_all_groups_on_import_restart_and_selection(env):
    base = "https://anibt.net/rss/anime.xml?bgmId=123"
    restricted = base + "&groupSlug=Only"
    entry = Show(
        title="Test",
        bgm=123,
        groups=["Only"],
        feeds=[dict(url=restricted), dict(url=base + "4&groupSlug=Other", offset=-27)],
        include=["{{Only}}:1080[Pp]", "{{Only}}:HEVC", "{{Only}}:简"],
        exclude=["{{Team}}:Team"],
    )
    assert [f.url for f in entry.feeds] == [base, base + "4"]
    saved = entry.model_dump()
    saved["feeds"][0]["url"] = restricted
    env.state["shows"]["x"] = saved
    env.save()
    restored = Engine(env.file).state["shows"]["x"]
    assert restored == entry.model_dump()
    rows = list(parse(XML))
    _, picks = select(entry, [[], rows], {}, set(), {}, {})
    assert list(picks) == [1]
    rows[0]["title"] = "Test - 28 [480p]"
    assert not select(entry, [[], rows], {}, set(), {}, {})[1]


@pytest.mark.parametrize(
    "offset,first,declared,catalogue,expected",
    [
        (0, 1, 0, 12, 12),
        (-27, 40, 12, 0, 24),
        (-27, 1, 12, 12, 0),
        (0, 1, 0, 13, 0),
        (0, 1, 0, 0, 0),
    ],
)
def test_missing_anime_total_is_display_only(
    env, monkeypatch, offset, first, declared, catalogue, expected
):
    s = show(bgm=42)
    s.feeds[0].offset = offset
    env.state["shows"]["x"] = s.model_dump()
    subject = {"eps": declared, "total_episodes": 13}
    episodes = {"total": 12, "data": [{"sort": n} for n in range(first, first + 12)]}
    monkeypatch.setattr(
        providers,
        "fetch",
        lambda url, **kw: json.dumps(episodes if "episodes?" in url else subject),
    )
    monkeypatch.setattr(
        anibt,
        "catalogue",
        lambda **kw: [{"bgm": 99, "total": 12}, {"bgm": 42, "total": catalogue}],
    )
    env.metadata("x", s)
    info = env.state["status"]["x"]
    assert info.get("displayTotal", 0) == expected
    assert not s.total and not env.state["shows"]["x"]["total"]
    info["have"] = [1, 2]
    assert progress("anime", s.model_dump(), info) == (
        f"2 / {expected} 集" if expected else "已入库 2 集"
    )
    info["gaps"] = [25]
    assert progress("anime", s.model_dump(), info) == "已入库 2 集"


def test_incomplete_or_inconsistent_episode_list_has_no_inferred_total():
    s = show(bgm=42)
    for numbers in ([40, 42], [40, 40], [40, 41.5], [40]):
        episodes = {"total": 2, "data": [{"sort": n} for n in numbers]}
        assert engine._display_total(s, {"eps": 2}, episodes) == 0


def test_targeted_refresh_rechecks_unknown_anime_total_only(env):
    state = env.state
    state["status"]["x"] = {"metadata": 123}
    state["shows"]["other"] = show(total=12).model_dump()
    state["status"]["other"] = {"metadata": 456}
    app.command("refresh", {"key": "x"})
    assert "metadata" not in state["status"]["x"]
    app.command("refresh", {"key": "other"})
    assert state["status"]["other"]["metadata"] == 456
