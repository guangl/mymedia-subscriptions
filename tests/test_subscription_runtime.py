"""Exercise the application boundary with disposable state and in-memory transports."""

import asyncio
import runpy
from contextlib import contextmanager
from unittest.mock import Mock

import httpx
import pytest

from subscriptions import (
    anibt,
    app,
    calendar_feed,
    engine,
    localization,
    management,
    personal,
    providers,
)
from subscriptions.engine import Engine
from subscriptions.model import Show

SHOW = dict(title="Orbit", feeds=[dict(url="https://example.org/feed")])


@pytest.fixture
def instance(monkeypatch, tmp_path):
    engine = Engine(tmp_path / "state.json")
    monkeypatch.setattr(app, "engine", engine)
    monkeypatch.setattr(app, "st", engine.state)
    monkeypatch.setattr(app, "PREVIEW", False)
    monkeypatch.delenv("QB_URL", raising=False)
    monkeypatch.setattr(app.private_sources, "_preference", "multi")
    monkeypatch.setattr(app, "guard", lambda: None)
    return engine


def test_api_lifetime_and_private_state(instance, monkeypatch):
    token = "a" * 20
    monkeypatch.setenv("TOKEN", token)
    monkeypatch.setattr(app, "Thread", Mock())
    monkeypatch.setattr(app.private_sources, "load_details", Mock())

    async def invoke():
        async with app.life(app.app):
            assert app.Thread.return_value.start.called
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app.app), base_url="http://test"
            ) as client:
                assert (await client.get("/")).status_code == 404
                assert (await client.post("/api/state", json={})).status_code == 401
                client.headers["Authorization"] = "Bearer " + token
                result = await client.post("/api/state", json={"_credits": True})
                assert (
                    result.status_code == 200
                    and result.headers["cache-control"] == "no-store"
                )
                assert token not in result.text
                assert (await client.post("/api/unknown", json={})).status_code == 400
        monkeypatch.setattr(app, "PREVIEW", True)
        async with app.life(app.app):
            assert app.Thread.call_count == 1

    asyncio.run(invoke())
    instance.state["live"] = True
    instance.save()
    monkeypatch.setenv("STATE", str(instance.file))
    monkeypatch.setenv("PREVIEW", "1")
    monkeypatch.setenv("AV_SOURCE", "multi")
    monkeypatch.setenv("AV_LIBRARY", str(instance.file.parent))
    with pytest.raises(RuntimeError, match="生产状态"):
        runpy.run_path(app.__file__, run_name="subscriptions.check_preview")


def test_commands_guard_preview_rollback_and_administration(instance, monkeypatch):
    state = instance.state
    monkeypatch.setenv("AV_SOURCE", "multi")
    monkeypatch.setenv("AV_LIBRARY", str(instance.file.parent))
    app.command("interval", {"avSource": "multi"})
    app.command("interval", {"minutes": 9999})
    assert state["interval"] == 1440
    app.command("template", dict(name="demo", show=SHOW))
    assert "prefer" in state["templates"]["demo"]
    monkeypatch.setattr(instance, "evaluate", lambda *a: ([], {}, [], {2}, {}))
    assert app.command("preview", {"show": SHOW})["have"] == [2]
    with pytest.raises(ValueError, match="不存在"):
        app.command("refresh", {"key": "x"})
    state["shows"]["x"] = {"kind": "series"}
    with pytest.raises(ValueError, match="影视订阅"):
        app.command("rollback", {"key": "x"})
    state["shows"]["x"] = Show(**SHOW).model_dump()
    dest = instance.file.parent / "demo.mkv"
    dest.write_bytes(b"new")
    backup = dest.with_suffix(".backup")
    backup.write_bytes(b"previous")
    state["history"]["x"] = {
        "1": dict(
            path=str(dest),
            backup=str(backup),
            identity=[],
            previous=dict(identity=app.identity(backup)),
        )
    }
    with pytest.raises(ValueError, match="文件已变化"):
        app.command("rollback", {"key": "x", "n": 1})
    state["history"]["x"]["1"]["identity"] = app.identity(dest)
    app.command("rollback", {"key": "x", "n": 1})
    assert dest.read_bytes() == b"previous" and state["shows"]["x"]["locked"] == [1]
    monkeypatch.setattr(instance.people, "resolve", Mock())
    app.command("credit", {"ref": "work"})
    instance.people.resolve.assert_called_once()
    monkeypatch.setattr(instance.personal, "sync", Mock())
    instance.personal.status["connected"] = True
    app.command("refresh", {"key": "x"})
    instance.personal.sync.assert_called_once()


