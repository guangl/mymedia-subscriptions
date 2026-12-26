"""Run only under MyMedia's isolated tests/subscriptions_stack.py harness."""

import os
import sys
from pathlib import Path

import httpx
import uvicorn

from subscriptions import providers
from subscriptions.people import private, public
from subscriptions.video import av, catalogue, resources


def anime(q):
    return [
        dict(kind="anime", title=q, image="", bgm=456, total=12, day=4, enabled=True)
    ]


def search(kind, q, season=1):
    return [
        dict(
            kind=kind,
            title=q,
            originalTitle="Test",
            image="",
            ref="tvmaze:456" if kind == "series" else "wikidata:Q123",
            season=season,
            year=2025,
            enabled=True,
            day=0,
            bgm=0,
            total=0 if kind == "series" else 1,
            source=catalogue.label(kind),
        )
    ]


def offline(*args, **kwargs):
    raise AssertionError("No outgoing requests permitted in the gateway fixture")


def person_prefix(kind):
    return "wikidata:Q" if kind == "movie" else "tvmaze:"


def people(kind, role, q):
    if kind == "av":
        return [
            dict(name=q, ref="javdb:star1", hint="DEMO-900"),
            dict(name=q, ref="javdb:star2", hint="DEMO-101"),
        ]
    return [
        dict(name=q, ref=person_prefix(kind) + "700", hint="代表作《山间》"),
        dict(
            name=q, ref=person_prefix(kind) + "701", hint="代表作《北岸来信》《归途》"
        ),
    ]


def credits(kind, role, ref):
    if ref != ("javdb:star2" if kind == "av" else person_prefix(kind) + "701"):
        raise ValueError("选择了其他同名人物")
    # Simulate a new credit after the baseline has been saved for this exact role.
    followed = any(
        (r["kind"], r["role"], r["ref"]) == (kind, role, ref)
        for r in app.st.get("people", {}).values()
    )
    if kind == "av":
        works = [
            dict(kind=kind, ref="av:DEMO-101", title="DEMO-101"),
            dict(kind=kind, ref="av:DEMO-102", title="DEMO-102"),
        ]
    elif kind == "series":
        works = [
            dict(kind=kind, ref="tvmaze:801", title="归途", season=n, year=2025)
            for n in (1, 2)
        ]
    else:
        works = [
            dict(kind=kind, ref="wikidata:Q801", title="北岸来信", year=2025),
            dict(kind=kind, ref="wikidata:Q802", title="冬日来客", year=2026),
        ]
    return works if followed else works[:1]


def synthetic_releases(show, cache):
    if show.kind == "movie":
        names = ["Test (2025) 1080p", "Test (1990) 1080p"]
    else:
        names = [f"Test S{show.season:02}E{n:02} 1080p" for n in (1, 2, 3)]
    return [dict(title=name, url="test-only") for name in names], []


if __name__ == "__main__":
    if (
        os.getenv("PREVIEW") != "1"
        or not os.getenv("STATE")
        or Path(os.environ["STATE"]).exists()
        or os.getenv("QB_URL")
    ):
        raise RuntimeError("Requires an isolated empty preview without a downloader")
    # Import after validating the disposable path. app loads STATE at module scope.
    from subscriptions import app

    providers.SEARCH[providers.MediaKind.ANIME] = anime
    public.search = private.search = people
    public.credits = private.credits = credits
    catalogue.search = search
    catalogue.season_info = lambda ref, season: (3, [1, 2])
    resources.releases = synthetic_releases
    av.releases = lambda code: ([dict(title=code, url="test-only")], [])
    httpx.HTTPTransport.handle_request = offline
    uvicorn.run(app.app, fd=int(sys.argv[1]), log_level="warning")
