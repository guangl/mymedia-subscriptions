import base64
import fcntl
import hmac
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock, Thread
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import torrents
from .engine import Engine, error
from .io import QB, fetch, guard, identity
from .model import Show, migrate, season_number
from .providers import discover, feed, kinds
from .summary import summaries

engine = Engine(os.getenv("STATE", "data/state.json"))
st = engine.state
PREVIEW = os.getenv("PREVIEW") == "1"
if PREVIEW and st["live"]:
    raise RuntimeError("不可使用生产状态作为验收副本")


qb_lock = Lock()
qb_report = None
qb_checked = None


def downloader_status():
    # Keep qB task details and credentials out of the shared client response.
    global qb_report, qb_checked
    if not os.getenv("QB_URL"):
        return None
    with qb_lock:
        if qb_checked is not None and time.monotonic() - qb_checked < 10:
            return qb_report
        try:
            qb = QB(timeout=2)
            try:
                qb_report = qb.status()
            finally:
                qb.client.close()
        except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError):
            qb_report = {"connected": False}
        qb_checked = time.monotonic()
        return qb_report


@asynccontextmanager
async def life(app):
    with engine.file.with_suffix(".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not PREVIEW:
            Thread(target=engine.run, daemon=True).start()
        yield


app = FastAPI(lifespan=life, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def auth(request: Request, call_next):
    if request.url.path.startswith("/api/"):
        token = os.getenv("TOKEN", "")
        if len(token) < 16 or not hmac.compare_digest(
            request.headers.get("authorization", "").encode(),
            ("Bearer " + token).encode(),
        ):
            return JSONResponse({"detail": "请输入至少 16 位的服务令牌"}, 401)
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' https:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'"
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/api/{action}")
def api(action: str, body: dict):
    try:
        return command(action, body)
    except Exception as e:
        return JSONResponse({"detail": error(e)}, 400)


def command(action, b):
    key = b.get("key", "")
    if PREVIEW and action not in (
        "state",
        "save",
        "import",
        "delete",
        "toggle",
        "preview",
        "template",
        "discover",
        "anibt",
        "torrent",
        "interval",
        "refresh",
    ):
        raise ValueError("验收副本禁止调度和下载")
    if action == "torrent":
        value = b.get("source", "").strip()
        if value.startswith("magnet:?"):
            content = torrents.convert(value)
            name = "magnet"
        else:
            name = torrents.release_id(value) or value
            content = fetch(torrents.torrent_url(name))
        if not content.startswith(b"d") or not content.endswith(b"e"):
            raise ValueError("种子文件无效")
        return {
            "name": name + ".torrent",
            "content": base64.b64encode(content).decode("ascii"),
        }
    if action == "anibt":
        engine.personal.sync(link=b.get("link"), disconnect=b.get("disconnect") is True)
        return {"ok": True}
    if action == "refresh" and engine.personal.status["connected"]:
        engine.personal.sync()
    if PREVIEW and action == "refresh":
        for uid, v in list(st["shows"].items()):
            if not v["enabled"]:
                continue
            rows, picks, errors, have, _ = engine.evaluate(uid, Show(**v), True)
            with engine.lock:
                if st["shows"].get(uid) == v:
                    st["status"][uid] = dict(
                        at=time.time(),
                        errors=errors,
                        have=sorted(have),
                        gaps=sorted(picks),
                        decisions=[
                            dict(
                                title=r["title"], reason=r["reason"] or "选中", n=r["n"]
                            )
                            for r in rows
                        ],
                    )
        with engine.lock:
            engine.save()
        return {"ok": True}
    if action == "discover":
        if not b.get("kind"):
            raise ValueError("请选择媒体类型")
        return discover(b["kind"], b.get("q", "").strip(), b.get("season"))
    if action == "preview":
        rows, _, errors, have, _ = engine.evaluate(key, Show(**b["show"]), True)
        return dict(rows=rows, errors=errors, have=sorted(have))
    if action in ("preflight", "cutover"):
        if st["live"] or st["shows"] or st["jobs"]:
            raise ValueError("切换仅适用于空实例")
        incoming = migrate(b["rows"], b.get("exclude"))
        if not incoming:
            raise ValueError("空订阅")
    if action in ("start", "preflight", "cutover"):
        guard()
        qb = QB()
        try:
            tasks = qb.tasks()
            if any(
                t.get("progress", 0) < 1
                and not any(tag in st["jobs"] for tag in t.get("tags", "").split(", "))
                and "/番剧/" in t.get("save_path", "") + "/"
                for t in tasks
            ):
                raise ValueError("番剧目录仍有外部未完成任务")
        finally:
            qb.client.close()
        if action == "preflight":
            plan = {}
            for uid, v in incoming.items():
                if not v["enabled"]:
                    continue
                show = Show(**v)
                _, picks, errors, have, _ = engine.evaluate(uid, show, True)
                if errors:
                    raise ValueError(show.title + " " + str(errors))
                plan[f"{show.title} S{show.season}"] = {
                    "library": len(have),
                    "candidates": sorted(picks),
                }
            return {"count": len(incoming), "plan": plan}
        if not b.get("stopped"):
            raise ValueError("请先停用原调度器")
    if action == "state":
        downloader = downloader_status()
    with engine.lock:
        shows = st["shows"]
        if action == "state":
            return JSONResponse(
                {
                    **st,
                    "items": summaries(st),
                    "anibt": engine.personal.status,
                    "downloader": downloader,
                    "kinds": kinds(),
                    "preview": PREVIEW,
                    "inventory": {},
                }
            )
        if action == "cutover":
            if st["live"] or shows or st["jobs"]:
                raise ValueError("切换仅适用于空实例")
            st["interval"] = max(1, min(1440, int(b["interval"])))
            shows.update(incoming)
            st["live"] = True
        elif action == "save":
            if not key:
                item = b["show"]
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
                show = Show(**b["show"]).model_dump()
            if key and key not in shows:
                raise ValueError("订阅不存在")
            if any(
                i != key
                and (x["title"], x["season"]) == (show["title"], show["season"])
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
            if (previous.get("title"), previous.get("season")) == (
                show["title"],
                show["season"],
            ):
                info = st["status"].setdefault(key, {})
                info.update(at=0, decisions=[], errors=[], finished=False)
            else:
                st["status"].pop(key, None)
            st["seen"].pop(key, None)
        elif action == "import":
            if st["live"]:
                raise ValueError("先暂停调度")
            imported = migrate(b["rows"])
            for v in imported.values():
                if any(
                    (v["title"], v["season"]) == (x["title"], x["season"])
                    for x in shows.values()
                ):
                    raise ValueError("存在重复订阅，未导入")
            shows.update(imported)
        elif action == "delete":
            if engine.busy(key):
                raise ValueError("仍有未结束的任务")
            if engine.personal.status["connected"] and shows[key].get("bgm"):
                ignored = st.setdefault("anibtIgnored", [])
                if shows[key]["bgm"] not in ignored:
                    ignored.append(shows[key]["bgm"])
            del shows[key]
            for k in ("status", "seen"):
                st[k].pop(key, None)
        elif action == "template":
            st["templates"][b["name"]] = {
                k: v
                for k, v in Show(**b["show"]).model_dump().items()
                if k
                in (
                    "include",
                    "exclude",
                    "prefer",
                    "limit",
                    "wait",
                    "groups",
                    "ceiling",
                )
            }
        elif action == "interval":
            st["interval"] = max(1, min(1440, int(b["minutes"])))
        elif action == "refresh":
            for i in [key] if key else shows:
                st["status"].setdefault(i, {})["at"] = 0
            engine.cache.clear()
        elif action == "pause":
            st["live"] = False
        elif action == "start":
            st["live"] = True
        elif action == "toggle":
            for i in b["keys"]:
                shows[i]["enabled"] = bool(b["enabled"])
                st["status"].get(i, {}).pop("finished", None)
        elif action == "rollback":
            n = str(int(b["n"]))
            hist = st["history"][key]
            entry = hist[n]
            dest = Path(entry["path"])
            backup = Path(entry["backup"])
            if (
                int(n) in engine.busy(key)
                or not backup.is_file()
                or identity(dest) != entry["identity"]
                or identity(backup) != entry["previous"]["identity"]
            ):
                raise ValueError("文件已变化或任务未结束")
            os.replace(backup, dest)
            hist[n] = entry["previous"]
            shows[key]["locked"].append(int(n))
        elif action in ("stop", "startTask", "deleteTask", "retry"):
            j = st["jobs"][b["tag"]]
            if j["state"] in ("完成", "取消"):
                raise ValueError("任务已结束")
            qb = QB()
            try:
                task = next(
                    (x for x in qb.tasks() if j["tag"] in x["tags"].split(", ")), None
                )
                if action == "retry":
                    if task is None:
                        raise ValueError("未找到任务，请核实下载器后取消并重新检查")
                    j.update(state="等待下载器", error="")
                elif task:
                    qb.action(
                        {"deleteTask": "delete", "stop": "stop", "startTask": "start"}[
                            action
                        ],
                        task["hash"],
                    )
                if action == "deleteTask":
                    j["state"] = "取消"
                    shows[j["key"]]["skip"].append(j["n"])
            finally:
                qb.client.close()
        else:
            raise ValueError("未知操作")
        engine.log(
            key,
            {
                "save": "保存订阅",
                "import": "导入订阅",
                "start": "开始调度",
                "pause": "暂停调度",
                "rollback": "已回滚并锁定版本",
            }.get(action, action),
        )
        engine.save()
        engine.wake.set()
        return {"ok": True}
