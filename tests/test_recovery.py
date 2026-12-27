"""Exercise the real queue and qB Web API client against an isolated downloader."""

import base64
import copy
import json
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest

from subscriptions import (
    app,
    engine,
    io,
    management,
    recovery,
    switching,
    torrent_identity,
    transfers,
)
from subscriptions.model import Show
from subscriptions.video import av, catalogue, delivery, library, resources
from subscriptions.video.model import Video
from subscriptions.video.state import public_state

HASHES = [letter * 40 for letter in "abcdef"]
FEED = "https://anime.invalid/demo"
NAMES = {
    "movie": "Demo.Beacon.2026",
    "series": "Demo.Orbit.S02E01",
    "av": "ZZZ-005",
    "anime": "[Fixture] Episode - 01",
}


def magnet(digest):
    return "magnet:?xt=urn:btih:" + digest


def release(kind, index, name=None):
    return dict(
        url=magnet(HASHES[index]),
        title=(name or NAMES[kind]) + " 1080p",
        seeders=20 - index,
        group="Fixture",
        ep=1,
        version="",
        size=10,
        published=0,
    )


class Fixture:
    def __init__(self, folder, patch):
        self.folder = folder.resolve()
        self.now = 1_800_000_000
        self.remote = {}
        self.adds = []
        self.control = []
        self.connection = "connected"
        self.searches = 0
        self.fail = ""
        self.during_lookup = None
        self.after_add = None
        self.after_stop = None
        patch.setenv("QB_URL", "http://queue.invalid")
        for key in ("PREVIEW", "QB_USER", "VIDEO_PUBLIC_TRACKERS", "WEBHOOK"):
            patch.delenv(key, raising=False)
        for key in ("QB_STALL_SECONDS", "QB_RETRY_SECONDS"):
            patch.setenv(key, "10")
        patch.setenv("MIN_GIB", "0")
        for name in ("LIBRARY", "STAGE", *library.ENV.values()):
            path = self.folder / (".private-video" if name == "AV_LIBRARY" else name)
            path.mkdir()
            (path / io.MARKER).touch()
            patch.setenv(name, str(path))
            if name in ("LIBRARY", "STAGE"):
                patch.setattr(io, "ROOT" if name == "LIBRARY" else name, path)
        patch.setattr(io, "REMOTE", "/qb/fixture")
        patch.setattr(engine, "REMOTE", "/qb/fixture")
        client = httpx.Client
        patch.setattr(
            httpx,
            "Client",
            lambda **kwargs: client(
                transport=httpx.MockTransport(self.request), **kwargs
            ),
        )
        patch.setattr(io, "fetch", self.forbid)
        patch.setattr(engine, "fetch", self.forbid)
        patch.setattr(resources, "releases", self.search)
        patch.setattr(catalogue, "season_info", lambda ref, season: (2, [1]))
        patch.setattr(av, "releases", self.search)
        for module in (engine, recovery, transfers, switching):
            patch.setattr(module, "time", SimpleNamespace(time=lambda: self.now))
        self.qb = io.QB()
        self.restart()
        self.worker.state["live"] = True

    @staticmethod
    def forbid(*args, **kwargs):
        pytest.fail("Only local fixtures are allowed")

    def restart(self):
        self.worker = engine.Engine(self.folder / "state.json")

    def search(self, *args):
        self.searches += 1
        if self.during_lookup:
            self.during_lookup()
        return copy.deepcopy(self.rows), []

    def request(self, request):
        assert request.url.host == "queue.invalid"
        route = request.url.path.removeprefix("/api/v2/")
        if route == "transfer/info":
            if self.connection == "offline":
                raise httpx.ReadTimeout("qB unavailable")
            return httpx.Response(200, json={"connection_status": self.connection})
        if route == "torrents/info":
            if self.fail == "info":
                raise httpx.ConnectError("qB unavailable")
            return httpx.Response(200, json=list(self.remote.values()))
        assert request.method == "POST"
        if route == "torrents/add":
            fields = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            tag = fields["tags"]
            hash_id = torrent_identity.magnet(fields["urls"])
            assert tag not in self.remote and hash_id
            assert fields["savepath"] == io.REMOTE + "/" + tag
            assert fields["paused"] == fields["stopped"]
            assert fields["autoTMM"] == "false"
            hold = fields["stopped"] == "true"
            self.adds.append((tag, hash_id, hold))
            if self.fail == "refused":
                return httpx.Response(200, text="Fails.")
            if self.fail == "unconfirmed":
                raise httpx.ReadTimeout("unknown result")
            self.remote[tag] = dict(
                state="stoppedDL" if hold else "stalledDL",
                hash=hash_id,
                save_path=fields["savepath"],
                tags="other," + tag,
                progress=0.3,
                downloaded=100,
                completed=100,
                amount_left=900,
                dlspeed=0,
            )
            if self.after_add:
                self.after_add()
            if self.fail == "lostAdd":
                raise httpx.ReadTimeout("accepted")
        else:
            assert route in ("torrents/stop", "torrents/start", "torrents/delete")
            params = parse_qs(request.content.decode())
            assert params["deleteFiles"] == ["false"]
            digest = params["hashes"][0]
            [task] = [row for row in self.remote.values() if row["hash"] == digest]
            action = route.split("/")[-1]
            self.control.append((action, digest))
            if action == "stop":
                if self.fail == "delayedStop":
                    return httpx.Response(200, text="Ok.")
                task["state"] = "stoppedDL"
                if self.after_stop:
                    self.after_stop()
                if self.fail == "lostStop":
                    raise httpx.ReadTimeout("stopped")
            if action == "start":
                if self.fail == "start" and digest == HASHES[1]:
                    return httpx.Response(503)
                task["state"] = "downloading"
                if self.fail == "lostStart":
                    raise httpx.ReadTimeout("started")
        return httpx.Response(200, text="Ok.")

    def submit(self, kind="movie", count=2, url=None):
        if kind == "anime":
            show = Show(title="Fixture", season=1, feeds=[dict(url=FEED)])
        elif kind == "series":
            show = Video(
                kind=kind,
                title="Demo Orbit",
                year=2025,
                ref="tmdb:25",
                season=2,
                total=2,
            )
        elif kind == "movie":
            show = Video(kind=kind, title="Demo Beacon", year=2026, ref="tmdb:26")
        else:
            show = Video(kind=kind, title="ZZZ-005", ref="av:ZZZ-005")
        self.rows = [release(kind, i) for i in range(count)]
        if url:
            self.rows[0]["url"] = url
        if kind == "anime":
            self.worker.cache[FEED] = (self.now, self.rows)
        self.show = show
        self.worker.state["shows"]["k"] = show.model_dump()
        assert (
            self.worker.submit(
                "k", show, self.qb, 5, {1: dict(self.rows[0], n=1, score=200)}, {}
            )
            == 4
        )
        self.old = next(iter(self.worker.state["jobs"]))
        return self.worker.state["jobs"][self.old]

    def sync(self, delta=0):
        self.now += delta
        self.worker.sync(self.qb, self.qb.tasks())

    def active(self):
        return [
            j
            for j in self.worker.state["jobs"].values()
            if j["state"] not in ("取消", "完成")
        ]


