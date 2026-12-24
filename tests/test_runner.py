import socket
import time
from decimal import Decimal

import pytest
import requests
from conftest import utc

from power_archive import http as client
from power_archive.http import Http, OutOfTime, deadline
from power_archive.model import Batch, Incomplete, Item, NotPublished, Plan, Price, Series, Source
from power_archive.runner import CHUNK, run_all, run_source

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
        for key in keys:
            self.items.pop(key, None)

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


def http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(str(status), response=response)


@pytest.mark.parametrize("problem", [
    OSError("down"), requests.ConnectionError("refused"), requests.Timeout("silence"), http_error(503)])
def test_a_source_that_is_down_is_given_up_on(problem):
    calls = []

    def fetch(item):
        calls.append(item.key)
        raise problem
    store = MemoryStore()
    run_source(source([str(n) for n in range(500)], fetch), store, NOW, seconds=60)
    assert len(calls) < 60
    assert store.runs[0][3] == 500 and store.runs[0][5]


@pytest.mark.parametrize("problem", [ValueError("unreadable"), http_error(404)])
def test_bad_items_at_the_front_do_not_block_those_behind(problem):
    keys = [f"{n:03}" for n in range(3 * CHUNK)]

    def fetch(item):
        if int(item.key) < 2 * CHUNK:
            raise problem
        return one_row(item)
    store = MemoryStore()
    assert not run_source(source(keys, fetch), store, NOW, seconds=60)
    assert set(store.items) == set(keys[2 * CHUNK:])
    (_, ok, failed, left, rows, error), = store.runs
    assert (ok, failed, left, rows) == (CHUNK, 2 * CHUNK, 2 * CHUNK, CHUNK) and error.startswith("000: ")


def test_a_partly_readable_item_is_stored_but_stays_outstanding():
    def fetch(item):
        if item.key == "b":
            raise Incomplete("node X is missing", one_row(item))
        return one_row(item)
    store = MemoryStore({"b": "v0"})
    for _ in range(2):
        assert not run_source(source(["a", "b"], fetch), store, NOW, seconds=60)
        assert "b" not in store.items
    assert store.saves == [["a", "b"], ["b"]]
    assert store.runs[0] == ("s", 1, 1, 1, 2, "b: Incomplete: node X is missing")


def test_a_partly_readable_item_is_never_recorded_under_its_real_version():
    # The rows and the record are written together, so a crash before the record is dropped must not look like success.
    class Crashes(MemoryStore):
        def forget(self, source, keys):
            raise RuntimeError("connection lost")

    def fetch(item):
        raise Incomplete("node X is missing", one_row(item))
    store = Crashes()
    run_source(source(["a"], fetch), store, NOW, seconds=60)
    assert store.items["a"] != "v1"


def test_the_time_limit_leaves_the_rest_for_the_next_run():
    ticks = iter(range(0, 10_000, 40))
    store = MemoryStore()
    run_source(source([str(n) for n in range(200)]), store, NOW, seconds=60, clock=lambda: next(ticks))
    (_, ok, failed, left, _, error), = store.runs
    assert 0 < ok < 200 and ok + left == 200 and (failed, error) == (0, None)


