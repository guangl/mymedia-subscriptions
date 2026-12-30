"""Exercise the standalone query-only adapter without using external providers."""
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def verify(binary):
    with TemporaryDirectory() as tmp:
        state = Path(tmp) / "state.json"
        token = "subscription-fixture-only"
        env = dict(os.environ, MYMEDIA_BIND="127.0.0.1:0", STATE=str(state), TOKEN="short",
                   MYMEDIA_TEST_GATEWAY="1", TMDB_API_KEY="")
        assert subprocess.run([binary], env=env, capture_output=True).returncode != 0
        env["TOKEN"] = token
        proc = subprocess.Popen([binary], env=env, stderr=subprocess.PIPE, text=True)
        try:
            line = proc.stderr.readline()
            assert "127.0.0.1:" in line, line
            url = f"http://{line.split()[-1]}/mymedia.subscriptions.v1.SubscriptionsService/Execute"

            def call(action, body=None, auth=token, status=200):
                data = json.dumps(dict(action=action, parametersJson=json.dumps(body))).encode()
                headers = {"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                           "Authorization": "Bearer " + auth}
                try:
                    with urlopen(Request(url, data, headers), timeout=5) as r:
                        assert r.status == status, action
                        return json.loads(json.load(r)["resultJson"])
                except HTTPError as e:
                    assert e.code == status, (action, e.code, e.read())

            assert call("capabilities", {}) == {"stateful": False, "discovery": True}
            call("capabilities", {}, auth="wrong", status=401)
            call("query", {}, status=400)
            assert call("query", {"query": "Labels"}) == [
                "Wikidata · Torrents.csv", "TVmaze · Torrents.csv"
            ]
            call("discover", [], status=400)
            for action in ["state", "subscribe", "start", "save", "retry", "deleteTask", "quality"]:
                call(action, {}, status=400)
            call("resources", {"kind":"unknown"}, status=400)
            call("torrent", {}, status=400)
            call("discover", {}, status=400)
            call("discover", {"kind":"movie","q":"__fail_test_worker__"}, status=500)
            call("original", {}, status=400)
            call("seasons", {}, status=400)
            assert call("seasons", {"ref":"tvmaze:456"})["seasons"] == [1, 2]
            for kind in ["movie", "series"]:
                assert call("resources", {"originalTitle":"Test","kind":kind,"season":1 if kind=="series" else None,"year":2025})
            assert not state.exists() and not state.with_suffix(".lock").exists()
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
            proc.wait(timeout=10)
        assert proc.returncode == 0


if __name__ == "__main__":
    verify(sys.argv[1])
