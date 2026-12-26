import json
import os
import threading
import time
from datetime import date
from pathlib import Path
from uuid import uuid4

import httpx

from . import anibt, mikan, personal, torrents
from .io import QB, REMOTE, directory, fetch, guard, install
from .model import Show, inventory, parse, select
from .providers import BGM, feed


def error(e):
    return str(e)[:180] if isinstance(e, ValueError) else type(e).__name__


def initial():
    return dict(
        live=False,
        interval=15,
        shows={},
        status={},
        jobs={},
        history={},
        events=[],
        seen={},
        outbox=[],
        notes={},
        templates={},
    )


class Engine:
    def __init__(self, path):
        self.file = Path(path)
        self.file.parent.mkdir(exist_ok=True, parents=True)
        self.lock = threading.RLock()
        self.state = (
            json.loads(self.file.read_text()) if self.file.exists() else initial()
        )
        self.personal = personal.Personal(self)
        self.cache = {}
        self.wake = threading.Event()

    def save(self):
        tmp = self.file.with_suffix(".tmp")
        with tmp.open("w") as f:
            os.chmod(tmp, 0o600)
            json.dump(self.state, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(self.file)

    def log(self, key, msg, notify=False):
        st = self.state
        title = st["shows"].get(key, {}).get("title", "系统")
        text = f"{title} · {msg}"
        now = int(time.time())
        if (
            st["events"]
            and st["events"][0]["text"] == text
            and now - st["events"][0]["at"] < 3600
        ):
            return
        st["events"] = [dict(at=now, text=text)] + st["events"][:499]
        if (
            notify
            and st["shows"].get(key, {}).get("notify", True)
            and now - st["notes"].get(text, 0) > 86400
        ):
            st["notes"][text] = now
            if os.getenv("WEBHOOK"):
                st["outbox"].append(text)

    def busy(self, key):
        return {
            j["n"]
            for j in self.state["jobs"].values()
            if j["key"] == key and j["state"] not in ("完成", "取消")
        }

    def evaluate(self, key, s, refresh=False):
        feeds = []
        errors = []
        mapping = []
        for f in s.feeds:
            try:
                at, rows = self.cache.get(f.url, (0, []))
                if f.url == personal.ENDPOINT:
                    with self.lock:
                        if not self.personal.status[
                            "connected"
                        ] or self.personal.status.get("error"):
                            raise ValueError("请检查 AniBT 个人订阅连接")
                        rows = self.personal.rows.get(s.bgm, [])
                elif refresh or time.time() - at > 300:
                    if s.bgm and f.url == feed(s.bgm):
                        raw = anibt.rss.get(f.url.removeprefix(anibt.BASE), ttl=120)
                    else:
                        raw = fetch(f.url)
                    rows = list(parse(raw))
                    if len(self.cache) > 500:
                        self.cache.clear()
                    self.cache[f.url] = (time.time(), rows)
                # Offsets belong to a subscription, never to the shared RSS cache.
                if (
                    s.automatic
                    and not f.offset
                    and s.bgm
                    and f.url in (feed(s.bgm), personal.ENDPOINT)
                ):
                    try:
                        mapping = anibt.groups(s.bgm)["seriesNumberMap"]
                        if mapping:
                            rows = list(anibt.mapped(rows, mapping))
                    except (httpx.HTTPError, ValueError, OSError, KeyError, TypeError):
                        pass
                if f.url in (feed(s.bgm), personal.ENDPOINT):
                    rows = [{**row, "aniBT": True} for row in rows]
                feeds.append(rows)
            except Exception as e:
                errors.append(f"来源 {len(feeds) + 1} · " + error(e))
                feeds.append([])
        if (
            s.automatic
            and s.bgm
            and s.feeds[0].url == feed(s.bgm)
            and not s.feeds[0].offset
        ):
            try:
                source = "mikan:" + str(s.bgm)
                at, extra = self.cache.get(source, (0, []))
                if refresh or time.time() - at > 300:
                    extra = mikan.releases(s)
                    self.cache[source] = (time.time(), extra)
                if mapping:
                    extra = list(anibt.mapped(extra, mapping))
                feeds[0] = feeds[0] + extra
            except Exception as exc:
                errors.append("蜜柑 · " + error(exc))
        if s.automatic:
            feeds = [[dict(row) for row in rows] for rows in feeds]
            torrents.stats([row for rows in feeds for row in rows])
        have = inventory(
            directory(s),
            s.season,
            self.state.get("inventory", {}).get(f"{s.title}/{s.season}", [])
            if os.environ.get("PREVIEW") == "1"
            else None,
        )
        with self.lock:
            hist = self.state["history"].get(key, {})
            seen = self.state["seen"].get(key, {}).copy()
            results, picks = select(s, feeds, have, self.busy(key), hist, seen)
        return results, picks, errors, have, seen

    def metadata(self, key, s):
        if not s.bgm:
            return
        st = self.state
        info = st["status"].get(key, {})
        if time.time() - info.get("metadata", 0) < 43200:
            return
        if s.automatic and not s.renew:
            if not s.total or not s.image:
                rows = anibt.catalogue(bgmId=s.bgm)
                if not rows:
                    return
                row = rows[0]
                with self.lock:
                    if st["shows"].get(key) != s.model_dump():
                        return
                    if not s.total and 0 < row["total"] <= 5000:
                        st["shows"][key]["total"] = s.total = row["total"]
                    if not s.image and row["image"]:
                        st["shows"][key]["image"] = s.image = row["image"]
                    st["status"].setdefault(key, {})["metadata"] = time.time()
            return
        data = json.loads(fetch(f"{BGM}v0/subjects/{s.bgm}"))
        eps = json.loads(fetch(f"{BGM}v0/episodes?subject_id={s.bgm}&type=0&limit=100"))
        aired = [
            int(x["sort"])
            for x in eps["data"]
            if x.get("airdate")
            and x["airdate"] <= date.today().isoformat()
            and int(x["sort"]) == x["sort"]
        ]
        related = (
            json.loads(fetch(f"{BGM}v0/subjects/{s.bgm}/subjects")) if s.renew else []
        )
        with self.lock:
            if st["shows"].get(key) != s.model_dump():
                return
            info = st["status"].setdefault(key, {})
            info.update(metadata=time.time(), aired=aired)
            if not s.total and not s.feeds[0].offset and 0 < data.get("eps", 0) <= 5000:
                st["shows"][key]["total"] = s.total = data["eps"]
            for x in related:
                if (
                    x["relation"] != "续集"
                    or x["type"] != 2
                    or any(v["bgm"] == x["id"] for v in st["shows"].values())
                ):
                    continue
                nxt = json.loads(fetch(f"{BGM}v0/subjects/{int(x['id'])}"))
                if nxt["platform"] != "TV":
                    continue
                new = Show(
                    **{
                        **s.model_dump(),
                        "season": s.season + 1,
                        "bgm": x["id"],
                        "updated": 0,
                        "image": (nxt.get("images") or {}).get("common", ""),
                        "feeds": [{"url": feed(x["id"])}],
                        "start": 1,
                        "end": 0,
                        "total": 0,
                        "day": 0,
                        "locked": [],
                        "corrections": {},
                        "skip": [],
                        "renew": False,
                        "upgrade": False,
                    }
                )
                if any(
                    v["title"] == new.title and v["season"] == new.season
                    for v in st["shows"].values()
                ):
                    continue
                st["shows"][uuid4().hex] = new.model_dump()
                self.log(key, f"已续订 S{new.season}", True)
                break

    def scan(self, key, qb, remaining):
        st = self.state
        s = Show(**st["shows"][key])
        try:
            self.metadata(key, s)
        except Exception as e:
            with self.lock:
                self.log(key, "元数据更新失败 " + error(e))
        rows, picks, errors, have, seen = self.evaluate(key, s)
        with self.lock:
            if (
                st["shows"].get(key) != s.model_dump()
                or not st["live"]
                or not s.enabled
            ):
                return remaining
            guard()
            st["seen"][key] = seen
            info = st["status"].setdefault(key, {})
            latest = max(
                [
                    r["n"]
                    for r in rows
                    if 0 < r["n"] <= (s.total or 5000)
                    and r["reason"] not in ("超出范围或已忽略", "待确认集数或特别篇")
                ],
                default=0,
            )
            if latest > info.get("latest", 0) or not info.get("changed"):
                info.update(changed=time.time(), latest=latest)
            if time.time() - info["changed"] > 14 * 86400:
                self.log(key, "14 天无新集", True)
            aired = set(info.get("aired", [])) if not s.feeds[0].offset else set()
            expected = aired | set(range(1, latest + 1))
            gaps = sorted(
                n
                for n in expected
                if s.start <= n <= (s.end or s.total or 5000)
                and n not in have
                and n not in self.busy(key)
                and n not in s.skip
            )
            info.update(
                at=time.time(),
                errors=errors,
                have=sorted(have),
                gaps=gaps,
                decisions=[
                    {"title": r["title"], "reason": r["reason"] or "选中", "n": r["n"]}
                    for r in rows[:100]
                ],
            )
            for msg in errors:
                self.log(key, msg, True)
            if gaps:
                self.log(key, "待补集 " + str(gaps[:20]), True)
            end = s.end or s.total
            if (
                end >= s.start
                and not s.upgrade
                and not s.renew
                and not self.busy(key)
                and end in have
                and all(n in have or n in s.skip for n in range(s.start, end + 1))
            ):
                info["finished"] = True
                st["shows"][key]["enabled"] = False
                self.log(key, "已完结", True)
                return remaining
            for n, r in sorted(picks.items()):
                if remaining <= 0:
                    break
                if (
                    n in self.busy(key)
                    or n in inventory(directory(s), s.season)
                    and not s.upgrade
                ):
                    continue
                if any(
                    j["url"] == r["url"] and j["state"] not in ("完成", "取消")
                    for j in st["jobs"].values()
                ):
                    continue
                tag = "af-" + uuid4().hex
                job = dict(
                    **r, key=key, tag=tag, state="提交中", at=time.time(), progress=0
                )
                st["jobs"][tag] = job
                self.save()
                remaining -= 1
                try:
                    qb.add(job)
                    job["state"] = "等待下载器"
                    self.log(key, f"E{n} 已提交", True)
                except Exception as e:
                    job.update(state="异常", error=error(e))
                    self.log(key, f"E{n} 提交异常 " + error(e), True)
                self.save()
            return remaining

    def sync(self, qb, tasks):
        st = self.state
        for j in list(st["jobs"].values()):
            with self.lock:
                if not st["live"]:
                    return
                if j["state"] in ("完成", "取消", "异常"):
                    continue
                key = j["key"]
                try:
                    task = next(
                        (t for t in tasks if j["tag"] in t["tags"].split(", ")), None
                    )
                    if task is None:
                        if time.time() - j["at"] > 180:
                            raise ValueError("未找到对应任务，请检查重复种子或下载器")
                        continue
                    if task["save_path"].rstrip("/") != REMOTE + "/" + j["tag"]:
                        raise ValueError("保存路径不符")
                    j.update(
                        progress=task["progress"],
                        speed=task.get("dlspeed", 0),
                        eta=task.get("eta", 0),
                        hash=task["hash"],
                        state=task["state"],
                    )
                    if task["state"] in ("error", "missingFiles"):
                        raise ValueError("下载器报告错误")
                    if task["progress"] < 1:
                        if torrents.release_id(j.get("url", "")) and not j.get(
                            "trackerChecked"
                        ):
                            try:
                                qb.ensure_tracker(task["hash"])
                            except Exception:
                                self.log(key, "AniBT Tracker 核对失败，保留原下载任务")
                            j["trackerChecked"] = True
                        if (
                            time.time() - max(task.get("last_activity", 0), j["at"])
                            > 86400
                        ):
                            self.log(key, f"E{j['n']} 下载停滞", True)
                        continue
                    if task["state"] not in (
                        "uploading",
                        "stalledUP",
                        "pausedUP",
                        "stoppedUP",
                        "forcedUP",
                        "queuedUP",
                    ):
                        continue
                    hist = st["history"].setdefault(key, {})
                    num = str(j["n"])
                    hist[num] = install(Show(**st["shows"][key]), j, hist.get(num))
                    st["shows"][key]["updated"] = time.time()
                    j.update(state="完成", path=hist[num]["path"])
                    self.log(key, "E" + num + " 已入库", True)
                except Exception as e:
                    j.update(state="异常", error=error(e))
                    self.log(key, f"E{j['n']} " + error(e), True)
                self.save()

    def cycle(self):
        st = self.state
        if not st["live"]:
            return
        guard()
        qb = QB()
        try:
            self.sync(qb, qb.tasks())
            self.personal.sync(automatic=True)
            remaining = max(
                0, 5 - sum(j["at"] > time.time() - 900 for j in st["jobs"].values())
            )
            for key in list(st["shows"]):
                if not st["live"]:
                    break
                if (
                    not st["shows"].get(key, {}).get("enabled")
                    or time.time() - st["status"].get(key, {}).get("at", 0)
                    < st["interval"] * 60
                ):
                    continue
                try:
                    remaining = self.scan(key, qb, remaining)
                except Exception as e:
                    with self.lock:
                        self.log(key, error(e), True)
                with self.lock:
                    self.save()
        finally:
            qb.client.close()

    def run(self):
        while True:
            self.wake.clear()
            try:
                self.cycle()
            except Exception as e:
                with self.lock:
                    self.log("", "调度失败 " + error(e), True)
            try:
                if self.state["outbox"] and os.getenv("WEBHOOK"):
                    msg = self.state["outbox"][0]
                    httpx.post(
                        os.environ["WEBHOOK"],
                        json={"title": "订阅服务", "text": msg, "body": msg},
                        timeout=8,
                    ).raise_for_status()
                    with self.lock:
                        self.state["outbox"].pop(0)
            except httpx.HTTPError:
                pass
            with self.lock:
                self.save()
            self.wake.wait(30)
