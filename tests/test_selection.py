"""Exercise only /files and /filePrio on an isolated qB Web API transport."""

from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest

from subscriptions import io
from subscriptions.video import selection

HASH = "a" * 40
TAG = "af-" + "b" * 32
ROOT = "public-archive"
URL = f"https://archive.org/download/{ROOT}/{ROOT}_archive.torrent"
PATH = ROOT + "/作品/示例 1941.mp4"
MAIN = dict(index=26, name=PATH, size=537000000, priority=7, progress=0.0)
EXTRA = dict(
    index=31, name=ROOT + "/alternative.mp4", size=MAIN["size"], priority=1, progress=0
)
META = dict(index=0, name=ROOT + "/meta.xml", size=321, priority=6, progress=0)
SKIP = dict(index=7, name=ROOT + "/sample.mp4", size=321, priority=0, progress=0)
OK = httpx.Response(200)


@pytest.fixture
def queue(monkeypatch):
    job = dict(
        url=URL,
        tag=TAG,
        _expected=HASH,
        _file=dict(path=PATH, size=MAIN["size"], sha1="c" * 40),
    )
    task = dict(
        tags=TAG,
        hash=HASH,
        state="stoppedDL",
        progress=0,
        downloaded=0,
        completed=0,
        save_path="/stage/" + TAG,
    )
    calls, replies = [], []

    def send(request):
        assert request.url.host == "queue.invalid"
        if request.method == "GET":
            assert request.url.path == "/api/v2/torrents/files"
            assert dict(request.url.params) == {"hash": HASH}
            calls.append("files")
        else:
            assert request.method == "POST"
            assert request.url.path == "/api/v2/torrents/filePrio"
            body = parse_qs(request.content.decode())
            assert set(body) == {"hash", "id", "priority"} and body["hash"] == [HASH]
            calls.append((body["id"][0], body["priority"][0]))
        result = replies.pop(0)
        if isinstance(result, Exception):
            raise result
        return (
            result
            if isinstance(result, httpx.Response)
            else httpx.Response(200, json=result)
        )

    monkeypatch.setattr(io, "REMOTE", "/stage")
    monkeypatch.setenv("QB_URL", "https://queue.invalid")
    monkeypatch.delenv("QB_USER", raising=False)
    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        monkeypatch.setattr(httpx, "Client", lambda **kw: client)
        qb = io.QB()

        def run(*responses):
            replies.extend(responses)
            return selection.prepare(qb, job, task)

        yield SimpleNamespace(run=run, calls=calls, job=job, task=task)
    assert not replies


def test_existing_jobs_do_not_even_need_a_downloader():
    assert selection.prepare(None, {}, None)


@pytest.mark.parametrize(
    "kind,disc", [("series", True), ("series", False), ("movie", True), ("av", True)]
)
def test_only_explicit_series_disc_can_select_an_iso(queue, kind, disc):
    path = ROOT + "/示例.ISO"
    queue.job.update(kind=kind, _disc=disc)
    queue.job["_file"]["path"] = path
    if kind == "series" and disc:
        assert queue.run([dict(MAIN, name=path)])
    else:
        with pytest.raises(ValueError):
            queue.run()
        assert not queue.calls


def test_sparse_indices_exact_paths_and_existing_priorities_survive_reordering(queue):
    wanted = [SKIP, dict(EXTRA, priority=0), MAIN, dict(META, priority=0)]
    assert queue.run([MAIN, META, EXTRA, SKIP], OK, wanted)
    assert queue.calls == ["files", ("0|31", "0"), "files"]
    assert queue.run(wanted)
    assert queue.calls[-1] == "files" and len(queue.calls) == 4


def test_enable_first_and_verify_each_step_before_disabling_other_files(queue):
    queue.task["state"] = "pausedDL"
    queue.job["hash"] = queue.job.pop("_expected")
    initially = [dict(MAIN, priority=0), EXTRA]
    enabled = [dict(MAIN, priority=1), EXTRA]
    assert not queue.run(initially, OK, initially)
    assert queue.calls == ["files", ("26", "1"), "files"]
    assert queue.run(initially, OK, enabled, OK, [enabled[0], dict(EXTRA, priority=0)])
    assert queue.calls[3:] == ["files", ("26", "1"), "files", ("31", "0"), "files"]


