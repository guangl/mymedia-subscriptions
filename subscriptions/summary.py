"""The library view consumes a media-neutral row. Providers own progress wording."""

import re

TYPES = {
    "anime": "番剧",
    "movie": "电影",
    "series": "电视剧",
    "novel": "小说",
    "comic": "漫画",
    "music": "音乐",
}


def progress(kind, sub, info):
    if "progressLabel" in info:
        return info["progressLabel"]
    if kind == "movie":
        return "已入库" if info.get("available") else "等待入库"
    if "have" not in info:
        return "—"
    count = len(info["have"])
    total = sub.get("total")
    unit = {
        "anime": "集",
        "series": "集",
        "novel": "章",
        "comic": "话",
        "music": "首",
    }.get(kind, "项")
    return (f"{count} / {total}" if total else f"已入库 {count}") + " " + unit


def summaries(state):
    rows = []
    for key, sub in state["shows"].items():
        kind = sub["kind"]
        info = state["status"].get(key, {})
        errors = info.get("errors", [])
        jobs = [
            j
            for j in state["jobs"].values()
            if j["key"] == key and j["state"] not in ("取消", "完成")
        ]
        if errors or any(j["state"] == "异常" for j in jobs):
            status = "异常"
        elif jobs:
            status = "下载中"
        elif info.get("finished"):
            status = "已完成"
        elif not sub["enabled"]:
            status = "已暂停"
        elif info.get("gaps"):
            status = "待补齐"
        else:
            status = "订阅中"
        rows.append(
            dict(
                id=key,
                kind=kind,
                typeName=TYPES[kind],
                title=re.sub(
                    r"(?<=\S)(?:\s*[（(]\d{4}[）)]|\s*\[tmdbid=\d+\])+$",
                    "",
                    sub["title"],
                ),
                image=sub.get("image", ""),
                progress=progress(kind, sub, info),
                updated=sub.get("updated", 0),
                status=status,
                enabled=sub["enabled"],
            )
        )
    return sorted(rows, key=lambda x: (not x["enabled"], -x["updated"], x["title"]))