class Clock:
    """Time that passes only when a source works."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def fetch(self, item):
        self.now += 1
        return one_row(item)


def slow_source(clock, name, count):
    made = source([f"{name}{n}" for n in range(count)], clock.fetch, name)
    made.workers = 1  # so that each item takes one second of the clock
    return made


def test_time_left_over_goes_back_to_a_backlog():
    clock, store = Clock(), MemoryStore()
    sources = [slow_source(clock, "big", 500), slow_source(clock, "small", 3), slow_source(clock, "idle", 0),
               slow_source(clock, "medium", 200)]
    assert run_all(sources, store, NOW, 1000, clock) == []
    assert sorted(store.runs) == [("big", 500, 0, 0, 500, None), ("idle", 0, 0, 0, 0, None),
                                  ("medium", 200, 0, 0, 200, None), ("small", 3, 0, 0, 3, None)]


def test_going_round_stops_when_the_time_is_up():
    clock, store = Clock(), MemoryStore()
    assert run_all([slow_source(clock, name, 1000) for name in "abc"], store, NOW, 600, clock) == []
    assert 600 <= clock.now < 600 + 3 * CHUNK
    assert sorted(run[0] for run in store.runs) == ["a", "b", "c"]
    assert all(ok > 200 - CHUNK and ok + left == 1000 and rows == ok for _, ok, _, left, rows, _ in store.runs)


def test_work_cut_short_by_the_clock_is_finished_in_a_later_turn():
    tries = []

    def fetch(item):
        tries.append(item.key)
        if len(tries) == 1:
            raise OutOfTime("no time left")
        return one_row(item)
    store = MemoryStore()
    assert run_all([source(["a"], fetch, "one"), source(["z"], name="two")], store, NOW, 60) == []
    assert set(store.items) == {"a", "z"} and len(tries) == 2
    assert sorted(store.runs) == [("one", 1, 0, 0, 1, None), ("two", 1, 0, 0, 1, None)]


@pytest.mark.parametrize("listed", [True, False])
def test_a_source_too_slow_to_finish_anything_is_not_a_success(listed):
    # Otherwise a provider that only trickles would look healthy, and no alert would open.
    def slow(*args):
        raise OutOfTime("no time left")
    store = MemoryStore()
    bad = source(["a"], slow) if listed else Source("s", slow, one_row)
    assert not run_source(bad, store, NOW, seconds=60)
    assert "no time left" in store.runs[0][5]


def test_no_source_that_finishes_nothing_is_a_success_however_many_turns_it_gets():
    # A later turn that starts with no time left must not hide that the earlier ones were cut short.
    clock, store = Clock(), MemoryStore()

    def slow(item):
        clock.now += 30
        raise OutOfTime("no time left")
    sources = [source(["a", "b"], slow, name) for name in "xyz"]
    for made in sources:
        made.workers = 1
    assert run_all(sources, store, NOW, 100, clock) == ["x", "y", "z"]
    assert all("no time left" in run[5] for run in store.runs)


def test_a_listing_that_uses_up_all_the_time_is_not_a_success():
    clock, store = Clock(), MemoryStore()

    def plan(seen, now):
        clock.now += 90
        return Plan([Item("a", "v1")])
    assert not run_source(Source("s", plan, one_row), store, NOW, 60, clock)
    assert store.runs[0][1:4] == (0, 0, 1) and "no time left" in store.runs[0][5]


def test_one_file_that_never_arrives_does_not_block_those_behind_it():
    clock, store = Clock(), MemoryStore()

    def fetch(item):
        if item.key == "a":
            clock.now += 50
            raise requests.ConnectionError("read timed out")
        if clock.now < 60:
            raise OutOfTime("no time left")
        return one_row(item)
    stuck = source(["a", "b", "c"], fetch, "stuck")
    stuck.workers = 1

    def idle(seen, now):
        clock.now += 20
        return Plan([])
    assert run_all([stuck, Source("other", idle, one_row)], store, NOW, 100, clock) == ["stuck"]
    assert set(store.items) == {"b", "c"}


def test_the_deadline_reaches_listing_and_downloading():
    limits = []

    def plan(seen, now):
        limits.append(deadline.get())
        return Plan([Item("a", "v1")])

    def fetch(item):
        limits.append(deadline.get())
        return one_row(item)
    began = time.monotonic()
    run_source(Source("s", plan, fetch), MemoryStore(), NOW, seconds=60)
    assert len(limits) == 2 and all(began + 60 <= limit < began + 61 for limit in limits)


@pytest.fixture
def silent_provider(monkeypatch):
    """The address of a server that takes connections and never answers."""
    monkeypatch.setattr(client, "TIMEOUT", (0.3, 0.3))
    with socket.create_server(("127.0.0.1", 0), backlog=100) as server:
        yield f"http://127.0.0.1:{server.getsockname()[1]}/"


@pytest.mark.parametrize("silent_when", ["listing", "downloading"])
def test_a_silent_provider_leaves_time_for_the_others(silent_provider, silent_when):
    http = Http(backoff=0.01)

    def silent(name):
        def ask(*args):
            return http.get(silent_provider)
        if silent_when == "listing":
            return Source(name, ask, one_row, workers=4)
        return source([f"{name}{n}" for n in range(200)], ask, name)

    store, began = MemoryStore(), time.monotonic()
    names = [f"silent{n}" for n in range(8)]
    # A share is 0.5 s, less than the four attempts of 0.3 s that a request may take.
    failing = run_all([*map(silent, names), source(["a"], name="good")], store, NOW, seconds=4.5)
    # Two sources may each use their share and one timeout. By then the provider is known to be down.
    assert time.monotonic() - began < 3
    runs = {run[0]: run for run in store.runs}
    assert failing == names and all(runs[name][5] for name in names)
    assert runs["good"] == ("good", 1, 0, 0, 1, None)


def test_a_failing_listing_is_logged_and_other_sources_still_run():
    def broken(seen, now):
        raise OSError("listing unavailable")
    store = MemoryStore()
    bad = Source(name="bad", plan=broken, fetch=one_row)
    assert run_all([bad, source(["a"], name="good")], store, NOW, seconds=60) == ["bad"]
    assert store.runs[0][0] == "bad" and "listing unavailable" in store.runs[0][5]
    assert store.runs[1][:2] == ("good", 1)
