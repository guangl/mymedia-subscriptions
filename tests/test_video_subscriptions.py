"""Exercise the shared client contract without an external indexer or downloader."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from subscriptions import app, personal
from subscriptions.engine import Engine
from subscriptions.video import av, catalogue, library, resources, service
from subscriptions.video.model import Video

MOVIE = {"kind": "movie", "title": "海上城", "year": 2023, "ref": "tmdb:33"}
SERIES = {**MOVIE, "kind": "series", "season": 2}
PRIVATE = {"kind": "av", "title": "TST-301", "ref": "av:TST-301"}
ANIME = {"kind": "anime", "title": "海上城", "bgm": 33}


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    for name in (
        "QB_URL",
        "AV_SOURCE",
        "PROWLARR_URL",
        "PROWLARR_API_KEY",
        "TMDB_API_KEY",
        *library.ENV.values(),
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOKEN", "isolated-subscriptions")
    monkeypatch.setenv("PREVIEW", "1")
    monkeypatch.setenv("AV_PREVIEW", "1")
    monkeypatch.setattr(app, "PREVIEW", True)
    engine = Engine(tmp_path / "control.json")
    monkeypatch.setattr(app, "engine", engine)
    monkeypatch.setattr(app, "st", engine.state)

    def forbid(*args, **kwargs):
        pytest.fail("no network or downloader in subscription management")

    for module, method in [
        (av, "releases"),
        (catalogue, "search"),
        (resources, "releases"),
        (catalogue, "season_info"),
        (app, "QB"),
    ]:
        monkeypatch.setattr(module, method, forbid)
    return engine


def save(row):
    app.command("save", {"show": row})
    return next(reversed(app.st["shows"]))


def snapshot():
    return json.loads(app.command("state", {}).body)


def test_video_management_has_independent_keys_and_preserves_legacy_show(isolated):
    ids = [
        save(row) for row in [ANIME, MOVIE, SERIES, {**SERIES, "season": 3}, PRIVATE]
    ]
    state = snapshot()
    assert state["kinds"] == ["anime", "movie", "series", "av"]
    assert state["sources"]["movie"] == "Wikidata · Torrents.csv"
    assert state["sources"]["series"] == "TVmaze · Torrents.csv"
    assert state["sources"]["av"] == "JavDB / JavBus"
    assert {row["title"] for row in state["items"]} == {
        "海上城",
        "海上城 (2023)",
        "海上城 · 第 2 季",
        "海上城 · 第 3 季",
        "TST-301",
    }
    legacy = state["shows"][ids[0]]
    assert legacy["feeds"] and legacy["bgm"] == 33 and "ref" not in legacy
    assert not personal.managed(state["shows"][ids[2]])
    for repeat in [
        ANIME,
        {**MOVIE, "title": "更改译名"},
        {**MOVIE, "ref": "wikidata:Q210"},
        SERIES,
        PRIVATE,
    ]:
        with pytest.raises(ValueError, match="订阅"):
            save(repeat)
    app.command("toggle", {"keys": ids[1::2], "enabled": False})
    assert {k for k, row in snapshot()["shows"].items() if not row["enabled"]} == set(
        ids[1::2]
    )
    with pytest.raises(ValueError):
        app.command("toggle", {"keys": [ids[2], "stale"], "enabled": False})
    assert snapshot()["shows"][ids[2]]["enabled"]
    with pytest.raises(ValueError):
        app.command("save", {"key": ids[1], "show": legacy})
    assert Engine(isolated.file).state["shows"] == snapshot()["shows"]


def test_mixed_backups_are_atomic_and_legacy_ani_rss_still_imports(isolated):
    for row in (ANIME, MOVIE, SERIES, PRIVATE):
        save(row)
    state = snapshot()
    backup = list(state["shows"].values())
    for key in state["shows"]:
        app.command("delete", {"key": key})
    with pytest.raises(ValueError, match="重复"):
        app.command("import", {"rows": backup + [SERIES]})
    assert not snapshot()["items"]
    with pytest.raises(ValueError):
        app.command("import", {"rows": backup + [{**SERIES, "kind": "unknown"}]})
    assert not snapshot()["items"]
    app.command("import", {"rows": backup})
    assert list(snapshot()["shows"].values()) == backup
    row = dict(title="动画旧版", season=3, url="https://example.org/ani", enable=True)
    app.command("import", {"rows": [row]})
    with pytest.raises(ValueError, match="重复"):
        app.command("import", {"rows": [row]})
    assert len(snapshot()["items"]) == 5


@pytest.mark.anyio
async def test_private_discovery_is_local_normalized_and_opt_in(isolated, monkeypatch):
    async def discover(payload):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app.app),
            base_url="http://testserver",
            headers={"Authorization": "Bearer isolated-subscriptions"},
        ) as client:
            return await client.post("/api/discover", json=payload)

    payload = {"kind": "av", "q": " ＴＳＴ－３０１ "}
    reply = await discover(payload)
    assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
    [show] = reply.json()
    assert show["ref"] == PRIVATE["ref"] and not show["image"]
    key = save(
        {
            **show,
            "notify": True,
            "image": "https://example.org/image",
            "originalTitle": "not-used",
            "feeds": [{"url": "https://example.com/secret"}],
        }
    )
    row = app.st["shows"][key]
    assert (
        not row["notify"]
        and not row["image"]
        and not row["originalTitle"]
        and "feeds" not in row
    )
    assert "TST-301" not in json.dumps(app.st["events"])
    monkeypatch.delenv("AV_PREVIEW")
    assert (await discover(payload)).status_code == 400
    with pytest.raises(ValueError):
        save(show)
    state = snapshot()
    assert "av" not in state["kinds"] and not state["shows"] and not state["items"]
    assert "TST-301" not in json.dumps(state)
    assert key in isolated.state["shows"]
    monkeypatch.setenv("AV_PREVIEW", "1")
    assert snapshot()["shows"][key] == row
    app.command("delete", {"key": key})
    assert "TST-301" not in isolated.file.read_text()


@pytest.mark.parametrize(
    "row",
    [
        {**MOVIE, "ref": "tvmaze:10"},
        {**SERIES, "ref": "wikidata:Q10"},
        {**MOVIE, "title": "../../.."},
        {**MOVIE, "ref": "tmdb:0"},
        {**SERIES, "season": 1000},
        {**PRIVATE, "title": "TST-302"},
        {**PRIVATE, "ref": "av:301"},
        {**PRIVATE, "title": "301"},
    ],
)
def test_invalid_subscriptions_never_create_a_job_or_expose_inputs(isolated, row):
    with pytest.raises(ValueError, match="无效的影视订阅") as exc:
        save(row)
    assert row["title"] not in str(exc.value)
    assert not isolated.state["shows"] and not isolated.state["jobs"]


def test_preview_refresh_filters_type_season_and_aired_episodes(isolated, monkeypatch):
    queried = []

    def releases(show, cache):
        queried.append(show.ref)
        return [
            dict(title=f"海上城 S02E{n:02} 1080p", url="unused") for n in (1, 2, 3)
        ], []

    monkeypatch.setattr(resources, "releases", releases)
    monkeypatch.setattr(catalogue, "season_info", lambda ref, season: (3, [1, 2]))
    save(PRIVATE)
    key = save(SERIES)
    app.command("refresh", {"key": key})
    info = snapshot()["status"][key]
    assert info["matches"] == [1, 2] and info["gaps"] == [1, 2] and info["have"] == []
    assert snapshot()["shows"][key]["total"] == 3
    assert info["decisions"][-1]["reason"] == "未确认播出"
    assert not isolated.state["live"] and not isolated.state["jobs"]
    assert queried == [SERIES["ref"]]
    app.command("toggle", {"keys": [key], "enabled": False})
    app.command("refresh", {"key": key})
    assert len(queried) == 1


def test_review_shares_season_data_until_manual_refresh(isolated, monkeypatch):
    show = Video(**SERIES)
    called = []

    def episodes(ref, season):
        called.append((ref, season))
        return 0, []

    monkeypatch.setattr(catalogue, "season_info", episodes)
    scan = service.Scan()
    result = service.review(show, {}, {}, set(), scan, preview=True)
    info = result.status(show, set())
    service.review(show, info, {}, set(), scan, preview=True)
    assert called == [(show.ref, 2)]
    service.review(show, info, {}, set(), scan, preview=True, refresh=True)
    assert len(called) == 2


def test_private_jobs_and_errors_redact_sensitive_fields(isolated):
    key = save(PRIVATE)
    secret = "https://invalid.example/secret"
    app.st["jobs"]["done"] = dict(
        kind="av",
        key=key,
        state="完成",
        title=secret,
        error=secret,
        url=secret,
        path=secret,
    )
    app.st["status"][key] = dict(errors=[secret], decisions=[{"title": secret}])
    app.st["history"][key] = {"1": {"path": secret}}
    assert secret not in json.dumps(snapshot())
    app.command("delete", {"key": key})
    assert not isolated.state["jobs"] and not isolated.state["history"]


def test_unconfigured_production_destinations_never_query_resources(
    isolated, monkeypatch
):
    monkeypatch.delenv("PREVIEW")
    monkeypatch.setattr(app, "PREVIEW", False)
    key = save(MOVIE)
    assert "未配置" in snapshot()["sources"]["movie"]
    isolated.state["live"] = True
    assert isolated.scan(key, object(), 5) == 5
    assert not isolated.state["jobs"]
    assert snapshot()["status"][key]["errors"]


def test_status_explains_gaps_without_repeating_private_release_details(
    isolated, monkeypatch
):
    anime, movie, series, private = [
        save(row) for row in (ANIME, MOVIE, SERIES, PRIVATE)
    ]

    def item(key):
        return next(row for row in snapshot()["items"] if row["id"] == key)

    assert "hint" not in item(anime)
    assert item(series)["progress"] == "等待检查"
    assert "模拟检查" in item(series)["hint"]
    isolated.state["status"][series] = dict(
        at=5, aired=[1, 2, 3, 4], gaps=[2, 4], have=[1, 3]
    )
    assert item(series)["hint"] == "已播 4 集，待补第 2、4 集"
    isolated.state["status"][series].update(matches=[2])
    assert item(series)["hint"] == "模拟匹配到 1 集，未提交下载。"
    isolated.state["status"][private] = dict(
        at=5, errors=["secret-name", "JavBus 暂不可用或需验证"]
    )
    assert item(private)["hint"] == "JavBus 暂不可用或需验证"
    assert "secret-name" not in json.dumps(snapshot())
    isolated.state["status"][movie] = dict(at=5, errors=["Prowlarr HTTP 500"])
    assert "资源索引" in item(movie)["hint"]
    for error in (
        "Torrents.csv 索引请求失败（HTTP 500）",
        "Torrents.csv 索引请求超时",
        "Prowlarr 无法连接索引服务",
        "请在 Prowlarr 启用公开 BT 索引站",
    ):
        isolated.state["status"][movie]["errors"] = [error]
        assert (
            item(movie)["hint"]
            == error.replace(" 索引请求失败", " 资源索引请求失败") + "。"
        )
        isolated.state["status"][movie]["errors"] = [error + " secret"]
        assert "secret" not in item(movie)["hint"]
    monkeypatch.setattr(app, "PREVIEW", False)
    isolated.state["status"][movie] = dict(at=5, selected=True)
    assert "等待提交下载" in item(movie)["hint"]
    app.command("toggle", {"keys": [movie], "enabled": False})
    assert "恢复订阅" in item(movie)["hint"]
    isolated.state["status"][movie].update(finished=True)
    assert "已确认入库" in item(movie)["hint"]


def test_compact_state_preserves_management_and_backup_but_drops_release_history(
    isolated,
):
    anime, private = [save(row) for row in (ANIME, PRIVATE)]
    st = isolated.state
    st["status"][anime] = dict(
        have=[1], decisions=[dict(title="unneeded", reason="已入库")] * 500
    )
    st["history"][anime] = {"1": {"url": "old-feed", "path": "internal-receipt"}}
    for tag, key in (("public", anime), ("hidden", private)):
        st["jobs"][tag] = dict(
            kind=st["shows"][key]["kind"],
            key=key,
            tag=tag,
            at=1,
            progress=0.4,
            state="下载中",
            title="private-title" if key == private else "第一集",
            path=tag + "-path",
            url="secret-url",
            hash="internal-hash",
            speed=99,
        )
    full = app.command("state", {}).body
    compact = app.command("state", {"compact": True}).body
    assert len(compact) < len(full) // 4
    expected, actual = json.loads(full), json.loads(compact)
    assert "status" in expected and "history" in expected
    assert (
        not {"status", "history", "seen", "inventory", "outbox", "notes", "templates"}
        & actual.keys()
    )
    assert all(
        actual[k] == expected[k]
        for k in (
            "shows",
            "items",
            "sources",
            "anibt",
            "downloader",
            "events",
            "live",
            "interval",
            "kinds",
            "preview",
        )
    )
    assert actual["jobs"]["public"]["path"] == "public-path"
    assert actual["jobs"]["hidden"]["title"] == "私密视频"
    for key in (
        "internal-hash",
        "secret-url",
        "private-title",
        "internal-receipt",
        "hidden-path",
        "unneeded",
    ):
        assert key.encode() not in compact
    assert app.command("state", {"compact": 1}).body == full
    assert app.command("state", {}).body == full


def test_future_work_survives_restart_without_index_requests(isolated, monkeypatch):
    today = datetime.now(timezone(timedelta(hours=9))).date().isoformat()
    key = save(dict(PRIVATE, releaseDate="2099-01-26"))
    assert Engine(isolated.file).state["shows"][key]["releaseDate"] == "2099-01-26"
    assert isolated.check_due(key, None, 5, service.Scan()) == 5
    app.command("refresh", {"key": key})
    (item,) = snapshot()["items"]
    assert item["status"] == "待发行" and "2099-01-26" in item["progress"]
    calls = []
    monkeypatch.setattr(av, "releases", lambda code: (calls.append(code) or [], []))
    app.st["shows"][key]["releaseDate"] = today
    app.command("refresh", {"key": key})
    assert calls == [PRIVATE["title"]]
    assert snapshot()["items"][0]["status"] == "订阅中"
    assert not Video(**PRIVATE, releaseDate="2027-02-30").releaseDate


def test_save_seasons_preserves_paused_and_rejects_stale_or_conflicting_sets(
    isolated, monkeypatch
):
    monkeypatch.setattr(app, "season_numbers", lambda ref: [1, 2, 4])
    paused = save(SERIES)
    app.st["shows"][paused]["enabled"] = False
    payload = dict(show=SERIES, seasons=[1, 2, 4])
    with pytest.raises(ValueError, match="季数"):
        app.command("saveSeasons", dict(payload, seasons=[1, 2]))
    conflict = save(dict(SERIES, season=4, ref="tmdb:44"))
    with pytest.raises(ValueError, match="冲突"):
        app.command("saveSeasons", payload)
    assert len(app.st["shows"]) == 2
    app.command("delete", {"key": conflict})
    assert app.command("saveSeasons", payload)["added"] == 2
    assert app.command("saveSeasons", payload)["added"] == 0
    assert sorted(s["season"] for s in app.st["shows"].values()) == [1, 2, 4]
    assert app.st["shows"][paused]["enabled"] is False
