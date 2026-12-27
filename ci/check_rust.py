"""Require complete coverage for all production Rust sources and named scenarios."""

import json
import re
from pathlib import Path


def check():
    root = Path("coverage/subscriptions")
    report = json.loads(root.with_suffix(".json").read_text())["data"][0]
    source = {p.resolve() for p in Path("src").rglob("*.rs") if p.name != "tests.rs"}
    files = {Path(f["filename"]).resolve(): f for f in report["files"]}
    lcov = {}
    errors = []
    for record in root.with_suffix(".lcov").read_text().split("end_of_record"):
        if not record.strip():
            continue
        lines = record.strip().splitlines()
        path = Path(lines[0].removeprefix("SF:")).resolve()
        if path in lcov:
            raise ValueError(f"Duplicate report for {path}")
        lcov[path] = {}
        for row in lines[1:]:
            kind, value = row.split(":", 1)
            if kind in {"LF", "LH", "FNF", "FNH", "BRF", "BRH"}:
                lcov[path][kind] = int(value)
            if (
                (kind == "DA" and value.split(",")[1] == "0")
                or (kind == "FNDA" and value.split(",")[0] == "0")
                or (kind == "BRDA" and value.split(",")[-1] in {"0", "-"})
            ):
                errors.append(f"{path.name} {row}")
    if not source or source != files.keys() or source != lcov.keys():
        raise ValueError(
            f"Source inventory mismatch {source ^ files.keys()} {source ^ lcov.keys()}"
        )
    for key, prefix in [("lines", "L"), ("functions", "FN"), ("branches", "BR")]:
        totals = report["totals"][key]
        print(f"Rust {key} {totals['covered']}/{totals['count']}")
        if not totals["count"] or totals["covered"] != totals["count"]:
            errors.append(key)
        for path, file in files.items():
            row = file["summary"][key]
            if (
                row["covered"] != row["count"]
                or lcov[path][prefix + "F"] != lcov[path][prefix + "H"]
            ):
                errors.append(f"{path.name} {key} {row}")
    names = json.loads(Path("ci/rust_scenarios.json").read_text())
    log = root.with_suffix(".log").read_text()
    passed = set(re.findall(r"^test (\S+) \.\.\. ok$", log, re.M))
    expected = set(names)
    print(f"Rust scenarios {len(expected & passed)}/{len(names)}")
    if not names or len(names) != len(expected) or expected != passed:
        errors.append(f"Scenario inventory mismatch {sorted(expected ^ passed)}")
    if "0 failed; 0 ignored; 0 measured; 0 filtered out" not in log:
        errors.append("Incomplete Rust tests")
    if errors:
        raise SystemExit("\n".join(errors))


if __name__ == "__main__":
    check()
