"""Compare the public Rust API with an isolated snapshot written by the reference service."""

import difflib
import json
import os
import secrets
import sys
import tempfile
from pathlib import Path

from runtime import running


def main(binary):
    with tempfile.TemporaryDirectory() as tmp:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        path = Path(tmp) / "state.json"
        env = dict(
            PATH=os.environ["PATH"],
            STATE=str(path),
            TOKEN=secrets.token_hex(24),
            PREVIEW="1",
            AV_PREVIEW="1",
            MYMEDIA_BIND="127.0.0.1:0",
        )
        os.environ.clear()
        os.environ.update(env)
        from subscriptions import app

        shows = [
            dict(kind="movie", ref="wikidata:Q123", title="灯塔：远航", year=2026),
            dict(kind="series", ref="tvmaze:207", title="试播剧", season=2),
            dict(kind="anime", bgm=123, title="夏天 第二季", total=12),
            dict(kind="av", ref="av:ZZZ-005", title="ZZZ-005"),
        ]
        for show in shows:
            app.command("save", dict(show=show))
        original = path.read_bytes()
        path = Path(tmp) / "rust.json"
        env["STATE"] = str(path)
        path.write_bytes(original)
        with running(binary, env) as post:
            for params in [{}, dict(compact=True), dict(_readiness=True)]:
                expected = json.loads(app.command("state", params).body)
                actual = post("state", params)
                if expected != actual:

                    def render(v):
                        return json.dumps(
                            v, sort_keys=True, indent=2, ensure_ascii=False
                        ).splitlines()

                    raise AssertionError(
                        "\n".join(
                            difflib.unified_diff(render(expected), render(actual))
                        )
                    )
            assert path.read_bytes() == original
            keys = list(actual["shows"])
            assert post("toggle", dict(keys=keys, enabled=False)) == app.command(
                "toggle", dict(keys=keys, enabled=False)
            )
            assert post("interval", dict(minutes=6000)) == app.command(
                "interval", dict(minutes=6000)
            )
            for key in keys:
                assert post("delete", dict(key=key)) == app.command(
                    "delete", dict(key=key)
                )
            for show in shows:
                post("save", dict(show=show))
                app.command("save", dict(show=show))

            def normalized(view):
                return {
                    v["kind"]: {k: x for k, x in v.items() if k != "updated"}
                    for v in view["shows"].values()
                }

            assert normalized(post("state")) == normalized(
                json.loads(app.command("state", {}).body)
            )
            assert post("state")["interval"] == 1440


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
