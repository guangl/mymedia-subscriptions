import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import httpx
import pytest

from subscriptions import notifications


@pytest.fixture
def receiver(monkeypatch):
    records = []

    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            content = self.rfile.read(int(self.headers["Content-Length"]))
            records.append((self.headers.get("Authorization"), json.loads(content)))
            if self.path == "/redirect":
                self.send_response(307)
                self.send_header("Location", "/other")
            else:
                self.send_response(204)
            self.end_headers()

    monkeypatch.delenv("WEBHOOK_AUTHORIZATION", raising=False)
    monkeypatch.delenv("WEBHOOK_TAG", raising=False)
    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        host = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setenv("WEBHOOK", host)
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield host, records
        finally:
            server.shutdown()
            thread.join()


def test_default_payload_is_unchanged(receiver):
    _, records = receiver
    notifications.send("已入库")
    assert records == [
        (None, {"title": "订阅服务", "text": "已入库", "body": "已入库"})
    ]


def test_tagged_notification_keeps_credentials_out_of_body(receiver, monkeypatch):
    _, records = receiver
    monkeypatch.setenv("WEBHOOK_AUTHORIZATION", "Bearer integration-test")
    monkeypatch.setenv("WEBHOOK_TAG", "email")
    notifications.send("更新")
    assert records == [
        (
            "Bearer integration-test",
            {"title": "订阅服务", "body": "更新", "tag": "email", "type": "info"},
        )
    ]


def test_refuses_redirect_and_keeps_destination_explicit(receiver, monkeypatch):
    host, records = receiver
    monkeypatch.setenv("WEBHOOK", host + "/redirect")
    monkeypatch.setenv("WEBHOOK_AUTHORIZATION", "Basic integration-test")
    with pytest.raises(httpx.HTTPStatusError):
        notifications.send("更新")
    assert len(records) == 1


@pytest.mark.parametrize(
    "key,value",
    [
        ("WEBHOOK_AUTHORIZATION", "X\nB: y"),
        ("WEBHOOK_TAG", "  "),
        ("WEBHOOK_TAG", "mail\n"),
    ],
)
def test_invalid_configuration_never_broadcasts(receiver, monkeypatch, key, value):
    _, records = receiver
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        notifications.send("更新")
    assert not records
