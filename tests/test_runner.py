from datetime import timedelta
from decimal import Decimal

import pytest
from conftest import utc

from power_archive.model import Batch, Item, NotPublished, Plan, Price, Series
from power_archive.runner import Source, run_all, run_source

NOW = utc(2026, 12, 24, 12)
SERIES = Series("ON", "real_time", "ONTARIO", "CAD", "CAD/MWh", 5, "IESO")


class MemoryStore:
    """Keeps what was saved. Real database behaviour is covered in test_store."""

    def __init__(self, seen=None):
        self.items, self.saves, self.runs, self.forgotten = dict(seen or {}), [], [], []

    def seen(self, source):
        return dict(self.items)

    def save(self, source, done):
        self.saves.append([item.key for item, _ in done])
        self.items.update({item.key: item.version for item, _ in done})
        return sum(len(batch) for _, batch in done)

    def forget(self, source, keys):
        self.forgotten += keys

    def log_run(self, source, started_at, finished_at, ok, failed, left, rows, error):
        self.runs.append((source, ok, failed, left, rows, error))


def one_row(item):
    return Batch(prices=[Price(SERIES, NOW, Decimal(1))])


def source(keys, fetch=one_row, name="s", gone=()):
    def plan(seen, now):
        return Plan([Item(k, "v1") for k in keys if seen.get(k) != "v1"], list(gone))
    return Source(name=name, plan=plan, fetch=fetch, workers=2)


def test_everything_planned_is_fetched_saved_and_logged():
    store = MemoryStore()
    run_source(source(["a", "b", "c"], gone=["old"]), store, NOW, seconds=60)
    assert set(store.items) == {"a", "b", "c"} and store.forgotten == ["old"]
    assert store.runs == [("s", 3, 0, 0, 3, None)]


def test_a_second_run_has_nothing_to_do():
    store = MemoryStore()
    for _ in range(2):
        run_source(source(["a"]), store, NOW, seconds=60)
    assert store.saves == [["a"]] and store.runs[-1] == ("s", 0, 0, 0, 0, None)


def test_one_bad_item_does_not_lose_the_others():
    def fetch(item):
        if item.key == "b":
            raise ValueError("bad file")
        return one_row(item)
    store = MemoryStore()
    run_source(source(["a", "b", "c"], fetch), store, NOW, seconds=60)
    assert set(store.items) == {"a", "c"}
    assert store.runs == [("s", 2, 1, 1, 2, "b: ValueError: bad file")]


@pytest.mark.parametrize("empty", [NotPublished("not yet"), Batch()])
def test_nothing_published_yet_is_retried_later_and_is_not_a_failure(empty):
    def fetch(item):
        if isinstance(empty, Exception):
            raise empty
        return empty
    store = MemoryStore()
    run_source(source(["a"], fetch), store, NOW, seconds=60)
    assert store.items == {} and store.runs == [("s", 0, 0, 1, 0, None)]


def test_a_source_that_is_down_is_given_up_on():
    calls = []

    def fetch(item):
        calls.append(item.key)
        raise OSError("down")
    store = MemoryStore()
    run_source(source([str(n) for n in range(500)], fetch), store, NOW, seconds=60)
    assert len(calls) < 60
    assert store.runs[0][3] == 500


def test_the_time_limit_leaves_the_rest_for_the_next_run():
    ticks = iter(range(0, 10_000, 40))
    store = MemoryStore()
    run_source(source([str(n) for n in range(200)]), store, NOW, seconds=60, clock=lambda: next(ticks))
    (_, ok, failed, left, _, error), = store.runs
    assert 0 < ok < 200 and ok + left == 200 and (failed, error) == (0, None)


def test_a_failing_listing_is_logged_and_other_sources_still_run():
    def broken(seen, now):
        raise OSError("listing unavailable")
    store = MemoryStore()
    bad = Source(name="bad", plan=broken, fetch=one_row)
    assert run_all([bad, source(["a"], name="good")], store, NOW, seconds=60) == ["bad"]
    assert store.runs[0][0] == "bad" and "listing unavailable" in store.runs[0][5]
    assert store.runs[1][:2] == ("good", 1)
