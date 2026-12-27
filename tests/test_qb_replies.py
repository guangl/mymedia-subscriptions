"""Exercise qB add receipts through the queue without contacting a downloader."""

from urllib.parse import parse_qs

import httpx
import pytest
from test_recovery import HASHES, Fixture

from subscriptions import io, torrent_identity


class ReplyFixture(Fixture):
    reply = None

    def request(self, request):
        result = super().request(request)
        if request.url.path != "/api/v2/torrents/add" or self.reply is None:
            return result
        reply, self.reply = self.reply, None
        self.fail = ""
        if isinstance(reply, Exception):
            raise reply
        return reply

    def reject_once(self, reply):
        # The fixture records the POST but does not create a downloader task.
        self.fail = "refused"
        self.reply = reply


@pytest.fixture
def box(tmp_path, monkeypatch):
    fixture = ReplyFixture(tmp_path, monkeypatch)
    try:
        yield fixture
    finally:
        fixture.qb.client.close()


@pytest.mark.parametrize("status,body", [(200, "Fails."), (409, "Conflict")])
def test_refusal_recovers_with_a_different_hash_after_restart(box, status, body):
    box.reject_once(httpx.Response(status, text=body))
    job = box.submit()
    assert job["_rejected"] and not job["_uncertain"]
    box.restart()
    box.sync(1)
    box.restart()
    box.sync(1)
    assert [(h, stop) for _, h, stop in box.adds] == [
        (HASHES[0], False),
        (HASHES[1], True),
    ]
    assert box.control == [("start", HASHES[1])]
    assert box.active()[0]["hash"] == HASHES[1]


def test_conflict_with_an_existing_foreign_hash_never_adds_or_controls(box):
    box.reject_once(httpx.Response(409, text="Conflict"))
    assert box.submit()["_rejected"]
    foreign = dict(
        tags="manual",
        save_path="/other",
        state="stalledDL",
        hash=HASHES[0],
        progress=0.5,
        dlspeed=0,
    )
    box.remote["manual"] = foreign.copy()
    for _ in range(3):
        box.restart()
        box.sync(200)
    assert box.remote == {"manual": foreign}
    assert len(box.adds) == 1 and not box.control and not box.searches


def test_exact_task_receipt_takes_precedence_over_an_apparent_conflict(box):
    # The next snapshot already includes the exact tag, save path and hash.
    box.reply = httpx.Response(409, text="Conflict")
    assert box.submit()["_rejected"]
    box.restart()
    box.sync(1)
    [job] = box.active()
    assert job["hash"] == HASHES[0] and "_rejected" not in job
    assert len(box.adds) == 1 and not box.control and not box.searches


def test_standby_conflict_finishes_offer_immediately_and_leaves_original_running(box):
    job = box.submit()
    box.sync()
    box.reject_once(httpx.Response(409, text="Conflict"))
    box.sync(10)
    assert "_swap" not in job
    assert job["_tried"] == [HASHES[1]]
    box.restart()
    box.sync(30)
    box.sync(30)
    assert box.active()[0]["tag"] == box.old
    assert box.remote[box.old]["state"] == "stalledDL"
    assert len(box.adds) == 2 and not box.control


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(409),
        httpx.Response(409, html="<p>Conflict</p>"),
        httpx.Response(409, json={"error": "Conflict"}),
        httpx.Response(409, text="Proxy conflict"),
        httpx.Response(409, text="Conflict", headers={"Content-Type": "text/html"}),
        httpx.Response(403, text="Conflict"),
        httpx.Response(429, text="Conflict"),
        httpx.Response(503, text="Fails."),
        httpx.ReadTimeout("reply lost"),
        httpx.WriteTimeout("request interrupted"),
    ],
)
def test_ambiguous_responses_never_trigger_another_post(box, reply):
    box.reject_once(reply)
    job = box.submit()
    assert job["_uncertain"] and not job["_rejected"]
    box.restart()
    box.sync(181)
    box.sync(200)
    assert len(box.adds) == 1 and not box.control and not box.searches


@pytest.mark.parametrize("status", [200, 202])
def test_json_confirmation_still_reconciles_by_task_receipt(box, status):
    pending = int(status == 202)
    box.reply = httpx.Response(
        status,
        json=dict(
            success_count=1 - pending,
            failure_count=0,
            pending_count=pending,
            added_torrent_ids=[] if pending else [HASHES[0]],
        ),
    )
    box.submit()
    box.restart()
    box.sync(30)
    assert box.active()[0]["hash"] == HASHES[0]
    assert len(box.adds) == 1 and not box.control


def test_original_and_standby_use_separate_incomplete_directories(box):
    posts = []

    def record(request):
        if request.url.path == "/api/v2/torrents/add":
            posts.append(parse_qs(request.content.decode()))

    box.qb.client.event_hooks["request"].append(record)
    box.submit()
    box.sync()
    box.sync(10)
    assert [post["stopped"] for post in posts] == [["false"], ["true"]]
    assert all(post["useDownloadPath"] == ["false"] for post in posts)
    assert [post["savepath"] for post in posts] == [
        [io.REMOTE + "/" + tag] for tag, _, _ in box.adds
    ]
    assert posts[0]["savepath"] != posts[1]["savepath"]


def test_qb_conflict_also_applies_to_torrent_uploads(monkeypatch):
    def send(request):
        assert request.method == "POST" and request.url.path == "/api/v2/torrents/add"
        assert request.headers["Content-Type"].startswith("multipart/form-data")
        assert b'name="useDownloadPath"\r\n\r\nfalse' in request.content
        return httpx.Response(409, text="Conflict")

    client = httpx.Client(transport=httpx.MockTransport(send))
    monkeypatch.setenv("QB_URL", "http://queue.invalid")
    monkeypatch.delenv("QB_USER", raising=False)
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    with client, pytest.raises(torrent_identity.Rejected):
        io.QB().add(
            dict(tag="af-test", url="https://feed.invalid/file.torrent"),
            payload=b"d4:infod4:name4:testee",
        )