@pytest.fixture
def box(tmp_path, monkeypatch):
    fixture = Fixture(tmp_path, monkeypatch)
    try:
        yield fixture
    finally:
        fixture.qb.client.close()


@pytest.mark.parametrize("kind", ["movie", "series", "av", "anime"])
def test_no_speed_switches_same_episode_to_separate_path_and_retains_old(box, kind):
    box.submit(kind)
    box.sync()
    box.sync(9)
    assert not box.control and len(box.adds) == 1
    box.sync(1)
    assert box.control == [("stop", HASHES[0]), ("start", HASHES[1])]
    assert [hold for _, _, hold in box.adds] == [False, True]
    [new] = box.active()
    old = box.worker.state["jobs"][box.old]
    assert new["n"] == old["n"] == 1 and new["tag"] != box.old
    assert old["state"] == "取消" and box.remote[box.old]["state"] == "stoppedDL"
    assert box.remote[new["tag"]]["state"] == "downloading"
    assert box.remote[box.old]["save_path"] != box.remote[new["tag"]]["save_path"]
    assert box.worker.state["shows"]["k"]["skip"] == []
    assert box.worker.busy("k") == {1}
    box.restart()
    box.sync()
    assert len(box.adds) == 2 and len(box.control) == 2


@pytest.mark.parametrize(
    "state",
    [
        "pausedDL",
        "stoppedDL",
        "queuedDL",
        "checkingDL",
        "checkingResumeData",
        "moving",
        "unknown",
        "missingFiles",
    ],
)
def test_manual_pause_queue_verification_and_missing_files_reset_timer(box, state):
    box.submit()
    box.sync()
    task = box.remote[box.old]
    task["state"] = state
    box.sync(10)
    task["state"] = "stalledDL"
    box.sync(5)
    assert len(box.adds) == 1 and not box.control
    box.sync(10)
    assert len(box.adds) == 2