def test_cutover_rechecks_state_and_does_not_skip_errors(instance, monkeypatch):
    qb = Mock()
    qb.tasks.return_value = []
    monkeypatch.setattr(app, "QB", lambda **kw: qb)
    request = dict(rows=[SHOW, dict(SHOW, enabled=False, title="Another")], interval=90)
    with pytest.raises(ValueError, match="空订阅"):
        app.command("preflight", {"rows": []})
    qb.tasks.return_value = [{}]
    monkeypatch.setattr(app.transfers, "blocks_anime_start", lambda *a: True)
    with pytest.raises(ValueError, match="外部"):
        app.command("preflight", request)
    qb.tasks.return_value = []
    monkeypatch.setattr(
        instance, "evaluate", lambda *a: ([], {}, ["failed"], set(), {})
    )
    with pytest.raises(ValueError, match="failed"):
        app.command("preflight", request)
    monkeypatch.setattr(instance, "evaluate", lambda *a: ([], {3: "work"}, [], {2}, {}))
    assert app.command("preflight", request) == dict(
        count=2, plan={"Orbit S1": dict(library=1, candidates=[3])}
    )
    with pytest.raises(ValueError, match="停用"):
        app.command("cutover", request)
    request["stopped"] = True
    qb.tasks.side_effect = lambda: instance.state.update(live=True) or []
    with pytest.raises(ValueError, match="空实例"):
        app.command("cutover", request)
    instance.state.update(live=False)
    qb.tasks.side_effect = None
    app.command("cutover", request)
    assert instance.state["live"] and len(instance.state["shows"]) == 2
    for action in ("preflight", "import"):
        with pytest.raises(ValueError):
            app.command(action, request)


def test_downloader_status_and_torrent_validation(instance, monkeypatch):
    monkeypatch.setenv("QB_URL", "http://test")
    monkeypatch.setattr(app, "qb_checked", None)
    monkeypatch.setattr(app, "qb_report", None)
    monkeypatch.setattr(app, "QB", Mock(side_effect=OSError))
    assert app.downloader_status() == {"connected": False}
    monkeypatch.setattr(app.torrents, "convert", lambda value: b"de")
    assert app.command("torrent", dict(source="magnet:?x"))["name"] == "magnet.torrent"
    monkeypatch.setattr(app.torrents, "convert", lambda value: b"bad")
    with pytest.raises(ValueError, match="无效"):
        app.command("torrent", dict(source="magnet:?x"))


def test_batched_localization_retains_untranslatable_titles(monkeypatch):
    monkeypatch.setenv("MYMEDIA_TRANSLATION_URL", "http://test/")
    monkeypatch.setenv("MYMEDIA_TRANSLATION_TOKEN", "key")
    monkeypatch.setattr(localization, "translations", {})
    replies = iter([["測試"] * 23 + ["English"], ["東京"], [], None])

    def post(url, headers, json, timeout):
        assert (
            url == "http://test/translate" and headers["Authorization"] == "Bearer key"
        )
        assert len(json["texts"]) <= 24
        reply = next(replies)
        if reply is None:
            raise httpx.ReadTimeout("late")
        return httpx.Response(
            200, request=httpx.Request("POST", url), json={"translations": reply}
        )

    monkeypatch.setattr(httpx, "post", post)
    rows = localization.localize([dict(title=f"Title {n}", bgm=n) for n in range(25)])
    assert (rows[0]["title"], rows[23]["title"], rows[24]["title"]) == (
        "测试",
        "Title 23",
        "东京",
    )
    localization.translate(["more"])
    localization.translate(["timeout"])
    assert len(localization.translations) == 24


