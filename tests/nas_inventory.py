"""Read an ANI-RSS export and a local library to build an inventory on stdout."""

import argparse
import json
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("export", type=Path, help="Path to the ANI-RSS JSON export")
parser.add_argument("library", type=Path, help="Root of the anime library")
args = parser.parse_args()
rows = json.loads(args.export.read_text(encoding="utf-8"))
root = args.library
print(
    json.dumps(
        [
            rows,
            {
                (x["title"] + "/" + str(x["season"])): [
                    p.name
                    for p in (root / x["title"] / ("Season " + str(x["season"]))).glob(
                        "*"
                    )
                    if p.is_file() and p.stat().st_size
                ]
                for x in rows
                if x["enable"]
            },
        ]
    )
)