@pytest.mark.parametrize(
    "metric", ["dlspeed", "progress", "downloaded", "amount_left", "completed"]
)
def test_activity_even_one_byte_resets_the_window(box, metric):
    box.submit()
    box.sync()
    task = box.remote[box.old]
    task[metric] += 0.01 if metric == "progress" else 1
    box.sync(10)
    task["dlspeed"] = 0
    box.sync(1)
    assert len(box.adds) == 1 and not box.control


@pytest.mark.parametrize("mode", ["disconnected", "offline", "unknown"])
def test_no_fallback_on_network_failure(box, mode):
    box.submit()
    box.sync()
    box.connection = mode
    box.sync(10)
    box.connection = "firewalled"
    box.sync(5)
    assert len(box.adds) == 1 and not box.control
    box.sync(10)
    assert len(box.adds) == 2


def test_timer_survives_restart_but_not_long_or_negative_gaps(box):
    box.submit()
    box.sync()
    box.restart()
    box.sync(121)
    box.sync(-20)
    box.sync(9)
    assert len(box.adds) == 1
    box.restart()
    box.sync(1)
    assert len(box.adds) == 2


def test_rejects_wrong_show_season_episode_batch_and_zero_seeds(box):
    box.submit("series", 1)
    box.rows += [
        release("series", 1, name)
        for name in (
            "Demo.Orbit.S02E02",
            "Demo.Orbit.S01E01",
            "Another.Show.S02E01",
            "Demo.Orbit.S02E01-E02",
        )
    ]
    box.rows.append(dict(release("series", 2), seeders=0))
    box.rows.append(dict(release("series", 2), url=magnet(HASHES[0]) + "&dn=renamed"))
    box.sync()
    box.sync(10)
    assert len(box.adds) == 1 and not box.control and box.searches == 1
    box.rows.append(release("series", 3))
    box.sync(5)
    assert box.searches == 1
    box.sync(5)
    assert box.control == [("stop", HASHES[0]), ("start", HASHES[3])]


def test_chain_and_cooldown_do_not_cycle_back_or_exceed_limit(box, monkeypatch):
    box.submit(count=5)
    monkeypatch.setenv("QB_RETRY_SECONDS", "30")
    box.sync()
    box.sync(10)
    box.sync()
    box.sync(10)
    assert len(box.adds) == 2
    box.sync(20)
    box.sync()
    box.sync(100)
    assert [digest for _, digest, _ in box.adds] == HASHES[:3]
    assert len(box.active()) == 1


@pytest.mark.parametrize("fault", ["lostAdd", "lostStop", "lostStart"])
def test_restart_reconciles_lost_acknowledgements_without_replaying_posts(box, fault):
    box.submit()
    box.sync()
    box.fail = fault
    box.sync(10)
    box.restart()
    box.fail = ""
    box.sync(1)
    box.sync()
    assert len(box.adds) == 2
    assert box.control == [("stop", HASHES[0]), ("start", HASHES[1])]
    assert box.active()[0]["hash"] == HASHES[1]
    assert box.remote[box.old]["state"] == "stoppedDL"


