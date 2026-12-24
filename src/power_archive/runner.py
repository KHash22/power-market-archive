"""Running sources: fetch what is planned, store it, and keep one failure from spreading."""

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime

import requests

from .http import TEMPORARY, OutOfTime, deadline
from .model import Batch, Item, NotPublished, Source

CHUNK = 24  # items saved per transaction


class Incomplete(Exception):
    """Only part of an item could be read. Those rows are stored, but the item counts as failed and stays outstanding."""

    def __init__(self, reason: str, batch: Batch):
        super().__init__(reason)
        self.batch = batch


def run_source(source: Source, store, now: datetime, seconds: float, clock=time.monotonic) -> bool:
    """Fetch and store everything outstanding, up to a time limit. Returns False on any failure."""
    run = _Run(source, store, now, clock)
    run.turn(seconds)
    run.finish()
    return run.error is None


def run_all(sources: list[Source], store, now: datetime, seconds: float, clock=time.monotonic) -> list[str]:
    """Give each source a turn, then go round again with those that have work left.

    Every turn gets an equal share of the time that remains, so unused time passes on and one
    backlog can't starve the rest.
    """
    end = clock() + seconds
    runs = waiting = [_Run(source, store, now, clock) for source in sources]
    while waiting:
        unfinished = []
        for position, run in enumerate(waiting, start=1):
            share = max(0.0, end - clock()) / (len(waiting) - position + 1)
            # The last in a round gets all the time there is, so another turn would have none.
            if run.turn(share) and position < len(waiting):
                unfinished.append(run)
            else:
                run.finish()
        waiting = unfinished
    return [run.source.name for run in runs if run.error]


class _Run:
    """One source's progress through a run, which can take several turns."""

    def __init__(self, source: Source, store, now: datetime, clock):
        self.source, self.store, self.now, self.clock = source, store, now, clock
        self.started: datetime | None = None
        self.waiting: list[Item] | None = None  # items not tried yet, or None before the source is listed
        self.planned = self.ok = self.failed = self.rows = 0
        self.cut: OutOfTime | None = None  # set when the last turn ended in the middle of something
        self.error: str | None = None

    def turn(self, seconds: float) -> bool:
        """Work for up to this long. Returns whether there is more to do."""
        end = self.clock() + seconds
        self.started = self.started or datetime.now(UTC)
        self.cut = None
        try:
            # Listing happens in the pool too, because that is where requests know the deadline.
            with ThreadPoolExecutor(self.source.workers, initializer=deadline.set, initargs=(end,)) as pool:
                if self.waiting is None:
                    plan = pool.submit(self.source.plan, self.store.seen(self.source.name), self.now).result()
                    self.waiting, self.planned = plan.items, len(plan.items)
                    if plan.gone:
                        self.store.forget(self.source.name, plan.gone)
                while self.waiting and not self.cut and self.clock() < end:
                    self._chunk(pool)
        except OutOfTime as problem:
            self.cut = problem
        except Exception as problem:
            self.error, self.waiting = self.error or _describe(problem), []
        return self.waiting is None or bool(self.waiting)

    def finish(self) -> None:
        if self.cut and not self.ok:  # or a provider too slow to finish anything would look healthy
            self.error = self.error or _describe(self.cut)
        name, left = self.source.name, self.planned - self.ok
        self.store.log_run(name, self.started, datetime.now(UTC), self.ok, self.failed, left, self.rows, self.error)
        print(f"{name}: {self.ok} stored, {self.rows} rows changed, {self.failed} failed, {left} left"
              + (f" ({self.error})" if self.error else ""), flush=True)

    def _chunk(self, pool: ThreadPoolExecutor) -> None:
        chunk, later = self.waiting[:CHUNK], self.waiting[CHUNK:]
        done, partial, untried, problems = [], [], [], []
        for item, result in zip(chunk, pool.map(self._attempt, chunk)):
            if isinstance(result, OutOfTime):
                self.cut = result
                untried.append(item)
            elif isinstance(result, Exception):
                self.error = self.error or f"{item.key}: {_describe(result)}"
                problems.append(result)
                if isinstance(result, Incomplete) and result.batch:
                    # Not the real version, so that even a crash right after saving leaves the item outstanding.
                    partial.append((replace(item, version="incomplete"), result.batch))
            elif result is not None:
                done.append((item, result))
        if done or partial:
            self.rows += self.store.save(self.source.name, done + partial)
        if partial:
            self.store.forget(self.source.name, [item.key for item, _ in partial])
        self.ok, self.failed = self.ok + len(done), self.failed + len(problems)
        down = problems and len(problems) + len(untried) == len(chunk) and all(map(_is_outage, problems))
        # Unreadable items say nothing about the ones behind them, but there is no point in asking a dead provider.
        self.waiting = [] if down else untried + later

    def _attempt(self, item: Item) -> Batch | Exception | None:
        """None means nothing is published yet, so the item stays outstanding."""
        try:
            return self.source.fetch(item) or None
        except NotPublished:
            return None
        except Exception as problem:
            return problem


def _is_outage(problem: Exception) -> bool:
    """Whether the provider failed to answer, rather than answered with something unusable."""
    if isinstance(problem, requests.HTTPError):
        return problem.response is not None and problem.response.status_code in TEMPORARY
    return isinstance(problem, OSError)  # the base of every connection error and timeout


def _describe(problem: Exception) -> str:
    return f"{type(problem).__name__}: {problem}"[:300]
