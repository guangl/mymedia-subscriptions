"""Print uncovered LLVM lines, decision spans and function counts for a local run."""

import json
import sys
from pathlib import Path

name = sys.argv[1]
files = json.loads(Path(f"coverage/{name}.json").read_text())["data"][0]["files"]
groups = {
    "providers": ("anime.", "feeds.", "catalog."),
    "xunlei": ("xunlei/",),
    "media": ("delivery.", "playback/"),
    "sources": ("archive.", "season_packs/", "releases."),
    "people_quality": ("people.", "quality."),
    "scheduler": ("scheduler.", "recovery.", "downloads."),
    "root": ("network.", "main.", "commands.", "model.", "snapshot."),
}
lines = {}
for row in Path(f"coverage/{name}.lcov").read_text().splitlines():
    if row.startswith("SF:"):
        key = Path(row[3:]).resolve()
        lines[key] = []
    elif row.startswith("DA:"):
        i, hits = map(int, row[3:].split(",")[:2])
        if not hits:
            lines[key].append(i)
for file in files:
    path = Path(file["filename"]).resolve()
    short = str(path.relative_to(Path("src").resolve()))
    if not short.startswith(groups.get(name, ("",))):
        continue
    print(
        short,
        *(
            f"{k}={v['covered']}/{v['count']}"
            for k, v in file["summary"].items()
            if k in {"lines", "branches", "functions"}
        ),
    )
    if lines[path]:
        print("lines", *lines[path])
    decisions = {}
    for n, c, e, d, yes, no, *_ in file["branches"]:
        pair = decisions.setdefault((n, c, e, d), [0, 0])
        pair[0] += yes
        pair[1] += no
    print(
        "missing",
        *(
            f"{n}:{c}" + ("T" if not yes else "") + ("F" if not no else "")
            for (n, c, e, d), (yes, no) in sorted(decisions.items())
            if not yes or not no
        ),
    )