@pytest.mark.parametrize("fault", ["refused", "unconfirmed"])
def test_candidate_not_accepted_leaves_original_running(box, fault):
    box.submit()
    box.sync()
    box.fail = fault
    box.sync(10)
    box.restart()
    box.sync(200)
    assert len(box.adds) == 2 and not box.control
    assert box.active()[0]["tag"] == box.old
    assert box.remote[box.old]["state"] == "stalledDL"


def test_start_failure_restores_original_and_leaves_candidate_paused(box):
    box.submit()
    box.sync()
    box.fail = "start"
    box.sync(10)
    box.restart()
    box.sync()
    assert len(box.adds) == 2
    assert box.control == [
        ("stop", HASHES[0]),
        ("start", HASHES[1]),
        ("start", HASHES[0]),
    ]
    assert box.active()[0]["tag"] == box.old
    assert box.remote[box.old]["state"] == "downloading"
    assert box.remote[box.adds[1][0]]["state"] == "stoppedDL"


def test_confirm_stop_before_starting_next_job(box):
    box.submit()
    box.sync()
    box.fail = "delayedStop"
    box.sync(10)
    box.sync(1)
    assert box.control == [("stop", HASHES[0])]
    box.remote[box.old]["state"] = "stoppedDL"
    box.sync(1)
    assert box.control[-1] == ("start", HASHES[1])
    assert box.active()[0]["hash"] == HASHES[1]


def test_submission_timeout_is_reconciled_after_restart_without_second_add(box):
    box.fail = "lostAdd"
    job = box.submit()
    assert job["_uncertain"]
    box.restart()
    box.sync(30)
    assert len(box.adds) == 1 and len(box.remote) == 1
    [job] = box.active()
    assert job["state"] == "stalledDL" and "_uncertain" not in job


def test_unconfirmed_initial_add_is_never_repeated_even_after_grace(box):
    box.fail = "unconfirmed"
    job = box.submit()
    assert job["_uncertain"]
    box.restart()
    box.sync(181)
    box.sync(100)
    assert not box.remote and len(box.adds) == 1 and not box.searches
    assert box.active()[0]["state"] == "异常"
    box.remote[box.old] = dict(
        tags=box.old,
        save_path=io.REMOTE + "/" + box.old,
        hash=HASHES[0],
        state="downloading",
        progress=0.43,
        dlspeed=100,
    )
    box.sync(1)
    assert box.active()[0]["state"] == "downloading" and len(box.adds) == 1


def test_explicit_initial_rejection_can_switch_without_controlling_foreign_tasks(box):
    box.fail = "refused"
    job = box.submit()
    assert job["_rejected"]
    box.fail = ""
    box.sync(1)
    [new] = box.active()
    assert new["hash"] == HASHES[1] and box.control == [("start", HASHES[1])]


def test_invalid_source_before_submit_falls_back_to_another_feed_release(
    box, monkeypatch
):
    monkeypatch.setattr(io, "fetch", lambda url: b"not-a-torrent")
    job = box.submit("anime", url="https://anime.invalid/broken.torrent")
    assert not box.adds and job["_rejected"]
    box.sync()
    assert len(box.adds) == 1 and box.active()[0]["hash"] == HASHES[1]