def test_anibt_cache_redirects_and_recovery(monkeypatch):
    api = anibt.Public(30)
    queue = []

    @contextmanager
    def stream(method, url, **kw):
        status, data, headers = queue.pop(0)
        yield httpx.Response(
            status, request=httpx.Request(method, url), content=data, headers=headers
        )

    monkeypatch.setattr(httpx, "stream", stream)

    def reply(code=200, body=b"xml", **headers):
        queue.append((code, body, headers))

    for i in range(128):
        api.cache[str(i)] = (0, None, b"old")
    api.calls.append(anibt.monotonic() - 65)
    reply(308, location="/a?x=1")
    reply()
    assert api.get("/a") == b"xml" and "0" not in api.cache
    reply(500)
    assert api.get("/a", ttl=0) == b"xml"
    reply(308, location="https://other.test/b")
    with pytest.raises(ValueError, match="跳转"):
        api.get("/b")
    for n in range(3):
        reply(308, location=f"/b?n={n}")
    with pytest.raises(ValueError, match="重定向"):
        api.get("/b")
    reply(body=b"z" * 8388609)
    with pytest.raises(ValueError, match="过大"):
        api.get("/big")
    reply(body=b"{}")
    with pytest.raises(ValueError, match="无效"):
        api.get("/api/entry")
    reply(body=b'{"ok":true,"data":{"id":1}}', **{"cache-control": "no-store"})
    assert api.get("/api/entry") == {"id": 1} and "/api/entry" not in api.cache


def test_catalogue_skips_incomplete_entries_and_handles_airtimes(monkeypatch):
    episode = dict(
        kind="TV",
        title=dict(primary="Orbit"),
        bgmId=9,
        rssReleaseCount=1,
        scheduleStatus="scheduled",
        airingAt=1234567,
    )
    rows = [
        dict(kind="MOVIE"),
        dict(episode, title={}),
        episode,
        dict(episode, airingAt=None),
    ]
    monkeypatch.setattr(
        anibt.api, "get", lambda *a, **kw: {"byWeekday": [dict(animes=rows)]}
    )
    assert anibt.search("bgm:9")[0]["resourceStatus"] == "1 条资源"
    assert anibt.search("Orbit")[0]["airTime"]
    assert anibt.groups(9)["byWeekday"]
    with pytest.raises(ValueError):
        anibt.search("x" * 121)
    monkeypatch.setattr(calendar_feed, "fetch", lambda *a: b"")
    calendar = calendar_feed.Calendar()
    assert calendar.load(lambda: [episode], str) == [episode]
    calendar.until = 0
    assert calendar.load(lambda: [], str) == [episode]
    parser = calendar_feed.Weekly()
    parser.card = {}
    parser.last = {}
    parser.feed('<img src="bad"><span class="anibt-poster-rating" title="bad">')
    assert parser.card == {} and parser.last == {}


def test_connection_fallbacks_and_credentials(instance, monkeypatch):
    monkeypatch.delenv("MYMEDIA_TRANSLATION_URL", raising=False)
    assert localization.translate(["untranslated"]) is None
    with pytest.raises(ValueError):
        personal.credentials(None)
    with pytest.raises(ValueError, match="先连接"):
        instance.personal.sync()

    @contextmanager
    def reply(*args, **kw):
        if status == 0:
            raise OSError
        yield httpx.Response(status, content=body)

    monkeypatch.setattr(httpx, "stream", reply)
    for status, body in [
        (0, b""),
        (401, b""),
        (429, b""),
        (400, b""),
        (200, b"x" * 8388609),
        (200, b"not xml"),
    ]:
        with pytest.raises(ValueError):
            personal.read_feed({"key": "test"})
    account = instance.personal
    url = personal.ENDPOINT + "?key=demo"
    monkeypatch.setattr(personal, "read_feed", Mock(side_effect=ValueError("late")))
    with pytest.raises(ValueError):
        account.sync(link=url)
    account.path.write_text("{}")
    with pytest.raises(ValueError):
        account.sync()
    account.at = 0
    account.sync(automatic=True)
    assert account.status["error"] == "late"
    release = dict(bgm=1, animeTitle="Orbit", url="magnet:?xt=urn:btih:demo")
    monkeypatch.setattr(
        personal,
        "read_feed",
        lambda params: [
            {},
            release,
            dict(release, bgm=2),
            dict(release, bgm=3, animeTitle=" "),
        ],
    )
    account.sync(link=url)
    shows = instance.state["shows"]
    assert len(shows) == 1 and account.status["skipped"] == 1
    uid = next(iter(shows))
    shows["other"] = Show(**SHOW).model_dump()
    account.sync(disconnect=True)
    assert not shows[uid]["enabled"] and shows["other"]["enabled"]
    instance.state["anibtPaused"].append("gone")
    account.sync(link=url)
    assert shows[uid]["enabled"]
    account.at = 0
    account.sync(automatic=True)
    assert account.status["added"] == 0