@pytest.mark.parametrize(
    "pending", [[], httpx.Response(204), httpx.Response(404), httpx.Response(409)]
)
def test_waits_for_metadata_without_changing_priorities(queue, pending):
    assert not queue.run(pending)
    assert queue.calls == ["files"]


@pytest.mark.parametrize(
    "responses",
    [
        (httpx.ReadTimeout("private"),),
        (httpx.Response(409),),
        (OK, []),
        (OK, [MAIN, EXTRA]),
        (OK, [dict(MAIN, priority=0), dict(EXTRA, priority=0)]),
    ],
)
def test_late_or_lost_acknowledgement_requires_a_fresh_read(queue, responses):
    assert not queue.run([MAIN, EXTRA], *responses)
    assert queue.run([dict(EXTRA, priority=0), MAIN])
    assert queue.calls.count(("31", "0")) == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("hash", "d" * 40),
        ("hash", "missing"),
        ("tags", "other"),
        ("save_path", "/other/" + TAG),
        ("state", "downloading"),
        ("state", "stoppedUP"),
        ("progress", 0.01),
        ("progress", False),
        ("completed", 1),
        ("downloaded", 1),
        ("downloaded_session", 1),
        ("dlspeed", 10),
    ],
)
def test_rejects_started_or_unbound_tasks_before_any_api_call(queue, field, value):
    queue.task[field] = value
    with pytest.raises(ValueError):
        queue.run()
    assert not queue.calls


@pytest.mark.parametrize(
    "changes",
    [
        dict(url=URL.replace("https:", "http:")),
        dict(url=URL.replace("archive.org", "archive.org.invalid")),
        dict(url=URL + "?secret"),
        dict(url=URL.replace(ROOT, "other")),
        dict(_expected=""),
        dict(hash="e" * 40),
        dict(_file=None),
        dict(_file=dict(path=ROOT + "/../private.avi", size=64, sha1="1" * 40)),
        dict(_file=dict(path=ROOT + "/meta.xml", size=64, sha1="1" * 40)),
        dict(_file=dict(path=PATH, size=MAIN["size"])),
        dict(_file=dict(path=PATH, size=True, sha1="1" * 40)),
    ],
)
def test_job_requires_an_archive_binding_and_verifiable_delivery_metadata(
    queue, changes
):
    queue.job.update(changes)
    with pytest.raises(ValueError) as exc:
        queue.run()
    assert not queue.calls and "secret" not in str(exc.value)


@pytest.mark.parametrize(
    "bad",
    [
        {},
        [None],
        [EXTRA],
        [dict(MAIN, size=MAIN["size"] + 1)],
        [dict(MAIN, name=PATH.upper())],
        [dict(MAIN, progress=0.1)],
        [dict(MAIN, index=True)],
        [dict(MAIN, index=-1)],
        [dict(MAIN, priority=True)],
        [dict(MAIN, priority=2)],
        [MAIN, dict(EXTRA, index=MAIN["index"])],
        [MAIN, dict(MAIN, index=3)],
        [MAIN, dict(MAIN, index=3, name=PATH.replace("mp4", "MP4"))],
        [MAIN, dict(EXTRA, name="/private")],
        [MAIN, dict(EXTRA, name=ROOT + "/../private")],
        [MAIN, dict(EXTRA, name=ROOT + "/unsafe\\private")],
        [MAIN, dict(EXTRA, name=ROOT + "/./private")],
        [MAIN, dict(EXTRA, name=ROOT + "//private")],
        [MAIN, dict(EXTRA, name=ROOT + "/\x00")],
        httpx.Response(200, text="private"),
        httpx.Response(403, text="private"),
    ],
)
def test_malformed_or_ambiguous_files_never_trigger_a_write_or_leak_details(queue, bad):
    with pytest.raises(ValueError) as exc:
        queue.run(bad)
    assert queue.calls == ["files"]
    assert all(
        s not in str(exc.value) for s in ("private", PATH, HASH, "queue.invalid")
    )


def test_rejects_changed_file_identity_between_priority_writes(queue):
    with pytest.raises(ValueError):
        queue.run([dict(MAIN, priority=0), EXTRA], OK, [MAIN, dict(EXTRA, index=32)])
    assert queue.calls == ["files", ("26", "1"), "files"]
