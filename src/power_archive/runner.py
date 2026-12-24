"""Running sources: fetch what is planned, store it, and keep one failure from spreading."""

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .model import Batch, Item, NotPublished, Plan

CHUNK = 24  # items saved per transaction


@dataclass
class Source:
    name: str
    plan: Callable[[dict[str, str], datetime], Plan]
    fetch: Callable[[Item], Batch]
    workers: int = 1
    # Alert limits: PRD section 7.
    max_silence: timedelta = timedelta(hours=6)
    watch: tuple | None = None
    max_lag: timedelta | None = None


def run_source(source: Source, store, now: datetime, seconds: float, clock=time.monotonic) -> bool:
    """Fetch and store everything outstanding, up to a time limit. Returns False on any failure."""
    deadline = clock() + seconds
    started = datetime.now(UTC)
    ok = failed = rows = planned = 0
    error = None
    try:
        plan = source.plan(store.seen(source.name), now)
        planned = len(plan.items)
        if plan.gone:
            store.forget(source.name, plan.gone)
        with ThreadPoolExecutor(source.workers) as pool:
            for at in range(0, planned, CHUNK):
                if clock() > deadline:
                    break
                chunk = plan.items[at:at + CHUNK]
                done, bad = [], []
                for item, result in zip(chunk, pool.map(lambda i: _attempt(source, i), chunk)):
                    if isinstance(result, Exception):
                        bad.append(f"{item.key}: {_describe(result)}")
                    elif result is not None:
                        done.append((item, result))
                if done:
                    rows += store.save(source.name, done)
                ok, failed = ok + len(done), failed + len(bad)
                error = error or (bad[0] if bad else None)
                if len(bad) == len(chunk):
                    break  # the source looks down, so don't work through the whole backlog
    except Exception as problem:
        error = _describe(problem)
    store.log_run(source.name, started, datetime.now(UTC), ok, failed, planned - ok, rows, error)
    print(f"{source.name}: {ok} stored, {rows} rows changed, {failed} failed, {planned - ok} left"
          + (f" ({error})" if error else ""), flush=True)
    return error is None


def run_all(sources: list[Source], store, now: datetime, seconds: float, clock=time.monotonic) -> list[str]:
    """Run each source in turn. Unused time passes on, so one backlog can't starve the rest."""
    end, failing = clock() + seconds, []
    for position, source in enumerate(sources):
        share = max(0.0, end - clock()) / (len(sources) - position)
        if not run_source(source, store, now, share, clock):
            failing.append(source.name)
    return failing


def _attempt(source: Source, item: Item) -> Batch | Exception | None:
    """None means nothing is published yet, so the item stays outstanding."""
    try:
        return source.fetch(item) or None
    except NotPublished:
        return None
    except Exception as problem:
        return problem


def _describe(problem: Exception) -> str:
    return f"{type(problem).__name__}: {problem}"[:300]