@pytest.mark.parametrize(
    "what",
    [
        "speed",
        "bytes",
        "pause",
        "disable",
        "history",
        "preview",
        "mount",
        "existing",
        "skip",
    ],
)
def test_recheck_after_slow_search_is_mandatory(box, what, monkeypatch):
    box.submit()
    box.sync()

    def change():
        if what == "speed":
            box.remote[box.old]["dlspeed"] = 42
        elif what == "bytes":
            box.remote[box.old]["downloaded"] += 1
        elif what == "pause":
            box.remote[box.old]["state"] = "pausedDL"
        elif what == "disable":
            box.worker.state["shows"]["k"]["enabled"] = False
        elif what == "history":
            box.worker.state["history"]["k"] = {"1": {"path": "previous"}}
        elif what == "preview":
            monkeypatch.setenv("PREVIEW", "1")
        elif what == "mount":
            (library.root("movie") / io.MARKER).unlink()
        elif what == "skip":
            box.worker.state["shows"]["k"]["skip"].append(1)
        else:
            (library.root("movie") / "Demo.Beacon.2026.mkv").write_bytes(
                b"already installed"
            )

    box.during_lookup = change
    box.sync(10)
    assert box.searches == 1 and len(box.adds) == 1 and not box.control


@pytest.mark.parametrize("fault", ["duplicate", "hash", "path", "taken"])
def test_ambiguous_or_foreign_qb_identity_is_never_controlled(box, fault):
    box.submit()
    box.sync()
    row = box.remote[box.old]
    if fault == "hash":
        row["hash"] = HASHES[4]
    elif fault == "path":
        row["save_path"] = "/other"
    elif fault == "duplicate":
        box.remote["other"] = dict(row, hash=HASHES[5])
    else:
        box.remote["other"] = dict(
            row, tags="someone", hash=HASHES[1], save_path="/elsewhere"
        )
    box.sync(10)
    assert not box.control and len(box.adds) == 1
    if fault != "taken":
        with pytest.raises(ValueError):
            management.control_task(box.worker, "stop", box.old, io.QB)
        assert not box.control


def test_download_error_bypasses_stall_timer_but_keeps_old_data(box):
    box.submit()
    box.remote[box.old]["state"] = "error"
    box.sync(1)
    assert box.control == [("stop", HASHES[0]), ("start", HASHES[1])]
    assert box.remote[box.old]["state"] == "stoppedDL"


def test_transient_delivery_failures_retry_only_local_install(box, monkeypatch):
    box.submit()
    box.remote[box.old].update(progress=1, state="stalledUP")
    calls = []

    def install(*args):
        calls.append(True)
        raise delivery.RetryableError("临时不可用")

    monkeypatch.setattr(engine, "install", install)
    for attempt in range(4):
        box.sync(30)
        assert box.active()[0]["state"] == ("等待入库" if attempt < 2 else "异常")
        box.restart()
    assert len(calls) == 3 and not box.control and len(box.adds) == 1


def test_confirmed_unplayable_release_keeps_seeding_while_switching(box, monkeypatch):
    box.submit()
    box.remote[box.old].update(progress=1, state="uploading")

    def install(*args):
        raise delivery.UnusableRelease("无音轨")

    monkeypatch.setattr(engine, "install", install)
    box.sync(1)
    assert box.remote[box.old]["state"] == "uploading"
    assert box.control == [("start", HASHES[1])]
    assert box.active()[0]["hash"] == HASHES[1]


@pytest.mark.parametrize("kind", ["movie", "series", "av"])
def test_pending_swap_does_not_expose_private_data_or_internal_urls(box, kind):
    box.submit(kind)
    box.sync()
    box.fail = "lostAdd"
    box.sync(10)
    assert "_swap" in box.active()[0]
    for compact in (True, False):
        result = public_state(box.worker.state, compact=compact)
        data = json.dumps(result["jobs"])
        for token in (
            "_swap",
            "magnet:",
            HASHES[1],
            HASHES[0],
            "ZZZ-005",
            str(box.folder),
        ):
            assert token not in data
    if kind == "av":
        for key in ("events", "notes", "outbox"):
            assert not box.worker.state[key]


def test_real_control_stop_supersedes_a_pending_handoff(box):
    box.submit()
    box.sync()
    box.fail = "lostAdd"
    box.sync(10)
    box.fail = ""
    management.control_task(box.worker, "stop", box.old, io.QB)
    box.restart()
    box.sync(60)
    assert box.control == [("stop", HASHES[0])]
    assert box.active()[0]["_manual"]
    assert all(row["state"] == "stoppedDL" for row in box.remote.values())


