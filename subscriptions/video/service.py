"""Discovery and progress for videos. Network lookups happen outside the engine lock."""

import os
import time
from dataclasses import dataclass, field

from .. import torrent_identity
from . import archive, av, catalogue, library, resources
from .matching import select
from .model import KINDS, Video, upcoming
from .state import MOUNT_ERROR


def kinds():
    return [k for k in KINDS if k != "av" or library.private_enabled()]


def sources():
    result = {}
    for k in kinds():
        text = (
            av.label() if k == "av" else f"{catalogue.label(k)} · {resources.label()}"
        )
        if k in ("movie", "series") and archive.enabled():
            text += " · Internet Archive"
        if os.getenv("PREVIEW") != "1" and not library.configured(k):
            text += " · 未配置入库目录，仅可订阅"
        result[k] = text
    return result


def discover(kind, query, season=None):
    if kind == "av":
        if not library.private_enabled():
            raise ValueError("请先配置私密媒体库")
        # A not-yet-released number is a valid subscription. Resolve its resources
        # only on explicit refresh or on a scheduled check, never on keystrokes.
        code = av.normalize(query)
        # Keep stored identity stable across source changes. Only the view
        # reflects the effective network source.
        row = Video(kind="av", title=code, ref="av:" + code).model_dump()
        return [dict(row, source=av.label())]
    return catalogue.search(kind, query, season if season is not None else 1)


@dataclass
class Scan:
    libraries: dict = field(default_factory=dict)
    releases: dict = field(default_factory=dict)
    excluded_hashes: set[str] = field(default_factory=set)


@dataclass
class Review:
    have: set[int] = field(default_factory=set)
    aired: list[int] = field(default_factory=list)
    total: int = 0
    metadata: float = 0
    errors: list[str] = field(default_factory=list)
    picks: dict = field(default_factory=dict)
    rows: list[dict] = field(default_factory=list)

    def status(self, show, busy):
        missing = set(self.aired) - self.have - busy - set(show.skip)
        return dict(
            at=time.time(),
            errors=self.errors,
            have=sorted(self.have),
            gaps=sorted(missing),
            selected=bool(self.picks),
            available=1 in self.have,
            metadata=self.metadata,
            aired=self.aired,
            decisions=[]
            if show.kind == "av"
            else [
                dict(title=r["title"], reason=r["reason"] or "选中", n=r["n"])
                for r in self.rows[:100]
            ],
        )


def disc_key(entry):
    """Archive identifiers and BT hashes can differ for identical ISO contents."""
    if isinstance(entry, dict):
        digest = torrent_identity.digest(entry.get("sha1"))
        size = entry.get("size")
        if digest and type(size) is int and size > 0:
            return digest, size
    return None


def consumed_discs(history):
    return {
        key
        for receipt in history.values()
        if isinstance(receipt, dict) and (key := disc_key(receipt.get("disc")))
    }


def review(
    show, info, history, busy, scan, *, preview=False, refresh=False, retained=None
):
    result = Review(total=show.total)
    if show.kind == "av" and not library.private_enabled():
        result.errors.append("未启用私密媒体库")
        return result
    if not preview:
        result.have.update(library.inventory(show, scan.libraries))
    # MyMedia may move a file immediately after delivery. Retain its receipt so
    # a later scheduler tick never downloads it again under a different name.
    result.have.update(int(n) for n in history)
    known = result.have | busy | set(show.skip)
    if show.kind == "series":
        if not refresh and time.time() - info.get("metadata", 0) < 3600:
            result.aired = info.get("aired", [])
            result.metadata = info["metadata"]
        else:
            try:
                result.total, result.aired = catalogue.season_info(
                    show.ref, show.season
                )
                result.metadata = time.time()
            except (OSError, ValueError):
                result.errors.append("无法核实该季已播集数，稍后再试")
                return result
        missing = set(result.aired) - known
        if not missing:
            return result
    elif 1 in known:
        return result
    if show.kind == "av":
        if upcoming(show.releaseDate):
            return result
        # AV_PREVIEW alone may expose the input in a disposable environment.
        # It never authorizes sending identifiers to the opt-in public index.
        if preview and av.uses_index():
            try:
                library.root("av")
            except (OSError, ValueError):
                result.errors.append(
                    MOUNT_ERROR if library.configured("av") else "未启用私密媒体库"
                )
                return result
        if scan.excluded_hashes:
            releases, errors = av.releases(show.title, scan.excluded_hashes)
        else:
            releases, errors = av.releases(show.title)
    elif show.kind == "series" and archive.enabled():
        releases, errors = resources.releases(show, scan.releases, missing=missing)
        if retained is None:
            retained = consumed_discs(history)
    else:
        releases, errors = resources.releases(show, scan.releases)
    if show._english and not preview:
        # A copy organized under the English title also satisfies this subscription.
        result.have.update(library.inventory(show, scan.libraries))
    if retained:
        releases = [
            r
            for r in releases
            if not r.get("_disc") or disc_key(r.get("_file")) not in retained
        ]
    result.errors.extend(errors)
    result.rows, result.picks = select(show, releases, result.have, busy)
    if show.kind == "series":
        for n in result.picks.keys() - set(result.aired):
            result.picks.pop(n)["reason"] = "未确认播出"
    return result


def finish(show, info, busy):
    end = show["total"]
    have = set(info.get("have", []))
    if end and end in have and not busy and not info.get("errors"):
        if set(range(1, end + 1)) <= have | set(show["skip"]):
            show["enabled"] = False
            info.update(finished=True, gaps=[])
            return True
    return False


def delivered(show, info, n, busy):
    have = set(info.get("have", [])) | {n}
    info.update(
        have=sorted(have),
        gaps=sorted(set(info.get("gaps", [])) - have),
        available=1 in have,
        errors=[],
    )
    finish(show, info, busy)