def test_scheduler_rechecks_automatic_and_stale_subscriptions(instance, monkeypatch):
    state = instance.state
    show = Show(**SHOW, bgm=4, automatic=True)
    monkeypatch.setattr(anibt, "catalogue", Mock(side_effect=ValueError))
    assert engine._catalogue_row(4) is None
    assert engine._display_total(show, {}, dict(total=1, data=[dict(sort=4)])) == 0
    split = Show(
        title="Demo",
        feeds=[dict(url=providers.feed(1)), dict(url=providers.feed(2), offset=1)],
    )
    assert engine._display_total(split, {}, dict(total=1, data=[dict(sort=1)])) == 0
    row = dict(bgm=4, total=9, image="poster")
    monkeypatch.setattr(anibt, "catalogue", lambda **kw: [row])
    instance.metadata("x", show)
    assert show.total == 0
    state["shows"]["x"] = show.model_dump()
    instance.metadata("x", show)
    assert (show.total, show.image) == (9, "poster")
    instance.metadata("x", show)
    state["status"].clear()
    instance.metadata("x", show)
    show.image = ""
    state["shows"]["x"] = show.model_dump()
    instance.metadata("x", show)
    assert show.image == "poster"
    show.total = 0
    row.update(total=0)
    state["shows"]["x"] = show.model_dump()
    state["status"].clear()
    monkeypatch.setattr(
        engine,
        "bangumi_subject",
        lambda uid: dict(platform="TV" if uid != 7 else "电影", eps=1),
    )
    monkeypatch.setattr(engine, "bangumi_episodes", lambda uid: dict(data=[]))
    instance.metadata("x", show)
    assert show.total == 1
    show.renew = True
    monkeypatch.setattr(
        engine,
        "bangumi_related",
        lambda uid: [
            dict(type=2, relation=r, id=n)
            for r, n in [("前传", 3), ("续集", 7), ("续集", 9)]
        ],
    )
    state["status"].clear()
    instance.metadata("x", show)
    state["shows"]["x"] = show.model_dump()
    state["shows"]["y"] = Show(**SHOW, season=2).model_dump()
    instance.metadata("x", show)
    assert set(state["shows"]) == {"x", "y"}


def test_evaluation_caches_and_handles_mapping_failures(instance, monkeypatch):
    monkeypatch.setenv("PREVIEW", "1")
    monkeypatch.setattr(engine.torrents, "stats", Mock())
    monkeypatch.setattr(anibt.rss, "get", lambda *a, **k: b"<rss><channel/></rss>")
    monkeypatch.setattr(engine.mikan, "releases", Mock(return_value=[]))
    monkeypatch.setattr(
        anibt, "groups", Mock(side_effect=[dict(seriesNumberMap=[{}]), ValueError])
    )
    instance.cache.update(dict.fromkeys(range(501)))
    show = Show(
        title="Orbit", automatic=True, bgm=1, feeds=[dict(url=providers.feed(1))]
    )
    instance.evaluate("x", show)
    instance.evaluate("x", show)
    assert len(instance.cache) == 2
    engine.mikan.releases.assert_called_once()
    show = Show(title="Orbit", feeds=[dict(url=personal.ENDPOINT)])
    assert instance.evaluate("x", show)[2]