def test_previews_and_disabled_recovery_never_submit_or_probe_sources(box, monkeypatch):
    box.submit()
    monkeypatch.setenv("QB_STALL_SECONDS", "0")
    box.sync()
    box.sync(100)
    monkeypatch.setenv("PREVIEW", "1")
    monkeypatch.setenv("QB_STALL_SECONDS", "5")
    box.sync()
    box.sync(10)
    assert len(box.adds) == 1 and not box.control and not box.searches


def test_torrent_identity_uses_the_info_dictionary_and_canonicalizes_base32():
    first = b"d4:infod4:name1:x6:pieces20:" + b"a" * 20 + b"ee"
    other = b"d8:announce3:abc" + first[1:]
    digest = torrent_identity.torrent(first)
    assert digest == torrent_identity.torrent(other)
    assert digest != torrent_identity.torrent(first.replace(b"name1:x", b"name1:y"))
    code = base64.b32encode(bytes.fromhex(digest)).decode()
    assert digest == torrent_identity.magnet(magnet(code))
    assert not torrent_identity.magnet(magnet("0" * 40))
    for invalid in [
        b"not a file",
        b"d4:infod",
        first[:-1],
        first + b"e",
        b"d4:infode4:infodee",
        b"d4:info" + b"l" * 99 + b"e" * 100,
    ]:
        with pytest.raises(torrent_identity.Rejected):
            torrent_identity.torrent(invalid)


def test_qb_outage_breaks_window_even_for_a_short_restart(box):
    box.submit()
    box.sync()
    box.fail = "info"
    with pytest.raises(httpx.ConnectError):
        box.worker.cycle()
    box.fail = ""
    box.restart()
    box.sync(10)
    assert not box.control and not box.searches


def test_pause_and_resume_during_a_lost_add_response_never_activates_the_old_offer(
    box, monkeypatch
):
    box.submit()
    box.sync()
    box.fail = "lostAdd"
    box.sync(10)
    monkeypatch.setattr(app, "engine", box.worker)
    monkeypatch.setattr(app, "st", box.worker.state)
    monkeypatch.setattr(app, "PREVIEW", False)
    for enabled in (False, True):
        app.command("toggle", {"keys": ["k"], "enabled": enabled})
    box.fail = ""
    box.restart()
    box.sync(10)
    assert not box.control and box.active()[0]["tag"] == box.old
    assert box.remote[box.adds[-1][0]]["state"] == "stoppedDL"


def test_lost_initial_ack_after_process_crash_restores_tag_without_resubmission(box):
    def exit_before_receipt():
        raise SystemExit()

    box.after_add = exit_before_receipt
    with pytest.raises(SystemExit):
        box.submit()
    box.restart()
    assert box.active()[0]["state"] == "提交中"
    box.sync(1)
    assert box.active()[0]["hash"] == HASHES[0] and len(box.adds) == 1


def test_progress_at_the_pause_boundary_restores_original(box):
    box.submit()
    box.sync()
    box.after_stop = lambda: box.remote[box.old].update(downloaded=250)
    box.sync(10)
    assert box.control == [("stop", HASHES[0]), ("start", HASHES[0])]
    assert box.active()[0]["tag"] == box.old
    assert box.remote[box.adds[-1][0]]["state"] == "stoppedDL"


@pytest.mark.parametrize(
    "change", ["new_path", "new_hash", "ignore_hold", "newly_local", "no_mount"]
)
def test_standby_cannot_replace_without_ownership_and_a_final_library_check(
    box, change
):
    box.submit()
    box.sync()

    def alter():
        candidate = box.remote[box.adds[-1][0]]
        if change == "new_path":
            candidate["save_path"] = "/elsewhere"
        elif change == "new_hash":
            candidate["hash"] = HASHES[4]
        elif change == "ignore_hold":
            candidate["state"] = "downloading"
        elif change == "no_mount":
            (library.root("movie") / io.MARKER).unlink()
        else:
            (library.root("movie") / "Demo.Beacon.2026.mkv").write_bytes(b"local")

    box.after_add = alter
    box.sync(10)
    assert box.remote[box.old]["state"] == "stalledDL"
    assert box.control == ([("stop", HASHES[1])] if change == "ignore_hold" else [])
    assert box.active()[0]["tag"] == box.old


