import json
import os
import threading
import time
from datetime import date
from pathlib import Path
from uuid import uuid4

import httpx

from . import (
    anibt,
    anime_library,
    mikan,
    monitor,
    notifications,
    personal,
    recovery,
    torrent_identity,
    torrents,
    transfers,
)
from .io import QB, REMOTE, PendingStage, directory, fetch, guard, install
from .model import SECONDARY, Show, all_groups, inventory, parse, select
from .people.service import People
from .providers import BGM, feed
from .video import library
from .video import service as video
from .video.archive import handoff, preparation
from .video.model import Video, parse_show, upcoming
from .video.state import DELIVERY_ERROR, MOUNT_ERROR, SUBMIT_ERROR

BACKFILL_SECONDS = 15 * 60
STAGE_WAIT_SECONDS = 30 * 60


def _count(value):
    return value if type(value) is int and 0 < value <= 5000 else 0


def _catalogue_row(bgm):
    try:
        return next(
            (row for row in anibt.catalogue(bgmId=bgm) if row.get("bgm") == bgm), None
        )
    except (ValueError, OSError, httpx.HTTPError, KeyError, TypeError):
        return None


def _display_total(show, subject, episodes):
    """Check a complete regular-episode list without changing download limits."""
    rows = episodes["data"]
    if not rows or len(rows) != episodes.get("total") or show.corrections:
        return 0
    if len({feed.offset for feed in show.feeds}) != 1:
        return 0
    offset = show.feeds[0].offset
    numbers = [row.get("sort") for row in rows]
    if not all(
        type(n) in (int, float) and 0 < n <= 5000 and int(n) == n for n in numbers
    ):
        return 0
    first = int(min(numbers))
    if sorted(numbers) != list(range(first, first + len(rows))):
        return 0
    if (not offset and first != 1) or offset > 0:
        return 0
    total = first + len(rows) - 1 + offset
    if first + offset < 1 or not _count(total):
        return 0
    count = _count(subject.get("eps"))
    if not count:
        row = _catalogue_row(show.bgm)
        count = _count(row.get("total")) if row else 0
    return total if count == len(rows) else 0


def error(e):
    return str(e)[:180] if isinstance(e, ValueError) else type(e).__name__


