"""The library view consumes a media-neutral row. Providers own progress wording."""

import re

from .video.model import upcoming
from .video.state import hint

TYPES = {
    "anime": "番剧",
    "movie": "电影",
    "av": "AV 番号",
    "series": "电视剧",
    "novel": "小说",
    "comic": "漫画",
    "music": "音乐",
}


def progress(kind, sub, info):
    if "progressLabel" in info:
        return info["progressLabel"]
    if kind in ("movie", "av"):
        return "已入库" if info.get("available") else "等待入库"
    if "have" not in info:
        return "等待检查" if kind == "series" else "—"
    count = len(info["have"])
    total = sub.get("total")
    if kind == "anime" and not total:
        estimate = info.get("displayTotal", 0)
        if estimate >= max(info["have"] + info.get("gaps", []), default=0):
            total = estimate
    unit = {
        "anime": "集",
        "series": "集",
        "novel": "章",
        "comic": "话",
        "music": "首",
    }.get(kind, "项")
    return (f"{count} / {total}" if total else f"已入库 {count}") + " " + unit


def display_title(sub):
    if sub["kind"] == "series":
        return f"{sub['title']} · 第 {sub['season']} 季"
    if sub["kind"] == "movie" and sub.get("year"):
        return f"{sub['title']} ({sub['year']})"
    return re.sub(
        r"(?<=\S)(?:\s*[（(]\d{4}[）)]|\s*\[tmdbid=\d+\])+$", "", sub["title"]
    )


def summaries(state, *, preview=False):
    rows = []
    active = {}
    for job in state["jobs"].values():
        if job["state"] not in ("取消", "完成"):
            active.setdefault(job["key"], []).append(job)
    for key, sub in state["shows"].items():
        kind = sub["kind"]
        info = state["status"].get(key, {})
        errors = info.get("errors", [])
        jobs = active.get(key, [])
        if (
            kind == "av"
            and sub["enabled"]
            and not jobs
            and not info.get("finished")
            and upcoming(sub.get("releaseDate"))
        ):
            status = "待发行"
        elif errors or any(j["state"] == "异常" for j in jobs):
            status = "异常"
        elif jobs:
            status = "下载中"
        elif info.get("finished"):
            status = "已完成"
        elif not sub["enabled"]:
            status = "已暂停"
        elif info.get("gaps"):
            status = "补齐排队中" if info.get("backfillPending") else "待补齐"
        else:
            status = "订阅中"
        rows.append(
            dict(
                id=key,
                kind=kind,
                typeName=TYPES[kind],
                title=display_title(sub),
                image=sub.get("image", ""),
                progress=progress(kind, sub, info),
                updated=sub.get("updated", 0),
                status=status,
                enabled=sub["enabled"],
            )
        )
        if kind == "anime" and info.get("gaps") and status in ("待补齐", "补齐排队中"):
            gaps = info["gaps"]
            rows[-1]["hint"] = (
                "缺少第 "
                + "、".join(map(str, gaps[:8]))
                + (" 等" if len(gaps) > 8 else "")
                + " 集"
            )
        if kind in ("movie", "series", "av"):
            rows[-1]["hint"] = hint(kind, info, status, preview=preview)
            if status == "待发行":
                rows[-1]["progress"] = sub["releaseDate"] + " 发行"
                rows[-1]["hint"] = "发行日起自动检索资源。"
    return sorted(rows, key=lambda x: (not x["enabled"], -x["updated"], x["title"]))
