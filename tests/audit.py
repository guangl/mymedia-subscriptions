import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from subscriptions.io import fetch
from subscriptions.model import Show, inventory, migrate, parse, select

rows, files = json.load(sys.stdin)
shows = migrate(rows)
print(len(shows), "subscriptions")
for x in shows.values():
    s = Show(**x)
    if s.enabled:
        with TemporaryDirectory(dir="demo") as d:
            for file in files.get(f"{s.title}/{s.season}", []):
                (Path(d) / Path(file).name).write_bytes(b"x")
            have = inventory(Path(d), s.season)
            feeds = [list(parse(fetch(f.url))) for f in s.feeds]
            res, w = select(s, feeds, have, set(), {}, {})
            print(s.title[:5], len(res), sorted(have), list(w), flush=True)
