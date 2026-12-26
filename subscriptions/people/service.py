"""Manage person rules separately from the individual works they create."""

from time import monotonic, time

from .. import management
from ..video import library
from ..video.model import video_input
from . import private, public, rules


def _provider(kind):
    return private if kind == "av" else public


def _credits(who):
    kind, role, ref = who
    rows = _provider(kind).credits(kind, role, ref)
    result = {}
    for row in rows:
        if row.get("kind") != kind:
            raise ValueError("作品类型与人物订阅不一致")
        work = video_input(row).model_dump()
        result[rules.marker(work)] = work
    return result


def _active(rule):
    return rule is not None and (rule["kind"] != "av" or library.private_enabled())


def _append(engine, rule, works):
    """Remember overlaps too, so removal is respected on subsequent refreshes."""
    seen = set(rule["seen"])
    used = {
        key
        for show in engine.state["shows"].values()
        if show["kind"] == rule["kind"]
        for key in management.identities(show)
    }
    for marker, work in works.items():
        if marker in seen:
            continue
        keys = management.identities(work)
        if not used & keys:
            management.save(engine, "", work)
            rule["added"] += 1
            used.update(keys)
        seen.add(marker)
    rule["seen"] = sorted(seen)


class People:
    def __init__(self, engine):
        self.engine = engine
        # Reuse a recently displayed credit list only for the initial baseline.
        # Never use this cache for an update or keep it in the persisted state.
        self.previews = {}

    @property
    def entries(self):
        return self.engine.state.setdefault("people", {})

    def command(self, body):
        op = body.get("op")
        allowed = library.private_enabled()
        if op == "search":
            kind, role = rules.scope(body, allowed)
            query = rules.person_name(body.get("q"))
            return _provider(kind).search(kind, role, query)
        if op in ("works", "follow"):
            who = rules.identity(body, allowed)
            if op == "works":
                works = _credits(who)
                with self.engine.lock:
                    if len(self.previews) >= 64:
                        self.previews.pop(next(iter(self.previews)))
                    self.previews[who] = monotonic(), list(works)
                return list(works.values())
            self.follow(who, rules.person_name(body.get("name")))
        elif op in ("refresh", "toggle", "unfollow"):
            key = body.get("key")
            if not isinstance(key, str):
                raise ValueError("人物订阅不存在")
            if op == "refresh":
                self.refresh(key)
            else:
                self.manage(key, op, body.get("enabled"))
        else:
            raise ValueError("未知的人物订阅操作")
        return {"ok": True}

    def follow(self, who, name):
        with self.engine.lock:
            at, baseline = self.previews.pop(who, (0, None))
        if baseline is None or monotonic() - at > 300:
            baseline = list(_credits(who))
        if not baseline:
            raise ValueError("暂无可确认的相关作品")
        with self.engine.operations, self.engine.lock:
            if who[0] == "av" and not library.private_enabled():
                raise ValueError("请先配置私密媒体库")
            rules.follow(self.entries, who, name, baseline, time())
            self.engine.save()

    def manage(self, key, op, enabled):
        with self.engine.operations, self.engine.lock:
            rule = self.entries.get(key)
            if not _active(rule):
                raise ValueError("人物订阅不存在")
            if op == "unfollow":
                del self.entries[key]
            elif type(enabled) is bool:
                # Replace the object to invalidate an in-flight result, even
                # if the user immediately resumes the same rule.
                self.entries[key] = dict(rule, enabled=enabled)
            else:
                raise ValueError("请指定是否启用人物订阅")
            self.engine.save()
            self.engine.wake.set()

    def refresh(self, key, *, automatic=False):
        engine = self.engine
        with engine.lock:
            rule = self.entries.get(key)
            if not _active(rule) or not rule["enabled"]:
                if automatic:
                    return
                raise ValueError("人物订阅不存在或已暂停")
            if automatic and not engine.state["live"]:
                return
            who = rules.identity(rule, library.private_enabled())
        # A provider can be slow or temporarily inaccessible. Never hold
        # either writer lock during these calls, or log private names/URLs.
        try:
            works = _credits(who)
            error = "" if works else "暂无可确认的相关作品"
        except Exception as exc:
            if rule["kind"] == "av":
                error = "私密人物来源暂不可用或需验证"
            elif isinstance(exc, ValueError):
                error = str(exc)[:180] or "人物来源暂不可用"
            else:
                error = "人物来源暂不可用，请稍后再试"
            works = {}
        with engine.operations, engine.lock:
            if self.entries.get(key) is not rule or not _active(rule):
                return
            if automatic and not engine.state["live"]:
                return
            if works:
                _append(engine, rule, works)
            self.entries[key] = dict(rule, at=time(), error=error)
            engine.save()
            if not automatic:
                engine.wake.set()

    def request_check(self):
        """Queue active rules alongside the work refresh, under the caller's lock."""
        for rule in self.entries.values():
            if rule["enabled"] and _active(rule):
                rule["at"] = 0

    def check_due(self):
        # Check the oldest due rule per cycle so a large number of people
        # cannot block ordinary downloads behind a long chain of lookups.
        with self.engine.lock:
            before = time() - self.engine.state["interval"] * 60
            due = [
                (rule["at"], key)
                for key, rule in self.entries.items()
                if rule["enabled"] and rule["at"] <= before and _active(rule)
            ]
        if due:
            self.refresh(min(due)[1], automatic=True)
