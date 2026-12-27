"""Gate production files, executable statements, branch outcomes and named scenarios."""

import json
import xml.etree.ElementTree as ET
from pathlib import Path


def check():
    report = json.loads(Path("coverage/coverage.json").read_text())
    expected = {str(file) for file in Path("subscriptions").rglob("*.py")}
    if (
        not report["meta"]["branch_coverage"]
        or not expected
        or expected != set(report["files"])
    ):
        raise ValueError(f"覆盖率报告与源码不一致 {expected ^ set(report['files'])}")
    cases = ET.parse("coverage/tests.xml").findall(".//testcase")
    passed = {
        case.attrib["classname"] + "." + case.attrib["name"].split("[")[0]
        for case in cases
        if len(case) == 0
    }
    scenarios = json.loads(Path("ci/scenarios.json").read_text())
    if not scenarios or len(scenarios) != len(set(scenarios)):
        raise ValueError("测试场景清单为空或重复")
    missing = set(scenarios) - passed
    if missing:
        print("缺失场景", sorted(missing))
    totals = report["totals"]
    metrics = {
        "语句": (totals["covered_lines"], totals["num_statements"]),
        "分支": (totals["covered_branches"], totals["num_branches"]),
        "登记场景": (len(scenarios) - len(missing), len(scenarios)),
        "执行用例": (sum(not len(case) for case in cases), len(cases)),
    }
    for key, (hit, count) in metrics.items():
        print(f"{key}覆盖 {hit}/{count}")
    if any(hit != count or not count for hit, count in metrics.values()):
        raise SystemExit(
            "覆盖率未达到 100%，请检查 coverage 目录中的测试与覆盖率报告。"
        )


if __name__ == "__main__":
    check()