def _verify_stage_receipt(job, task):
    # advance() verifies the expected hash and remote save path. A mirrored
    # handoff also requires an unambiguous completion report on every attempt.
    if (
        task["state"] not in transfers.COMPLETED
        or type(task["progress"]) not in (int, float)
        or task["progress"] != 1
        or job["tag"] not in transfers.tags(task)
        or not torrent_identity.digest(task["hash"])
    ):
        raise ValueError("无法核实下载任务") from None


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
        # Writers acquire the operation lock before the state lock. The latter
        # protects mutable dictionaries, never a downloader call or video copy.
        self.operations = threading.Lock()
        self.lock = threading.RLock()
        self.state = (
            json.loads(self.file.read_text()) if self.file.exists() else initial()
        )
        # Normalize persisted feeds before optimistic comparisons with Show.
        for entry in self.state["shows"].values():
            if entry.get("kind") == "anime":
                for source in entry["feeds"]:
                    source["url"] = all_groups(source["url"])
        self.personal = personal.Personal(self)
        self.people = People(self)
        self.cache = {}
        self.downloads = set()
        self.wake = threading.Event()
        self.archive = preparation.Worker(self.wake)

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
        sub = st["shows"].get(key, {})
        if sub.get("kind") == "av":
            # Even exception messages or paths can contain an identifier.
            return
        title = sub.get("title", "系统")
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

    def evaluate(self, key, s, refresh=False, *, replacing=None):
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
        if recovery.preview():
            names = self.state.get("inventory", {}).get(f"{s.title}/{s.season}")
            have = inventory(Path(), s.season, names or ())
            primary = None
        else:
            primary = directory(s)
            have = anime_library.inventory(primary, s)
        with self.lock:
            hist = self.state["history"].get(key, {})
            if s.upgrade and primary is not None:
                hist = hist.copy()
                for n, files in have.items():
                    if not anime_library.upgradeable(primary, s, n, files):
                        hist.pop(str(n), None)
            prior = self.state["seen"].get(key, {})
            seen = prior.copy()
            results, picks = select(
                s, feeds, have, self.busy(key) - {replacing}, hist, seen
            )
            # Normal scans skip busy episodes. A newly eligible secondary feed
            # first seen during recovery must keep its original wait deadline.
            if replacing is not None and s.wait:
                episode = str(replacing)
                if (
                    episode in seen
                    and episode not in prior
                    and self.state["shows"].get(key) == s.model_dump()
                    and any(
                        job["key"] == key
                        and job["n"] == replacing
                        and recovery.enabled(self.state, job)
                        for job in self.state["jobs"].values()
                    )
                ):
                    self.state["seen"].setdefault(key, {})[episode] = seen[episode]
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
                row = _catalogue_row(s.bgm)
                if row:
                    with self.lock:
                        if st["shows"].get(key) != s.model_dump():
                            return
                        if (
                            not s.total
                            and not s.feeds[0].offset
                            and _count(row["total"])
                        ):
                            st["shows"][key]["total"] = s.total = row["total"]
                        if not s.image and row["image"]:
                            st["shows"][key]["image"] = s.image = row["image"]
                        if s.total:
                            st["status"].setdefault(key, {})["metadata"] = time.time()
            if s.total:
                return
        data = json.loads(fetch(f"{BGM}v0/subjects/{s.bgm}"))
        eps = json.loads(
            fetch(f"{BGM}v0/episodes?subject_id={s.bgm}&type=0&limit=100", timeout=35)
        )
        aired = [
            int(x["sort"])
            for x in eps["data"]
            if x.get("airdate")
            and x["airdate"] <= date.today().isoformat()
            and int(x["sort"]) == x["sort"]
        ]
        declared = _count(data.get("eps")) if not s.feeds[0].offset else 0
        inferred = 0 if s.total or declared else _display_total(s, data, eps)
        related = (
            json.loads(fetch(f"{BGM}v0/subjects/{s.bgm}/subjects")) if s.renew else []
        )
        with self.lock:
            if st["shows"].get(key) != s.model_dump():
                return
            info = st["status"].setdefault(key, {})
            info.update(metadata=time.time(), aired=aired)
            if not s.total and declared:
                st["shows"][key]["total"] = s.total = declared
            if inferred:
                info["displayTotal"] = inferred
            else:
                info.pop("displayTotal", None)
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
                    v.get("kind") == "anime"
                    and v["title"] == new.title
                    and v["season"] == new.season
                    for v in st["shows"].values()
                ):
                    continue
                st["shows"][uuid4().hex] = new.model_dump()
                self.log(key, f"已续订 S{new.season}", True)
                break

    def review_video(
        self, key, show, scan, *, preview=False, refresh=False, replacing=None
    ):
        with self.lock:
            info = self.state["status"].get(key, {}).copy()
            history = self.state["history"].get(key, {}).copy()
            busy = self.busy(key) - {replacing}
            retained = (
                transfers.retained_discs(self.state, key, replacing=replacing)
                if show.kind == "series" and os.getenv("VIDEO_DVD_EPISODES") == "1"
                else None
            )
        return video.review(
            show,
            info,
            history,
            busy,
            scan,
            preview=preview,
            refresh=refresh,
            retained=retained,
        )

    def _disc_options(self, key, show, result):
        # Only reconsider approved alternatives for the same aired episode.
        # Record the reason before building the visible selection summary.
        for n, release in list(result.picks.items()):
            if not release.get("_disc"):
                continue
            options = sorted(
                (r for r in result.rows if r["n"] == n and r["reason"] == SECONDARY),
                key=lambda r: r["score"],
                reverse=True,
            )
            for row in [release, *options]:
                row["reason"] = recovery.disc_issue(self, key, show, row)
                if not row["reason"]:
                    result.picks[n] = row
                    break
            else:
                del result.picks[n]
                if not result.picks:
                    result.errors.append(release["reason"])

    def scan_video(self, key, show, qb, remaining, scan, targets=None):
        st = self.state
        try:
            guard(show)
            result = self.review_video(key, show, scan, refresh=targets is not None)
            if targets is not None:
                result.picks = {
                    n: row for n, row in result.picks.items() if n in targets
                }
            have = {}
            if not result.errors and result.picks and remaining:
                # Check the mount again after network I/O, before taking the
                # state lock. A disconnected disk must never look like an empty library.
                guard(show)
                have = library.inventory(show, scan.libraries)
                if show.kind == "series":
                    self._disc_options(key, show, result)
        except (OSError, ValueError) as exc:
            with self.lock:
                if st["shows"].get(key) == show.model_dump() and st["live"]:
                    info = st["status"].setdefault(key, {})
                    info.update(
                        at=time.time(),
                        errors=[MOUNT_ERROR if show.kind == "av" else error(exc)],
                    )
            return remaining
        with self.lock:
            entry = st["shows"].get(key)
            if not st["live"] or not show.enabled or entry != show.model_dump():
                return remaining
            entry["total"] = show.total = result.total
            busy = self.busy(key)
            info = result.status(show, busy)
            previous = st["status"].get(key, {})
            if previous.get("backfillPending"):
                info["backfillPending"] = True
            st["status"][key] = info
            if video.finish(entry, info, busy):
                self.log(key, "已入库", True)
                return remaining
            if result.errors or not result.picks or not remaining:
                return remaining
        return self.submit(key, show, qb, remaining, result.picks, have)

    def scan(self, key, qb, remaining, scan=None, *, targets=None):
        st = self.state
        with self.lock:
            if key not in st["shows"]:
                return remaining
            s = parse_show(st["shows"][key])
        if isinstance(s, Video):
            return self.scan_video(key, s, qb, remaining, scan or video.Scan(), targets)
        try:
            self.metadata(key, s)
        except Exception as e:
            with self.lock:
                self.log(key, "元数据更新失败 " + error(e))
        rows, picks, errors, have, seen = self.evaluate(
            key, s, refresh=targets is not None
        )
        if targets is not None:
            picks = {
                n: row for n, row in picks.items() if n in targets and n not in have
            }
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
            # A rolling RSS window can lose older releases between checks.
            expected = aired | set(info.get("gaps", [])) | set(range(1, latest + 1))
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
        return self.submit(key, s, qb, remaining, picks, have)

    def submit(self, key, s, qb, remaining, picks, have):
        st = self.state
        if isinstance(s, Show) and picks and remaining and not recovery.preview():
            primary = directory(s)
            current = anime_library.inventory(primary, s)
            if s.upgrade:
                picks = {
                    n: row
                    for n, row in picks.items()
                    if n not in current
                    or (
                        current[n] == have.get(n)
                        and anime_library.upgradeable(primary, s, n, current[n])
                    )
                }
            have = current
        for n, release in sorted(picks.items()):
            if remaining <= 0:
                break
            with self.operations:
                if recovery.disc_issue(self, key, s, release):
                    continue
                with self.lock:
                    if (
                        recovery.preview()
                        or not st["live"]
                        or not s.enabled
                        or st["shows"].get(key) != s.model_dump()
                    ):
                        break
                    job = transfers.reserve(self, key, s, n, release, have)
                    if job is None:
                        continue
                remaining -= 1
                try:
                    if job["url"].startswith("https:") and hasattr(qb, "source"):
                        payload, identity = qb.source(job["url"])
                        # Space or mounts may have changed during the HTTPS request.
                        # No POST has happened, so this reservation can be withdrawn.
                        if recovery.disc_issue(self, key, s, job):
                            with self.lock:
                                del st["jobs"][job["tag"]]
                                self.save()
                            remaining += 1
                            continue
                        with self.lock:
                            if transfers.taken(self, identity, except_tag=job["tag"]):
                                raise ValueError("下载器已有相同种子")
                            job["_expected"] = identity
                            if "_file" in job:
                                job["_selecting"] = True
                            self.save()
                        if "_file" in job:
                            qb.add(job, stopped=True, payload=payload)
                        else:
                            qb.add(job, payload=payload)
                    else:
                        qb.add(job)
                except Exception as e:
                    # Only a local source error or an explicit refusal proves
                    # that no transfer was started. Never repeat a timed-out POST.
                    rejected = isinstance(e, torrent_identity.Rejected)
                    with self.lock:
                        job.update(
                            state="异常" if isinstance(e, ValueError) else "等待下载器",
                            error=SUBMIT_ERROR if s.kind == "av" else error(e),
                            _rejected=rejected,
                            _uncertain=not rejected,
                        )
                        self.log(key, f"E{n} 提交异常 " + error(e), True)
                        self.save()
                else:
                    with self.lock:
                        job["state"] = "等待下载器"
                        self.downloads.add(
                            job.get("_expected") or torrent_identity.magnet(job["url"])
                        )
                        self.log(key, f"E{n} 已提交", True)
                        self.save()
        return remaining

    def sync(self, qb, tasks):
        monitor.sync(self, qb, tasks)

    def failed(self, job, exc):
        job.update(
            state="异常",
            error=DELIVERY_ERROR if job.get("kind") == "av" else error(exc),
        )
        self.log(job["key"], f"E{job['n']} " + error(exc), True)
        self.save()

    def sync_task(self, qb, job, task):
        key = job["key"]
        with self.lock:
            action = transfers.advance(self, job, task, REMOTE)
            if action is None:
                return
            if action == "install":
                show = parse_show(self.state["shows"][key])
                previous = self.state["history"].get(key, {}).get(str(job["n"]))
        if action == "tracker":
            try:
                qb.ensure_tracker(job["hash"])
            except Exception:
                with self.lock:
                    self.log(key, "AniBT Tracker 核对失败，保留原下载任务")
            with self.lock:
                job["trackerChecked"] = True
            return
        waiting = "_stageWaitSince" in job
        if waiting:
            _verify_stage_receipt(job, task)
        try:
            if job.get("_file"):
                _verify_stage_receipt(job, task)
                receipt = handoff.deliver(self, show, job)
                if receipt is None:
                    return
            else:
                receipt = install(show, job, previous)
        except PendingStage:
            if not waiting:
                _verify_stage_receipt(job, task)
            with self.lock:
                now = time.time()
                started = job.setdefault("_stageWaitSince", now)
                if (
                    type(started) not in (int, float)
                    or not 0 <= now - started < STAGE_WAIT_SECONDS
                ):
                    job.pop("_stageWaitSince", None)
                    raise ValueError("下载目录同步超时，请核对暂存目录映射") from None
                job.update(state="等待入库", speed=0)
                if started == now:
                    self.save()
            return
        with self.lock:
            job.pop("_stageWaitSince", None)
            transfers.complete(self, show, job, receipt)
            self.save()

    def check_paused(self, key):
        """Reconcile disabled anime from disk only, including imported subscriptions."""
        st = self.state
        with self.lock:
            entry = st["shows"].get(key)
            info = st["status"].get(key, {})
            if (
                not entry
                or entry["enabled"]
                or entry["kind"] != "anime"
                or info.get("finished")
                or self.busy(key)
                or time.time() - info.get("localCheck", 0) < st["interval"] * 60
            ):
                return
            show = Show(**entry)
        have = anime_library.inventory(directory(show), show)
        end = show.end or show.total
        missing = [
            n
            for n in range(show.start, end + 1)
            if n not in have and n not in show.skip
        ]
        with self.lock:
            if (
                not st["live"]
                or st["shows"].get(key) != show.model_dump()
                or self.busy(key)
            ):
                return
            info = st["status"].setdefault(key, {})
            info.update(
                localCheck=time.time(),
                have=sorted(n for n in have if not show.total or n <= show.total),
                gaps=missing,
                finished=(
                    end >= show.start
                    and end in have
                    and not missing
                    and not show.upgrade
                    and not show.renew
                ),
            )

    def backfill_targets(self, key):
        show = self.state["shows"].get(key, {})
        info = self.state["status"].get(key, {})
        if (
            not show.get("enabled")
            or show["kind"] not in ("anime", "series")
            or info.get("finished")
            or info.get("errors")
            or not info.get("gaps")
            or self.busy(key)
        ):
            return set()
        return set(info["gaps"]) - set(show.get("skip", []))

    def check_due(self, key, qb, remaining, scan):
        with self.lock:
            info = self.state["status"].get(key, {})
            now = time.time()
            last = info.get("at", 0)
            show = self.state["shows"].get(key, {})
            if show.get("kind") == "av" and upcoming(show.get("releaseDate")):
                return remaining
            regular = now - last >= self.state["interval"] * 60
            manual = info.get("backfillPending", False)
            due = now - max(last, info.get("backfillAt", 0)) >= BACKFILL_SECONDS
            targets = self.backfill_targets(key) if manual or due or regular else set()
            if not targets:
                info.pop("backfillPending", None)
            if manual and targets and not remaining:
                return remaining
            # A regular scan already covers all gaps. Extra passes must not
            # postpone the normal schedule or upgrade existing episodes.
            extra = bool(targets and (manual or (due and not regular and remaining)))
            if not extra and not regular:
                return remaining
            if targets:
                info["backfillAt"] = now
                self.log(
                    key,
                    ("手动补齐" if manual else "定时补齐")
                    + " "
                    + str(sorted(targets)[:20]),
                )
        try:
            if not extra:
                return self.scan(key, qb, remaining, scan)
            return self.scan(key, qb, remaining, scan, targets=targets)
        finally:
            with self.lock:
                current = self.state["status"].get(key)
                if extra and current is not None:
                    if manual:
                        current.pop("backfillPending", None)
                    current.update(at=last, backfillAt=now)
                self.save()

    def cycle(self):
        st = self.state
        with self.operations:
            with self.lock:
                owner = st["jobs"].get(self.archive.tag)
                enabled = owner is not None and recovery.enabled(st, owner)
            self.archive.expire(enabled, st["jobs"])
        if not st["live"] or recovery.preview():
            return
        qb = None
        try:
            guard()
            qb = QB()
            tasks = qb.tasks()
        except Exception:
            if qb is not None:
                qb.client.close()
            with self.lock:
                recovery.reset(self)
                self.save()
            raise
        try:
            self.sync(qb, tasks)
            self.personal.sync(automatic=True)
            self.people.check_due()
            remaining = recovery.capacity(st)
            scan = video.Scan()
            with self.lock:
                keys = sorted(
                    st["shows"],
                    key=lambda k: not st["status"].get(k, {}).get("backfillPending"),
                )
            for key in keys:
                if not st["live"]:
                    break
                try:
                    if not st["shows"].get(key, {}).get("enabled"):
                        self.check_paused(key)
                        continue
                    remaining = self.check_due(key, qb, remaining, scan)
                except Exception as e:
                    with self.lock:
                        self.log(key, error(e), True)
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
                    notifications.send(msg)
                    with self.lock:
                        self.state["outbox"].pop(0)
            except (httpx.HTTPError, httpx.InvalidURL, ValueError):
                pass
            with self.lock:
                self.save()
            self.wake.wait(30)
