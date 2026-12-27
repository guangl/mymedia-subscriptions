"""Subscription mutations run under the engine lock. Preview reads release it for I/O."""

import time
from uuid import uuid4

from . import io, recovery, switching, torrent_identity, transfers
from .model import Show, migrate, season_number
from .people.rules import remember_removal
from .providers import feed
from .video import selection
from .video import service as video
from .video.model import KINDS, Video, filename, parse_show, video_input


def build(item, shows, key):
    if item.get("kind") in KINDS:
        if key:
            raise ValueError("请通过暂停或取消管理影视订阅")
        if item["kind"] not in video.kinds():
            raise ValueError("请先配置私密媒体库")
        show = video_input(item).model_dump()
    elif not key:
        bgm = int(item.get("bgm", 0))
        if item.get("kind") != "anime" or bgm <= 0:
            raise ValueError("请选择要订阅的作品")
        if any(x.get("bgm") == bgm for x in shows.values()):
            raise ValueError("该作品已订阅")
        title = item["title"].strip().replace("/", "／").replace(chr(92), "＼")
        show = Show(
            season=season_number(title),
            title=title,
            bgm=bgm,
            image=item.get("image", ""),
            day=item.get("day", 0),
            total=item.get("total", 0),
            originalTitle=item.get("originalTitle", ""),
            automatic=True,
            feeds=[{"url": feed(bgm)}],
        ).model_dump()
    else:
        if key in shows and shows[key]["kind"] != "anime":
            raise ValueError("无法更改订阅类型")
        show = Show(**item).model_dump()
    return show


def save(engine, key, item):
    st = engine.state
    shows = st["shows"]
    show = build(item, shows, key)
    if key and key not in shows:
        raise ValueError("订阅不存在")
    identity_keys = identities(show)
    if any(
        i != key and x["kind"] == show["kind"] and identities(x) & identity_keys
        for i, x in shows.items()
    ):
        raise ValueError("订阅已存在")
    if (
        key
        and any(shows[key][p] != show[p] for p in ("title", "season", "bgm"))
        and (engine.busy(key) or st["history"].get(key))
    ):
        raise ValueError("已有任务，请新建订阅")
    key = key or uuid4().hex
    previous = shows.get(key, {})
    shows[key] = show
    recovery.reset(engine, key)
    if (previous.get("title"), previous.get("season")) == (
        show["title"],
        show["season"],
    ):
        info = st["status"].setdefault(key, {})
        info.update(at=0, decisions=[], errors=[], finished=False)
    else:
        st["status"].pop(key, None)
    st["seen"].pop(key, None)
    return key


def save_seasons(engine, item, numbers):
    """Validate the complete set before adding any season. Keep paused rows intact."""
    shows = engine.state["shows"]
    existing = set()
    for row in shows.values():
        if row.get("kind") == "series":
            existing.update(identities(row))
    additions = {}
    for season in numbers:
        show = build(dict(item, season=season), shows, "")
        if ("series", "ref", show["ref"], season) in existing:
            continue
        if identities(show) & existing:
            raise ValueError(f"第 {season} 季与已有订阅的文件名冲突")
        additions[uuid4().hex] = show
    shows.update(additions)
    return len(additions)


def delete(engine, key):
    st = engine.state
    shows = st["shows"]
    if key not in shows:
        raise ValueError("订阅不存在")
    if engine.busy(key):
        raise ValueError("仍有未结束的任务")
    if engine.personal.status["connected"] and shows[key].get("bgm"):
        ignored = st.setdefault("anibtIgnored", [])
        if shows[key]["bgm"] not in ignored:
            ignored.append(shows[key]["bgm"])
    if shows[key]["kind"] == "av":
        st["history"].pop(key, None)
        st["jobs"] = {tag: j for tag, j in st["jobs"].items() if j["key"] != key}
    remember_removal(st.get("people", {}), shows[key])
    del shows[key]
    for k in ("status", "seen"):
        st[k].pop(key, None)


def identities(row):
    kind = row.get("kind", "anime")
    if kind == "anime":
        return {(kind, row["title"], row["season"])}
    year = row.get("year")
    name = filename(row["title"]) + (f" ({year})" if year else "")
    season = row["season"]
    return {
        (kind, "ref", row["ref"], season),
        (kind, "path", name.casefold(), season),
    }