def test_scan_failures_do_not_submit_after_pause_or_state_change(instance, monkeypatch):
    qb = Mock()
    monkeypatch.setattr(engine, "guard", lambda *a: None)
    monkeypatch.setattr(instance, "metadata", Mock(side_effect=OSError))
    monkeypatch.setattr(
        instance, "evaluate", lambda *a, **kw: ([], {}, ["failed"], {}, {})
    )
    assert instance.scan("x", qb, 1) == 1
    show = Show(**SHOW)
    state = instance.state
    state["shows"]["x"] = show.model_dump()
    assert instance.scan("x", qb, 1) == 1
    state["live"] = True
    state["status"]["x"] = {"changed": 1}
    instance.scan("x", qb, 1)
    assert any("14 天" in e["text"] for e in state["events"])
    assert any("failed" in e["text"] for e in state["events"])
    monkeypatch.setattr(engine, "guard", Mock(side_effect=OSError))
    assert instance.scan_video("gone", show, qb, 1, None) == 1
    qb.add.assert_not_called()


def test_downloader_reservation_limits_and_tracker_verification(instance, monkeypatch):
    qb = Mock()
    qb.source.return_value = b"body", "a" * 40
    monkeypatch.setattr(engine.recovery, "preview", lambda: False)
    monkeypatch.setattr(engine, "directory", Mock())
    monkeypatch.setattr(engine.anime_library, "inventory", lambda *a: {})
    monkeypatch.setattr(engine.recovery, "disc_issue", lambda *a: False)
    monkeypatch.setattr(engine.transfers, "taken", Mock(side_effect=[True, False]))
    job = dict(key="x", tag="demo", url="https://test.invalid/item", hash="a" * 40)
    monkeypatch.setattr(engine.transfers, "reserve", lambda *a: job)
    state = instance.state
    s = Show(**SHOW)
    state["shows"]["x"] = s.model_dump()
    assert instance.submit("x", s, qb, 1, {1: {}}, {}) == 1
    state["live"] = True
    assert instance.submit("x", s, qb, 0, {1: {}}, {}) == 0
    assert instance.submit("x", s, qb, 1, {1: {}}, {}) == 0
    assert "相同种子" in job["error"]
    assert instance.submit("x", s, qb, 1, {1: {}}, {}) == 0
    qb.add.assert_called_once_with(job, payload=b"body")
    monkeypatch.setattr(engine.transfers, "advance", lambda *a: "tracker")
    qb.ensure_tracker.side_effect = ValueError
    instance.sync_task(qb, job, {})
    assert job["trackerChecked"]


def test_cycle_continues_on_individual_errors_and_preserves_webhook(
    instance, monkeypatch
):
    monkeypatch.delenv("PREVIEW", raising=False)
    monkeypatch.delenv("WEBHOOK", raising=False)
    state = instance.state
    state["live"] = True
    state["shows"]["x"] = Show(**SHOW).model_dump()
    monkeypatch.setattr(engine, "guard", Mock(side_effect=ValueError))
    with pytest.raises(ValueError):
        instance.cycle()
    qb = Mock()
    monkeypatch.setattr(engine, "guard", Mock())
    monkeypatch.setattr(engine, "QB", lambda: qb)
    monkeypatch.setattr(instance, "sync", Mock())
    monkeypatch.setattr(instance, "check_due", Mock(side_effect=ValueError("failed")))
    instance.cycle()
    assert "failed" in state["events"][0]["text"]
    monkeypatch.setenv("WEBHOOK", "http://test")
    state["outbox"] = ["one"]
    monkeypatch.setattr(
        instance, "cycle", Mock(side_effect=[ValueError, None, None, None])
    )
    monkeypatch.setattr(
        engine.notifications, "send", Mock(side_effect=[ValueError, None, None, None])
    )
    monkeypatch.setattr(
        instance.wake, "wait", Mock(side_effect=[True, True, True, KeyboardInterrupt])
    )
    with pytest.raises(KeyboardInterrupt):
        instance.run()
    assert (
        engine.notifications.send.call_args_list[0]
        == engine.notifications.send.call_args_list[1]
    )
    assert instance.file.exists()


