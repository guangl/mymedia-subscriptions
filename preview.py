"""Build a local acceptance snapshot. Never contacts a download client."""

import json
import os
import sys
import time
from pathlib import Path

from subscriptions.engine import Engine
from subscriptions.model import Show, migrate

rows, files = json.load(sys.stdin)
path = Path("demo/acceptance.json")
if path.exists():
    raise SystemExit("验收副本已存在")
os.environ["PREVIEW"] = "1"
db = Engine(path)
db.state["shows"] = migrate(rows)
db.state["inventory"] = files
for key, x in db.state["shows"].items():
    s = Show(**x)
    if not s.enabled:
        continue
    results, picks, errors, have, _ = db.evaluate(key, s)
    db.state["status"][key] = dict(
        at=time.time(),
        errors=errors,
        have=sorted(have),
        gaps=sorted(picks),
        decisions=[
            dict(title=r["title"], reason=r["reason"] or "选中", n=r["n"])
            for r in results
        ],
    )
    db.log(key, f"模拟检查 · 已入库 {len(have)} 集 · 候选 {len(picks)} 集")
    print(len(have), len(picks), errors, flush=True)
db.save()
