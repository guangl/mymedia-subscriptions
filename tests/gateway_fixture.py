"""Run only under MyMedia's isolated tests/subscriptions_stack.py harness."""

import os
import sys
from pathlib import Path

import httpx
import uvicorn

from subscriptions import providers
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
    catalogue.search = search
    catalogue.season_info = lambda ref, season: (3, [1, 2])
    resources.releases = synthetic_releases
    av.releases = lambda code: ([dict(title=code, url="test-only")], [])
    httpx.HTTPTransport.handle_request = offline
    uvicorn.run(app.app, fd=int(sys.argv[1]), log_level="warning")
