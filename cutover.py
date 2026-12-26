"""Run on the Docker host. No Docker socket is exposed to the web app."""

import argparse
import json
import os
import subprocess
import urllib.request
from pathlib import Path


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def request(action, body):
    url = os.environ.get("FOLLOW_URL", "http://127.0.0.1:8879") + "/api/" + action
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Authorization": "Bearer " + os.environ["TOKEN"],
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=600) as response:
        return json.load(response)


def switch(path, apply):
    def payload():
        rows = json.loads((path / "ani.v2.json").read_text())
        config = json.loads((path / "config.v2.json").read_text())
        return {
            "rows": rows,
            "exclude": config.get("exclude"),
            "interval": config.get("rssSleepMinutes", 15),
        }

    if docker("inspect", "-f", "{{.State.Running}}", "ani-rss") != "true":
        raise RuntimeError("ANI-RSS 未运行")
    data = payload()
    plan = request("preflight", data)
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    if not apply:
        return
    restart = docker("inspect", "-f", "{{.HostConfig.RestartPolicy.Name}}", "ani-rss")
    docker("update", "--restart=no", "ani-rss")
    try:
        docker("stop", "ani-rss")
        if docker("inspect", "-f", "{{.State.Running}}", "ani-rss") != "false":
            raise RuntimeError("旧服务仍在运行")
        if payload() != data:
            raise RuntimeError("配置已变更，请重新执行")
        request("cutover", {**data, "stopped": True})
    except Exception:
        # Never restart a second scheduler after an ambiguous network timeout.
        if not request("state", {})["live"]:
            docker("update", "--restart=" + restart, "ani-rss")
            docker("start", "ani-rss")
        raise
    print("已切换。请从旧 Compose 启动列表排除 ani-rss，防止手工启动。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    switch(args.path, args.apply)
