"""Bounded background verification. Only the scheduler can publish the result."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass
from threading import Event
from time import monotonic

from . import intake


def _key(show, job):
    return (
        show.ref,
        show.season,
        show.name,
        job["key"],
        job["tag"],
        job["n"],
        job["url"],
        job["title"],
        job["hash"],
        job.get("_expected"),
        job.get("_disc"),
        job["_file"].copy(),
    )


def _prepare(stage, job, show, probe, extra):
    files = [p for p in stage.rglob("*") if p.is_file() and p.resolve() == p]
    with ExitStack() as scratch:
        batch = scratch.enter_context(
            intake.verified(stage, files, job, show, probe, extra)
        )
        return scratch.pop_all(), batch


@dataclass
class _Completion:
    # Per submission, so a late callback cannot age the next result.
    wake: Event
    at: float | None = None

    def __call__(self, _):
        self.at = monotonic()
        self.wake.set()


class Worker:
    """One scratch directory at most. Keep large hashes and OCR off qB polling."""

    def __init__(self, wake):
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="archive")
        self.wake = wake
        self.future = None
        self.tag = None

    def discard(self):
        if self.future is not None and self.future.done():
            future, self.future, self.tag = self.future, None, None
            if not future.exception():
                future.result()[0].close()

    def expire(self, live, jobs):
        # Pause, cancellation and replacement cannot authorize a late result.
        # Only time spent waiting for a receipt ages a result. Verification
        # itself can take longer than the retention window on a large disc.
        if self.future is None:
            return
        job = jobs.get(self.tag)
        finished = self.completion.at
        if (
            not live
            or not job
            or job["state"] in ("取消", "完成", "异常")
            or job.get("_manual")
            or (finished is not None and monotonic() - finished > 1200)
        ):
            self.discard()

    @contextmanager
    def poll(self, stage, job, show, probe, extra):
        key = _key(show, job)
        if self.future is not None and self.tag == job["tag"] and self.key != key:
            self.discard()
        if self.future is None:
            self.key = key
            self.tag = job["tag"]
            self.completion = _Completion(self.wake)
            self.future = self.pool.submit(
                _prepare,
                stage,
                deepcopy(job),
                show.model_copy(deep=True),
                probe,
                frozenset(extra),
            )
            self.future.add_done_callback(self.completion)
        if self.key != key or not self.future.done():
            yield None
            return
        future, self.future, self.tag = self.future, None, None
        scratch, batch = future.result()
        with scratch:
            yield batch
