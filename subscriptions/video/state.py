"""Keep private delivery data and internal indexer details off the wire."""

import re

from ..people.rules import visible
from . import av
from .av.sources import (
    ACCESS_ERRORS,
    BAY_ERROR,
    CONFIG_ERROR,
    INDEX_ERROR,
    KNABEN_ERROR,
    TOKYO_ERROR,
)
from .library import private_enabled

MOUNT_ERROR = "私密媒体库不可用，请检查独立挂载、标记和剩余空间"
SUBMIT_ERROR = "私密任务提交失败，请检查下载器"
DELIVERY_ERROR = "私密任务未能完成，请核对下载状态、文件名和目录"
SOURCE_ERRORS = frozenset(
    (
        CONFIG_ERROR,
        INDEX_ERROR,
        BAY_ERROR,
        KNABEN_ERROR,
        TOKYO_ERROR,
        *ACCESS_ERRORS.values(),
        "JavDB 暂不可用或需验证",
        "JavBus 暂不可用或需验证",
        MOUNT_ERROR,
        "未启用私密媒体库",
    )
)


JOB_FIELDS = ("key", "tag", "at", "progress", "state", "error", "speed")


def _deliveries(st, jobs):
    """Internal gateway join keys only. Never stat mutable paths while serving state."""
    result = {}
    for tag in jobs:
        job = st["jobs"][tag]
        key = job.get("key")
        if (
            job.get("kind") not in ("movie", "series", "av")
            or job.get("state") != "完成"
            or job.get("tag") != tag
            or st["shows"].get(key, {}).get("kind") != job["kind"]
        ):
            continue
        receipt = st["history"].get(key, {}).get(str(job.get("n")), {})
        parts = receipt.get("identity")
        if (
            not receipt.get("path")
            or job.get("path") != receipt["path"]
            or not receipt.get("url")
            or job.get("url") != receipt["url"]
            or type(receipt.get("device")) is not int
            or not isinstance(parts, list)
            or len(parts) != 3
            or any(type(x) is not int or x <= 0 for x in parts)
        ):
            continue
        result[tag] = [receipt["device"], *parts]
    return result


def public_state(st, *, compact=False, readiness=False):
    private = private_enabled()
    hidden = set()
    if not private:
        hidden = {key for key, sub in st["shows"].items() if sub["kind"] == "av"}
    result = dict(st, inventory={}, people=visible(st.get("people", {}), private))
    # This private projection must only come from current, visible receipts.
    result.pop("_deliveries", None)
    label = av.label()
    result["shows"] = {
        k: dict(sub, source=label) if sub["kind"] == "av" else sub
        for k, sub in st["shows"].items()
        if k not in hidden
    }
    result["status"] = {k: v for k, v in st["status"].items() if k not in hidden}
    for key, info in result["status"].items():
        if result["shows"].get(key, {}).get("kind") == "av":
            errors = [
                e if e in SOURCE_ERRORS else "无法检查私密订阅"
                for e in info.get("errors", [])
            ]
            result["status"][key] = dict(info, errors=errors, decisions=[])
    if not compact:
        result["seen"] = {k: v for k, v in st["seen"].items() if k not in hidden}
        result["history"] = {
            k: v
            for k, v in st["history"].items()
            if st["shows"].get(k, {}).get("kind") == "anime"
        }
    else:
        # Keep all show fields for Web backup. Only the in-process summary
        # needs status. Never serialize the per-release decisions in this view.
        result = {
            k: result[k]
            for k in ("live", "interval", "events", "shows", "status", "people")
        }
    jobs = {}
    for tag, job in st["jobs"].items():
        owner = st["shows"].get(job.get("key"), {}).get("kind")
        kind = job.get("kind") or owner
        if owner == "av" or kind == "av":
            if not private or owner != "av":
                continue
            job = {k: job[k] for k in JOB_FIELDS if k in job}
            job["title"] = "私密视频"
            if job.get("error") and job["error"] not in (SUBMIT_ERROR, DELIVERY_ERROR):
                job["error"] = DELIVERY_ERROR
        elif compact:
            keep = (*JOB_FIELDS, "title", "path")
            if kind == "series":
                keep = (*keep, "n")
            job = {k: job[k] for k in keep if k in job}
        else:
            # Recovery checkpoints may contain source URLs or downloader hashes.
            omit = ("url", "hash") if kind in ("series", "movie") else ()
            job = {
                k: v for k, v in job.items() if not k.startswith("_") and k not in omit
            }
        jobs[tag] = job
    result["jobs"] = jobs
    if readiness:
        result["_deliveries"] = _deliveries(st, jobs)
    return result


def hint(kind, info, status, *, preview=False):
    """Short explanations for the management view. No raw release names or paths."""
    if status == "已完成":
        return (
            "已按本季集数补齐。" if kind == "series" else "已确认入库，自动检查已结束。"
        )
    if status == "已暂停":
        return "恢复订阅后继续检查，已入库文件会保留。"
    if status == "异常":
        errors = info.get("errors", [])
        if not errors:
            return "请在运行记录中查看失败原因。"
        if kind == "av":
            return (
                "、".join(e for e in dict.fromkeys(errors) if e in SOURCE_ERRORS)
                or "无法检查私密订阅，请稍后重试。"
            )
        if "无法核实该季已播集数，稍后再试" in errors:
            return "暂时无法核实已播集数，已暂停本次匹配。"
        for error in errors:
            # Only show known labels and status codes, never raw upstream text.
            if match := re.fullmatch(
                r"(Prowlarr|Torrents\.csv) 索引请求失败（HTTP ([1-5][0-9]{2})）", error
            ):
                return f"{match[1]} 资源索引请求失败（HTTP {match[2]}）。"
            if re.fullmatch(
                r"(Prowlarr|Torrents\.csv) (索引请求超时|无法连接索引服务)", error
            ):
                return error + "。"
            if error in (
                "请检查 Prowlarr 地址与 API Key",
                "请在 Prowlarr 启用公开 BT 索引站",
            ):
                return error + "。"
        if any("Prowlarr" in e or "Torrents.csv" in e for e in errors):
            return "无法访问资源索引，请检查来源配置或稍后重试。"
        return "请检查媒体库的挂载、标记文件和剩余空间。"
    if status == "下载中":
        return "下载中，完成后自动入库。"
    if not info.get("at"):
        return "使用「模拟检查」查看匹配结果。" if preview else "等待调度检查。"
    if preview:
        matches = info.get("matches", [])
        if matches:
            return (
                f"模拟匹配到 {len(matches)} 集，未提交下载。"
                if kind == "series"
                else "模拟匹配成功，未提交下载。"
            )
    if kind == "series":
        aired = len(info.get("aired", []))
        gaps = info.get("gaps", [])
        if not aired:
            return "暂无确认已播的集数。"
        if gaps:
            numbers = "、".join(map(str, gaps[:6]))
            missing = (
                f"第 {numbers} 集"
                if len(gaps) <= 6
                else f"第 {numbers} 等 {len(gaps)} 集"
            )
            result = f"已播 {aired} 集，待补{missing}"
            if (
                not preview
                and not info.get("selected")
                and not info.get("backfillPending")
            ):
                result += "。暂未匹配到可下载的资源，将按设置的间隔继续检查。"
            return result
        return f"已跟上当前播出进度，共 {aired} 集。"
    if preview:
        return "本次模拟未找到符合条件的资源。"
    if info.get("selected"):
        return "已匹配资源，等待提交下载。"
    return "尚未找到符合条件的资源，将按设置的间隔继续检查。"