def test_anime_rejects_conflicting_episode_and_equivalent_torrent(box, monkeypatch):
    box.submit("anime", 1)
    box.rows.extend(
        [
            release("anime", 1),
            dict(release("anime", 1), ep=2, title="[Fixture] Episode - 02 1080p"),
            dict(release("anime", 2), url="https://anime.invalid/duplicate.torrent"),
            dict(release("anime", 3), title="[Fixture] Episode - 01 720p"),
        ]
    )
    monkeypatch.setattr(io.QB, "source", lambda url: (b"held", HASHES[0]))
    box.sync()
    box.sync(10)
    assert len(box.adds) == 1 and not box.control


def test_no_recovery_when_download_rate_budget_is_exhausted(box):
    box.submit()
    for n in range(2, 6):
        box.worker.state["jobs"][f"task-{n}"] = dict(
            tag=f"task-{n}",
            key="other",
            state="完成",
            n=n,
            at=box.now,
            url="historical",
        )
    box.sync()
    box.sync(10)
    assert not box.control and not box.searches and len(box.adds) == 1


@pytest.mark.parametrize("kind", ["movie", "series"])
def test_only_handoff_searches_all_aliases_for_a_single_episode(box, kind, monkeypatch):
    box.submit(kind)
    seen = []

    def lookup(show, cache):
        seen.append(dict(cache))
        return box.rows, []

    monkeypatch.setattr(resources, "releases", lookup)
    box.sync()
    box.sync(10)
    assert seen == [{"replacement": 1}]


def test_no_cross_mode_switch_after_pausing_during_the_lookup(box):
    box.submit()
    box.sync()

    def pause():
        with box.worker.operations, box.worker.lock:
            recovery.reset(box.worker)

    box.during_lookup = pause
    box.sync(10)
    assert len(box.adds) == 1 and not box.control


def test_replacement_will_not_overlap_with_a_different_pending_tag(box):
    box.submit()
    box.worker.state["jobs"]["external"] = dict(
        key="different",
        n=1,
        tag="external",
        state="等待下载器",
        at=box.now,
        url="https://anime.invalid/same-file.torrent",
        _expected=HASHES[1],
    )
    box.sync()
    box.sync(10)
    assert len(box.adds) == 1 and not box.control


@pytest.mark.parametrize(
    "error", ["ReadTimeout", "WriteTimeout", "RemoteProtocolError"]
)
def test_verified_late_receipt_recovers_pre_upgrade_timeout_without_resubmission(
    box, error
):
    job = box.submit()
    job.update(state="异常", error=error)
    box.worker.save()
    box.restart()
    box.sync(1)
    [job] = box.active()
    assert (
        job["state"] == "stalledDL" and job["hash"] == HASHES[0] and "error" not in job
    )
    assert len(box.adds) == 1 and not box.control


def test_offline_after_adding_a_standby_does_not_pause_original(box):
    box.submit()
    box.sync()
    box.after_add = lambda: setattr(box, "connection", "disconnected")
    box.sync(10)
    box.connection = "connected"
    box.sync()
    assert len(box.adds) == 2 and not box.control
    assert box.remote[box.old]["state"] == "stalledDL"
    assert box.remote[box.adds[-1][0]]["state"] == "stoppedDL"


def test_unchanged_top_level_movie_index_is_reused_across_handoff(box, monkeypatch):
    box.submit()
    loads = []
    original = library.LibraryIndex

    def build(*args):
        loads.append(True)
        return original(*args)

    monkeypatch.setattr(library, "LibraryIndex", build)
    box.sync()
    box.sync(10)
    assert len(box.adds) == 2 and len(loads) == 1