def restore(rows, existing, allow_av):
    if not isinstance(rows, list) or not all(isinstance(x, dict) for x in rows):
        raise ValueError("订阅备份格式不正确")
    incoming = migrate([x for x in rows if x.get("kind", "anime") == "anime"])
    for row in rows:
        kind = row.get("kind", "anime")
        if kind == "anime":
            continue
        if kind == "av" and not allow_av:
            raise ValueError("请先配置私密媒体库")
        incoming[uuid4().hex] = video_input(row, backup=True).model_dump()
    used = {key for sub in existing.values() for key in identities(sub)}
    for sub in incoming.values():
        keys = identities(sub)
        if keys & used:
            raise ValueError("存在重复订阅，未导入")
        used.update(keys)
    return incoming


def refresh_preview(engine, key):
    st = engine.state
    scan = video.Scan()
    with engine.lock:
        pending = [
            (k, dict(row))
            for k, row in st["shows"].items()
            if row["enabled"] and (not key or key == k)
        ]
    for uid, v in pending:
        show = parse_show(v)
        if isinstance(show, Video):
            result = engine.review_video(uid, show, scan, preview=True, refresh=True)
            status = result.status(show, set())
            status["matches"] = sorted(result.picks)
        else:
            rows, picks, errors, have, _ = engine.evaluate(uid, show, True)
            status = dict(
                at=time.time(),
                errors=errors,
                have=sorted(have),
                gaps=sorted(picks),
                decisions=[
                    dict(title=r["title"], reason=r["reason"] or "选中", n=r["n"])
                    for r in rows
                ],
            )
        with engine.lock:
            if st["shows"].get(uid) == v:
                st["status"][uid] = status
                if isinstance(show, Video):
                    st["shows"][uid]["total"] = result.total
    with engine.lock:
        engine.save()
    return {"ok": True}


def control_task(engine, action, tag, downloader):
    """Serialize user controls with delivery but allow state reads during the request."""
    if action not in ("retry", "stop", "startTask", "deleteTask"):
        raise ValueError("未知任务操作")
    with engine.operations:
        with engine.lock:
            job = engine.state["jobs"].get(tag)
            if not job or job["state"] in ("完成", "取消"):
                raise ValueError("任务已结束")
        qb = downloader()
        try:
            tasks = transfers.Tasks(qb.tasks())
            task = tasks.get(job, io.REMOTE)
            if task and not torrent_identity.digest(task.get("hash")):
                raise ValueError("无法核实下载任务")
            if "_swap" in job:
                switching.cancel(engine, qb, job, tasks)
            if action == "retry":
                if task is None:
                    raise ValueError("未找到任务，请核实下载器后取消并重新检查")
            elif task:
                command = {"deleteTask": "delete", "stop": "stop", "startTask": "start"}
                if action == "startTask" and job.get("_selectionFailed"):
                    raise ValueError("请先重新核对下载文件")
                if action == "startTask" and job.get("_selecting"):
                    if not selection.prepare(qb, job, task):
                        raise ValueError("正在核对下载文件")
                    with engine.lock:
                        job.pop("_selecting")
                        engine.save()
                qb.action(command[action], task["hash"])
        finally:
            qb.client.close()
        with engine.lock:
            job.pop("_watch", None)
            job.pop("_starting", None)
            if action == "stop":
                job["_manual"] = True
            elif action == "startTask":
                job.pop("_manual", None)
            elif action == "retry":
                if job.pop("_selectionFailed", None):
                    job["_selecting"] = True
                    job.pop("_selectionSince", None)
                for flag in (
                    "_deliveryRetries",
                    "_unusable",
                    "_downloadFailed",
                    "_stageWaitSince",
                ):
                    job.pop(flag, None)
                job.update(state="等待下载器", error="")
            else:
                job["state"] = "取消"
                engine.state["shows"][job["key"]]["skip"].append(job["n"])
            if job.get("kind") != "av":
                engine.log("", action)
            engine.save()
            engine.wake.set()
            return {"ok": True}
