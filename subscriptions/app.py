import base64
import fcntl
import hmac
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock, Thread

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import management, recovery, torrents, transfers
from .engine import Engine, error
from .io import QB, fetch, guard, identity
from .model import Show, migrate
from .providers import discover, kinds
from .summary import summaries
from .video import library
from .video import service as video
from .video.av import sources as private_sources
from .video.catalogue.seasons import season_numbers
from .video.model import KINDS, video_input
from .video.state import public_state

engine = Engine(os.getenv("STATE", "data/state.json"))
st = engine.state
if private_sources.configurable():
    private_sources.configure(st.get("avSource", "multi"))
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
            private_sources.load_details(engine.file.with_suffix(".details.json"))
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
        "seasons",
        "saveSeasons",
        "import",
        "delete",
        "toggle",
        "preview",
        "template",
        "discover",
        "people",
        "anibt",
        "torrent",
        "interval",
        "refresh",
    ):
        raise ValueError("验收副本禁止调度和下载")
    if action == "credit":
        engine.people.resolve(b)
        return {"ok": True}
    if action == "people":
        return engine.people.command(b)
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
    if (
        action == "refresh"
        and engine.personal.status["connected"]
        and (not key or st["shows"].get(key, {}).get("kind") == "anime")
    ):
        engine.personal.sync()
    if PREVIEW and action == "refresh":
        return management.refresh_preview(engine, key)
    if action == "seasons":
        return {"seasons": season_numbers(b.get("ref"))}
    if action == "saveSeasons":
        show = b.get("show")
        if not isinstance(show, dict) or show.get("kind") != "series":
            raise ValueError("请选择电视剧")
        numbers = season_numbers(show.get("ref"))
        if (
            not numbers
            or b.get("seasons") != numbers
            or any(type(n) is not int for n in b["seasons"])
        ):
            raise ValueError("季数已变化，请重新打开作品资料")
        with engine.operations, engine.lock:
            count = management.save_seasons(engine, show, numbers)
            if count:
                engine.log("", f"新增 {count} 季订阅")
                engine.save()
                engine.wake.set()
            return {"ok": True, "added": count}
    if action == "discover":
        if not b.get("kind"):
            raise ValueError("请选择媒体类型")
        return discover(b["kind"], b.get("q", "").strip(), b.get("season"))
    if action == "preview":
        if b["show"].get("kind") in KINDS:
            show = video_input(b["show"])
            result = engine.review_video(
                key, show, video.Scan(), preview=PREVIEW, refresh=True
            )
            return dict(
                rows=[{k: r[k] for k in ("title", "n", "reason")} for r in result.rows],
                errors=result.errors,
                have=sorted(result.have),
            )
        rows, _, errors, have, _ = engine.evaluate(key, Show(**b["show"]), True)
        return dict(rows=rows, errors=errors, have=sorted(have))
    if action in ("preflight", "cutover"):
        if st["live"] or st["shows"] or st["jobs"] or st.get("people"):
            raise ValueError("切换仅适用于空实例")
        incoming = migrate(b["rows"], b.get("exclude"))
        if not incoming:
            raise ValueError("空订阅")
    if action in ("start", "preflight", "cutover"):
        guard()
        qb = QB()
        try:
            tasks = qb.tasks()
            with engine.lock:
                owned = transfers.owned_tags(st["jobs"])
            if any(transfers.blocks_anime_start(task, owned) for task in tasks):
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
            compact = b.get("compact") is True
            snapshot = public_state(
                st, compact=compact, readiness=b.get("_readiness") is True
            )
            items = summaries(snapshot, preview=PREVIEW)
            if not PREVIEW and b.get("_credits") is True:
                snapshot["_credits"] = engine.people.candidates()
            if compact:
                del snapshot["status"]
            return JSONResponse(
                {
                    **snapshot,
                    "items": items,
                    "sources": video.sources(),
                    **(
                        {"avSource": private_sources.mode()}
                        if private_sources.configurable()
                        else {}
                    ),
                    "anibt": engine.personal.status,
                    "downloader": downloader,
                    "kinds": kinds(),
                    "preview": PREVIEW,
                }
            )
    if action in ("stop", "startTask", "deleteTask", "retry"):
        return management.control_task(engine, action, b["tag"], QB)
    with engine.operations, engine.lock:
        shows = st["shows"]
        if action == "cutover":
            if st["live"] or shows or st["jobs"] or st.get("people"):
                raise ValueError("切换仅适用于空实例")
            st["interval"] = max(1, min(1440, int(b["interval"])))
            shows.update(incoming)
            st["live"] = True
        elif action == "save":
            key = management.save(engine, key, b["show"])
        elif action == "import":
            if st["live"]:
                raise ValueError("先暂停调度")
            shows.update(
                management.restore(b["rows"], shows, library.private_enabled())
            )
        elif action == "delete":
            management.delete(engine, key)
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
            if "avSource" in b:
                private_sources.configure(b["avSource"])
                st["avSource"] = private_sources.mode()
            else:
                st["interval"] = max(1, min(1440, int(b["minutes"])))
        elif action == "backfill":
            if not st["live"]:
                raise ValueError("请先恢复自动调度")
            if not key and b.get("all") is not True:
                raise ValueError("请选择待补齐的订阅")
            keys = [i for i in ([key] if key else shows) if engine.backfill_targets(i)]
            if not keys:
                raise ValueError("当前没有可补齐的订阅")
            for i in keys:
                st["status"][i]["backfillPending"] = True
            engine.save()
            engine.wake.set()
            return {"ok": True, "count": len(keys)}
        elif action == "refresh":
            if not key:
                engine.people.request_check()
            for i in [key] if key else shows:
                if i not in shows:
                    raise ValueError("订阅不存在")
                info = st["status"].setdefault(i, {})
                info["at"] = 0
                info.pop("localCheck", None)
                if shows[i]["kind"] == "series" or (
                    key and shows[i]["kind"] == "anime" and not shows[i].get("total")
                ):
                    info.pop("metadata", None)
            engine.cache.clear()
        elif action == "pause":
            st["live"] = False
            recovery.reset(engine)
        elif action == "start":
            st["live"] = True
        elif action == "toggle":
            if not all(i in shows for i in b["keys"]):
                raise ValueError("订阅不存在")
            for i in b["keys"]:
                shows[i]["enabled"] = bool(b["enabled"])
                recovery.reset(engine, i)
                info = st["status"].get(i, {})
                info.pop("backfillPending", None)
                info.pop("finished", None)
                info.pop("localCheck", None)
        elif action == "rollback":
            if shows[key]["kind"] != "anime":
                raise ValueError("影视订阅不覆盖旧文件")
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