def test_duplicate_rejection_does_not_trigger_a_second_external_download(box):
    box.fail = "refused"
    job = box.submit()
    assert job["_rejected"]
    box.remote["foreign"] = dict(
        tags="manual",
        hash=HASHES[0],
        save_path="/other",
        state="stalledDL",
        progress=0.4,
        dlspeed=0,
    )
    box.fail = ""
    box.sync(10)
    assert not box.searches and len(box.adds) == 1 and not box.control


def test_restart_recognizes_both_tags_during_an_interrupted_handoff(box):
    job = box.submit()
    box.sync()
    box.fail = "lostAdd"
    box.sync(10)
    tags = transfers.owned_tags(box.worker.state["jobs"])
    assert tags == {box.old, job["_swap"]["next"]["tag"]}
    assert all(tags.intersection(transfers.tags(row)) for row in box.remote.values())


@pytest.mark.parametrize("manual", [False, True])
def test_backfill_rechecks_only_missing_episodes(box, monkeypatch, manual):
    worker = box.worker
    state = worker.state
    state["interval"] = 120
    state["shows"]["k"] = Show(title="Fixture", feeds=[dict(url=FEED)]).model_dump()
    state["shows"]["paused"] = dict(state["shows"]["k"], enabled=False)
    last = box.now
    state["status"] = {
        key: dict(at=last, gaps=[1], localCheck=last) for key in state["shows"]
    }
    monkeypatch.setattr(app, "engine", worker)
    monkeypatch.setattr(app, "st", state)
    monkeypatch.setattr(app, "PREVIEW", False)
    rows = []
    monkeypatch.setattr(engine, "fetch", lambda url: b"fixture")
    monkeypatch.setattr(engine, "parse", lambda raw: rows)
    with pytest.raises(ValueError):
        app.command("backfill", {"key": "paused"})
    with pytest.raises(ValueError):
        app.command("backfill", {})
    if manual:
        assert app.command("backfill", {"all": True})["count"] == 1
        assert worker.wake.is_set()
        assert worker.check_due("k", box.qb, 0, None) == 0
        assert state["status"]["k"]["backfillPending"]
        app.command("backfill", {"key": "k"})
    else:
        box.now += 899
        worker.cycle()
        assert "backfillAt" not in state["status"]["k"]
        box.now += 1
    worker.cycle()
    assert state["status"]["k"]["gaps"] == [1]
    assert state["status"]["k"]["backfillAt"] == box.now
    assert state["status"]["k"]["at"] == last
    rows.extend([release("anime", 0), dict(release("anime", 1), ep=2)])
    if manual:
        app.command("backfill", {"key": "k"})
    else:
        box.now += 900
    worker.cycle()
    assert len(box.adds) == 1
    assert box.active()[0]["n"] == 1
    with pytest.raises(ValueError):
        app.command("backfill", {"key": "k"})
    worker.cycle()
    assert len(box.adds) == 1


def test_series_backfill_only_submits_requested_aired_episode(box, monkeypatch):
    worker = box.worker
    state = worker.state
    show = Video(
        kind="series", title="Demo Orbit", year=2025, ref="tmdb:25", season=2, total=2
    )
    state["shows"]["k"] = show.model_dump()
    state["status"]["k"] = dict(at=box.now, gaps=[1])
    box.rows = [release("series", 0), release("series", 1, "Demo.Orbit.S02E02")]
    monkeypatch.setattr(catalogue, "season_info", lambda ref, season: (2, [1, 2]))
    monkeypatch.setattr(app, "engine", worker)
    monkeypatch.setattr(app, "st", state)
    monkeypatch.setattr(app, "PREVIEW", False)
    state["live"] = False
    with pytest.raises(ValueError):
        app.command("backfill", {"all": True})
    state["live"] = True
    app.command("backfill", {"key": "k"})
    box.restart()
    box.worker.cycle()
    assert [job["n"] for job in box.active()] == [1]
    assert not box.worker.state["status"]["k"].get("backfillPending")