def test_cycle_stops_when_paused_between_shows(instance, monkeypatch):
    monkeypatch.delenv("PREVIEW", raising=False)
    qb = Mock()
    monkeypatch.setattr(engine, "guard", Mock())
    monkeypatch.setattr(engine, "QB", lambda: qb)
    monkeypatch.setattr(instance, "sync", Mock())
    instance.state["live"] = True
    instance.state["shows"] = {
        key: Show(**SHOW).model_dump() for key in ("first", "second")
    }
    checked = []

    def pause(key, client, remaining, scan):
        checked.append(key)
        instance.state["live"] = False
        return remaining

    monkeypatch.setattr(instance, "check_due", pause)
    instance.cycle()
    assert checked == ["first"]
    qb.client.close.assert_called_once_with()


def test_management_rejects_stale_edits_and_busy_deletion(instance, monkeypatch):
    state = instance.state
    for func, args in [
        (management.save, (instance, "x", SHOW)),
        (management.delete, (instance, "x")),
        (management.restore, (None, {}, False)),
        (management.restore, ([{"kind": "av"}], {}, False)),
        (management.build, ({"kind": "movie"}, {}, "x")),
    ]:
        with pytest.raises(ValueError):
            func(*args)
    state["shows"]["x"] = Show(**SHOW).model_dump()
    management.save(instance, "x", dict(SHOW, prefer=["720p"]))
    assert not state["status"]["x"]["finished"]
    monkeypatch.setattr(instance, "busy", lambda key: {1})
    with pytest.raises(ValueError):
        management.delete(instance, "x")
    with pytest.raises(ValueError):
        management.save(instance, "x", dict(SHOW, title="Other"))
    state["shows"]["x"] = {"kind": "series"}
    with pytest.raises(ValueError):
        management.build(SHOW, state["shows"], "x")


def test_management_rechecks_identity_before_controls(instance, monkeypatch):
    qb = Mock()
    qb.tasks.return_value = []
    task = {}
    monkeypatch.setattr(management.transfers.Tasks, "get", lambda *a: task)

    def control(action):
        return management.control_task(instance, action, "t", lambda: qb)

    with pytest.raises(ValueError, match="结束"):
        control("retry")
    job = dict(state="等待", key="x", n=2, _selectionFailed=True)
    instance.state["jobs"]["t"] = job
    task = None
    with pytest.raises(ValueError, match="未找到"):
        control("retry")
    task = {"hash": "bad"}
    with pytest.raises(ValueError, match="核实"):
        control("startTask")
    task["hash"] = "a" * 40
    with pytest.raises(ValueError, match="重新核对"):
        control("startTask")
    assert control("retry")["ok"] and job["_selecting"]
    monkeypatch.setattr(
        management.selection, "prepare", Mock(side_effect=[False, True])
    )
    with pytest.raises(ValueError, match="正在核对"):
        control("startTask")
    assert control("startTask")["ok"] and "_selecting" not in job
    qb.action.assert_called_once_with("start", "a" * 40)


def test_preview_metadata_compares_snapshot_before_writing(instance, monkeypatch):
    state = instance.state
    show = Show(**SHOW, automatic=True, bgm=3)
    state["shows"]["x"] = show.model_dump()
    monkeypatch.setattr(anibt, "catalogue", lambda **kw: [])
    monkeypatch.setattr(engine, "bangumi_subject", lambda uid: dict(eps=4))
    monkeypatch.setattr(engine, "bangumi_episodes", lambda uid: dict(data=[]))
    instance.metadata("x", show)
    assert show.total == 4

    def evaluate(*args):
        return [dict(n=2, title="Orbit", reason="")], {2: {}}, [], {1}, {}

    monkeypatch.setattr(instance, "evaluate", evaluate)
    management.refresh_preview(instance, "x")
    assert state["status"]["x"]["gaps"] == [2]
    state["anibtIgnored"] = [3]
    instance.personal.status["connected"] = True
    monkeypatch.setattr(
        instance, "evaluate", lambda *a: management.delete(instance, "x") or evaluate()
    )
    management.refresh_preview(instance, "x")
    assert "x" not in state["status"]
    assert state["anibtIgnored"] == [3]
