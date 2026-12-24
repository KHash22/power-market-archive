"""The store against a real Postgres: TEST_DATABASE_URL if set, otherwise a throwaway cluster."""

import os
import secrets
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from conftest import utc
from psycopg import errors
from psycopg.conninfo import make_conninfo

from power_archive import health
from power_archive.model import Auction, Batch, Fuel, Item, Price, Series
from power_archive.registry import all_sources, reserve_nodes
from power_archive.store import CoverageRow, Store

MIGRATIONS = sorted((Path(__file__).parents[1] / "migrations").glob("*.sql"))
TABLES = "series, prices, fuel_availability, capacity_auctions, fetched_items, fetch_runs"
VIEWS = "price_history, fuel_history"


@pytest.fixture(scope="session")
def server(tmp_path_factory):
    """Connection string for an admin login on a server the tests may use."""
    if url := os.environ.get("TEST_DATABASE_URL"):
        yield url
        return
    installed = sorted(Path("/usr/lib/postgresql").glob("*/bin/pg_ctl"),
                       key=lambda path: [int(n) for n in path.parts[-3].split(".")])
    if not installed:
        pytest.skip("needs TEST_DATABASE_URL or Postgres server binaries in /usr/lib/postgresql")
    pg_ctl = installed[-1]
    home = tmp_path_factory.mktemp("pg")
    data = home / "data"
    subprocess.run([pg_ctl.with_name("initdb"), "-D", data, "-U", "postgres", "-A", "trust", "-E", "UTF8",
                    "--no-locale", "--no-sync"], check=True, stdout=subprocess.DEVNULL)
    try:
        subprocess.run([pg_ctl, "-D", data, "-l", home / "log", "-w", "start",
                        "-o", f"-c listen_addresses='' -c unix_socket_directories='{home}' -c fsync=off"],
                       check=True, stdout=subprocess.DEVNULL)
        yield make_conninfo(host=str(home), port=5432, user="postgres", dbname="postgres")
    finally:
        # -D names our own data folder, so no other server can be stopped by this.
        subprocess.run([pg_ctl, "-D", data, "-m", "immediate", "-w", "stop"], stdout=subprocess.DEVNULL)


@pytest.fixture(scope="session")
def dsn(server):
    """Connection strings for a new database with the migrations applied, as admin and as fetcher."""
    name, password = f"store_test_{secrets.token_hex(4)}", secrets.token_hex(16)
    admin = make_conninfo(server, dbname=name)
    created = []
    with psycopg.connect(server, autocommit=True) as root:
        root.execute(f"create database {name}")
        try:
            for role in ("anon", "authenticated"):
                if not root.execute("select 1 from pg_roles where rolname = %s", [role]).fetchone():
                    root.execute(f"create role {role}")
                    created.append(role)
            with psycopg.connect(admin, autocommit=True) as conn:
                # Supabase gives its API roles every new table, so the migration has to take that back.
                conn.execute("grant usage on schema public to anon, authenticated")
                conn.execute("alter default privileges in schema public grant all on tables to anon, authenticated")
                for migration in MIGRATIONS:
                    conn.execute(migration.read_text())
                created.append("fetcher")
                conn.execute(f"alter role fetcher password '{password}'")
                # Not UTC, so the store has to ask for UTC itself.
                conn.execute("alter role fetcher set timezone = 'America/Toronto'")
            yield SimpleNamespace(admin=admin, fetcher=make_conninfo(admin, user="fetcher", password=password))
        finally:
            root.execute(f"drop database {name} with (force)")
            for role in created:
                root.execute(f"drop role {role}")


@pytest.fixture
def db(dsn):
    """Admin connection to the emptied test database."""
    with psycopg.connect(dsn.admin, autocommit=True) as conn:
        conn.execute(f"truncate {TABLES} restart identity")
        yield conn


@pytest.fixture
def store(dsn, db):
    with Store.connect(dsn.fetcher) as store:
        yield store


# --- Connection

def test_connection_settings_suit_a_session_pooler(store):
    conn = store._conn
    assert conn.autocommit and conn.prepare_threshold is None
    assert conn.info.get_parameters()["connect_timeout"] == "15"
    assert conn.execute("show timezone").fetchone() == ("UTC",)
    assert conn.execute("select current_user").fetchone() == ("fetcher",)


def test_leaving_the_context_closes_the_connection(dsn, db):
    with Store.connect(dsn.fetcher) as store:
        assert not store._conn.closed
    assert store._conn.closed


# --- Saving

T0 = utc(2026, 10, 1)
ENERGY = Series("ON", "real_time", "ONTARIO", "CAD", "CAD/MWh", 5, "ieso")
TORONTO = Series("ON", "real_time", "TORONTO", "CAD", "CAD/MWh", 5, "ieso")
AUCTION = Auction("ON", "2027", "TORONTO", "summer", utc(2027, 5, 1).date(), utc(2027, 10, 31).date(),
                  D("645.01"), "CAD", "CAD/MW-day", D("100.5"))


def price(value, starts_at=T0, series=ENERGY, loss=None, congestion=None):
    return Price(series, starts_at, D(value), loss, congestion)


def done(*rows, key="file", version="v1"):
    """One fetched item and what was in it."""
    kinds = {kind: [row for row in rows if isinstance(row, kind)] for kind in (Price, Fuel, Auction)}
    return Item(key, version), Batch(kinds[Price], kinds[Fuel], kinds[Auction])


def test_rows_and_their_item_are_stored(store, db):
    gas = Fuel("ON", "gas", T0, 1500.5, 9000)
    rows = [price("29.49", loss=D("-0.09"), congestion=D("0.00")), gas, AUCTION]
    assert store.save("ieso", [done(*rows)]) == 3
    assert db.execute("""select market, product, location, starts_at, price, loss, congestion,
                                currency, unit, minutes, source from price_history""").fetchall() == [
        ("ON", "real_time", "ONTARIO", T0, D("29.49"), D("-0.09"), D("0.00"), "CAD", "CAD/MWh", 5, "ieso")]
    assert db.execute("select market, fuel, starts_at, output_mw, available_mw from fuel_availability").fetchall() == [
        ("ON", "gas", T0, 1500.5, 9000)]
    assert db.execute("""select market, auction, zone, season, starts_on, ends_on, price, currency, unit, cleared_mw
                         from capacity_auctions""").fetchall() == [
        tuple(getattr(AUCTION, name) for name in AUCTION.__dataclass_fields__)]
    assert db.execute("select source, item, version from fetched_items").fetchall() == [("ieso", "file", "v1")]


@pytest.mark.parametrize("view", ["price_history", "fuel_history"])
def test_views_show_utc_whatever_zone_the_reader_uses(store, db, view):
    # On 1 November 2026 Toronto has 01:00 twice, at 05:00 and 06:00 UTC.
    moments = [utc(2026, 7, 1, 13), utc(2026, 11, 1, 5), utc(2026, 11, 1, 6)]
    store.save("ieso", [done(*(row for at in moments for row in (price("1", at), Fuel("ON", "gas", at, 1))))])
    with db.transaction(force_rollback=True):
        db.execute("set local time zone 'America/Toronto'")
        shown = db.execute(f"select starts_at_utc::text from {view} order by starts_at").fetchall()
    assert shown == [("2026-07-01 13:00:00",), ("2026-11-01 05:00:00",), ("2026-11-01 06:00:00",)]


def test_an_item_with_no_rows_is_still_recorded(store):
    assert store.save("ieso", [done(key="empty")]) == 0
    assert store.save("ieso", []) == 0
    assert store.seen("ieso") == {"empty": "v1"}


def test_seen_and_forget_only_touch_their_own_source(store):
    store.save("a", [done(key="1", version="x"), done(key="2", version="y"), done(key="3", version="z")])
    store.save("b", [done(key="1", version="other")])
    assert store.seen("a") == {"1": "x", "2": "y", "3": "z"}
    store.forget("a", ["1", "3", "never seen"])
    store.forget("a", [])
    assert store.seen("a") == {"2": "y"}
    assert store.seen("b") == {"1": "other"}
    assert store.seen("c") == {}


def test_a_new_version_replaces_the_recorded_one(store):
    store.save("a", [done(version="v1")])
    store.save("a", [done(version="v2")])
    assert store.seen("a") == {"file": "v2"}


def test_saving_the_same_rows_again_changes_nothing(store):
    # 150.1 is not exact in the database's 4-byte floats, so this also checks how the values are compared.
    rows = [price("29.49", loss=D("-0.09")), Fuel("ON", "gas", T0, 150.1), AUCTION]
    assert store.save("ieso", [done(*rows)]) == 3
    assert store.save("ieso", [done(*rows)]) == 0


@pytest.mark.parametrize("change", [dict(value="30"), dict(value="29.49", loss=D("1")),
                                    dict(value="29.49", congestion=D("0"))])
def test_only_the_changed_price_is_updated(store, db, change):
    later = price("5", T0 + timedelta(minutes=5))
    store.save("ieso", [done(price("29.49"), later)])
    revised = price(**change)
    assert store.save("ieso", [done(revised, later, version="v2")]) == 1
    assert db.execute("select price, loss, congestion from prices order by starts_at").fetchall() == [
        (revised.price, revised.loss, revised.congestion), (D("5"), None, None)]


def test_the_last_of_two_rows_for_the_same_key_wins(store, db):
    first = done(price("1"), price("2"), AUCTION, version="v1")
    second = done(price("3"), Auction(**{**AUCTION.__dict__, "price": D("7")}), version="v2")
    assert store.save("ieso", [first, second]) == 2
    assert db.execute("select price from prices").fetchall() == [(D("3"),)]
    assert db.execute("select price from capacity_auctions").fetchall() == [(D("7"),)]
    assert store.seen("ieso") == {"file": "v2"}


def test_output_and_available_capacity_merge_across_saves(store, db):
    read = "select output_mw, available_mw from fuel_availability"
    store.save("output", [done(Fuel("GB", "ccgt", T0, output_mw=100))])
    assert store.save("forecast", [done(Fuel("GB", "ccgt", T0, available_mw=900))]) == 1
    assert db.execute(read).fetchall() == [(100, 900)]
    assert store.save("output", [done(Fuel("GB", "ccgt", T0, output_mw=100))]) == 0
    assert store.save("output", [done(Fuel("GB", "ccgt", T0, output_mw=0))]) == 1
    assert db.execute(read).fetchall() == [(0, 900)]


def test_output_and_available_capacity_merge_within_a_save(store, db):
    # Feeds mix whole and decimal numbers.
    rows = [Fuel("GB", "ccgt", T0, output_mw=100), Fuel("GB", "ccgt", T0, available_mw=900.5),
            Fuel("GB", "ccgt", T0, output_mw=101), Fuel("GB", "wind", T0, output_mw=7.5)]
    assert store.save("elexon", [done(*rows)]) == 2
    assert db.execute("select fuel, output_mw, available_mw from fuel_availability order by fuel").fetchall() == [
        ("ccgt", 101, 900.5), ("wind", 7.5, None)]


@pytest.mark.parametrize("bad", [
    pytest.param(done(price("2"), Auction(**{**AUCTION.__dict__, "price": None}), key="bad"), id="a row is refused"),
    pytest.param(done(price("2"), AUCTION, key="bad", version=None), id="the item is refused")])
def test_a_failed_save_leaves_nothing_behind(store, db, bad):
    good = done(price("1"), key="good")
    with pytest.raises(errors.NotNullViolation):
        store.save("ieso", [good, bad])
    for table in ("series", "prices", "capacity_auctions", "fetched_items"):
        assert db.execute(f"select count(*) from {table}").fetchone() == (0,), table
    # The connection and the remembered series ids must still be good.
    assert store.save("ieso", [good]) == 1


# --- Series

def test_series_are_separate_by_market_product_location_and_minutes(store, db):
    others = [Series(**{**ENERGY.__dict__, **change}) for change in (
        {"market": "GB"}, {"product": "day_ahead"}, {"location": "WEST"}, {"minutes": 60})]
    assert store.save("ieso", [done(*(price("1", series=s) for s in [ENERGY, *others]))]) == 5
    assert db.execute("select count(*) from price_history").fetchone() == (5,)


def test_a_later_run_reuses_series_without_using_up_ids(dsn, db):
    # Ids stop at 32,767, so an hourly job can't afford to spend some on every run.
    for hour in range(3):
        with Store.connect(dsn.fetcher) as store:
            store.save("ieso", [done(price("1", T0 + timedelta(hours=hour)))])
    with Store.connect(dsn.fetcher) as store:
        store.save("ieso", [done(price("1", series=TORONTO))])
    assert db.execute("select id, location from series order by id").fetchall() == [(1, "ONTARIO"), (2, "TORONTO")]


@pytest.mark.parametrize("change", [{"unit": "CAD/MW"}, {"currency": "USD"}])
def test_a_series_cannot_change_unit_or_currency(store, dsn, db, change):
    changed = Series(**{**ENERGY.__dict__, **change})
    with pytest.raises(ValueError, match="ONTARIO"):
        store.save("ieso", [done(price("1"), price("2", T0 + timedelta(hours=1), changed))])
    store.save("ieso", [done(price("1"))])
    with Store.connect(dsn.fetcher) as fresh:
        for user in (store, fresh):
            with pytest.raises(ValueError, match="ONTARIO"):
                user.save("ieso", [done(price("2", series=changed), key="changed")])
    assert db.execute("select price, currency, unit from price_history").fetchall() == [(D("1"), "CAD", "CAD/MWh")]
    assert store.seen("ieso") == {"file": "v1"}


# --- Two processes at once

@pytest.fixture
def background():
    with ThreadPoolExecutor(1) as pool:
        yield pool.submit


@pytest.fixture
def other(dsn, db, background):
    """A second process: a plain fetcher connection, used to hold a transaction open.

    It needs `background` so that it closes first. A save still waiting on its locks would never finish."""
    with psycopg.connect(dsn.fetcher) as conn:
        yield conn


def wait_until_blocked(db):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if db.execute("""select 1 from pg_stat_activity where datname = current_database()
                         and usename = 'fetcher' and wait_event_type = 'Lock'""").fetchone():
            return
        time.sleep(0.01)
    pytest.fail("the save never had to wait for the other process")


def insert_series(conn, series):
    return conn.execute("""insert into series (market, product, location, minutes, currency, unit, source)
                           values (%s, %s, %s, %s, %s, %s, %s) returning id""",
                        [series.market, series.product, series.location, series.minutes, series.currency,
                         series.unit, series.source]).fetchone()[0]


@pytest.mark.parametrize("finish", ["commit", "rollback"])
def test_two_processes_can_create_the_same_series(store, db, other, background, finish):
    insert_series(other, ENERGY)
    saving = background(store.save, "ieso", [done(price("1"))])
    wait_until_blocked(db)
    getattr(other, finish)()
    assert saving.result(10) == 1
    assert db.execute("select location, price from price_history").fetchall() == [("ONTARIO", D("1"))]
    assert db.execute("select count(*) from series").fetchone() == (1,)


def test_a_series_created_meanwhile_in_another_unit_is_refused(store, db, other, background):
    insert_series(other, Series(**{**ENERGY.__dict__, "unit": "CAD/MW"}))
    saving = background(store.save, "ieso", [done(price("1"))])
    wait_until_blocked(db)
    other.commit()
    with pytest.raises(ValueError, match="ONTARIO"):
        saving.result(10)


def test_new_series_are_created_in_a_fixed_order(store, db, other, background):
    # Two processes creating the same series in opposite orders would block each other for good.
    names = [f"NODE{n}" for n in range(20)]
    series = [Series(**{**ENERGY.__dict__, "location": name}) for name in names]
    by_key = sorted(series, key=lambda s: s.location)
    insert_series(other, by_key[0])
    saving = background(store.save, "ieso", [done(*(price("1", series=s) for s in reversed(series)))])
    wait_until_blocked(db)
    for s in by_key[1:]:
        insert_series(other, s)
    other.commit()
    assert saving.result(10) == 20


def test_rows_are_written_in_a_fixed_order(store, db, other, background):
    times = [T0 + timedelta(minutes=5 * n) for n in range(3)]
    store.save("ieso", [done(*(price("1", at) for at in times))])
    update = "update prices set price = 2 where starts_at = %s"
    other.execute(update, [times[0]])
    saving = background(store.save, "ieso", [done(*(price("3", at) for at in reversed(times)))])
    wait_until_blocked(db)
    other.execute(update, [times[2]])
    other.commit()
    assert saving.result(10) == 3


# --- Runs, freshness and coverage

def log(store, finished_at, source="ieso", ok=1, failed=0, error=None):
    store.log_run(source, finished_at - timedelta(minutes=2), finished_at, ok, failed, 5, 120, error)


def test_a_run_is_logged(store, db):
    store.log_run("ieso", T0, T0 + timedelta(minutes=2), 3, 1, 5, 120, "timed out")
    assert db.execute("""select source, started_at, finished_at, items_ok, items_failed, items_left, rows_written, error
                         from fetch_runs""").fetchall() == [
        ("ieso", T0, T0 + timedelta(minutes=2), 3, 1, 5, 120, "timed out")]


def test_logging_a_run_drops_that_sources_runs_older_than_90_days(store, db):
    now = datetime.now(UTC)
    log(store, now - timedelta(days=91))
    log(store, now - timedelta(days=89))
    log(store, now - timedelta(days=91), source="elexon")
    log(store, now)
    assert db.execute("select source, finished_at from fetch_runs order by source, finished_at").fetchall() == [
        ("elexon", now - timedelta(days=91)), ("ieso", now - timedelta(days=89)), ("ieso", now)]


def test_last_success_ignores_runs_with_an_error_or_a_failed_item(store):
    assert store.last_success("ieso") is None
    log(store, T0)
    log(store, T0 + timedelta(hours=1))
    log(store, T0 + timedelta(hours=2), failed=1)
    log(store, T0 + timedelta(hours=3), error="listing failed")
    log(store, T0 + timedelta(hours=4), source="elexon")
    latest = store.last_success("ieso")
    assert latest == T0 + timedelta(hours=1) and latest.tzinfo is UTC


def test_last_error_is_the_most_recent_one_even_after_a_good_run(store):
    assert store.last_error("ieso") is None
    log(store, T0 + timedelta(hours=2), error="newer")
    log(store, T0, error="older")
    log(store, T0 + timedelta(hours=3))
    log(store, T0 + timedelta(hours=4), source="elexon", error="someone else's")
    assert store.last_error("ieso") == "newer"


def test_the_first_run_counts_even_if_it_failed(store):
    assert store.first_run("ieso") is None
    log(store, T0 + timedelta(hours=1))
    log(store, T0, error="listing failed")
    log(store, T0 - timedelta(hours=1), source="elexon")
    first = store.first_run("ieso")
    assert first == T0 - timedelta(minutes=2) and first.tzinfo is UTC


def at(hour, **change):
    return price("1", T0 + timedelta(hours=hour), Series(**{**ENERGY.__dict__, **change}))


def test_stalest_price_is_for_one_market_and_product_pattern(store):
    assert store.stalest_price("ON", "%") is None
    store.save("ieso", [done(
        at(0, product="real_time"), at(1, product="real_time"), at(4, product="real_time_reserve_10s"),
        at(5, product="day_ahead"), at(6, product="real_time", market="GB"))])
    energy = store.stalest_price("ON", "real_time")
    assert energy == T0 + timedelta(hours=1) and energy.tzinfo is UTC
    assert store.stalest_price("ON", "real_time_reserve%") == T0 + timedelta(hours=4)
    assert store.stalest_price("ON", "real_time_reserve") is None
    assert store.stalest_price("DE", "%") is None


def test_stalest_price_follows_the_product_or_location_furthest_behind(store):
    reserve = [at(hour, product=f"real_time_reserve_{product}", location=node)
               for product, node, hour in (("10s", "A", 9), ("30r", "A", 8), ("10s", "B", 7), ("30r", "B", 3))]
    store.save("ieso", [done(*reserve, at(1, product="reserve_stor"))])
    assert store.stalest_price("ON", "real_time_reserve%") == T0 + timedelta(hours=3)
    assert store.stalest_price("ON", ("real_time_reserve_10%", "nothing%")) == T0 + timedelta(hours=7)
    # A node taken off the list stops for good, so only the chosen ones count.
    assert store.stalest_price("ON", "real_time_reserve%", only=("A",)) == T0 + timedelta(hours=8)
    assert store.stalest_price("ON", "real_time_reserve%", without=["B"]) == T0 + timedelta(hours=8)


def test_a_product_that_changed_resolution_is_not_behind(store):
    # Germany's hourly day-ahead series ended when the auction moved to quarter hours.
    store.save("smard", [done(at(1, product="day_ahead", minutes=60), at(5, product="day_ahead", minutes=15))])
    assert store.stalest_price("ON", "day_ahead") == T0 + timedelta(hours=5)


def test_stale_data_is_reported_for_its_own_source_and_no_other(store, db):
    now = datetime.now(UTC)
    old, new = now - timedelta(days=3), now - timedelta(hours=1)

    def series(market, products, *locations):
        return [Series(**{**ENERGY.__dict__, "market": market, "product": product, "location": location})
                for product in products.split() for location in locations]
    prices = {
        "ieso_rt_ontario": series("ON", "real_time", "ONTARIO"),
        "ieso_rt_zones": series("ON", "real_time", "TORONTO", "WEST"),
        "ieso_rt_reserve": series("ON", "real_time_reserve_10s real_time_reserve_30r", *reserve_nodes()),
        "ieso_da_ontario": series("ON", "day_ahead", "ONTARIO"),
        "ieso_da_zones": series("ON", "day_ahead", "TORONTO", "WEST"),
        "ieso_da_reserve": series("ON", "day_ahead_reserve_10s day_ahead_reserve_30r", *reserve_nodes()),
        "elexon_intraday": series("GB", "intraday_index", "GB"),
        "neso_day_ahead": series("GB", "day_ahead", "GB"),
        "neso_auctions": series("GB", "regulation_dch regulation_drl reserve_pbr reserve_nqr reserve_psr", "GB"),
        "neso_static_ffr": series("GB", "regulation_sffr", "GB"),
        "smard_day_ahead": series("DE", "day_ahead", "DE-LU"),
        "regelleistung_fcr": series("DE", "regulation_fcr", "DE"),
        "regelleistung_afrr": series("DE", "regulation_afrr_up_average regulation_afrr_down_marginal", "DE"),
        "regelleistung_mfrr": series("DE", "reserve_mfrr_up_average reserve_mfrr_down_marginal", "DE")}
    fuels = {"ieso_generators_daily": Fuel("ON", "gas", new, 1), "elexon_generation": Fuel("GB", "ccgt", new, 1),
             "smard_generation": Fuel("DE", "gas", new, 1),
             "elexon_availability": Fuel("GB", "ccgt", now + timedelta(days=1), available_mw=1)}
    # An auction that has ended, a reserve node that is no longer on the list, and Germany's last nuclear output.
    ended = [*series("GB", "reserve_stor", "GB"), *series("ON", "real_time_reserve_10s", "OLD-NODE")]
    store.save("setup", [done(Fuel("DE", "nuclear", old, 1))])
    current = [s for group in prices.values() for s in group]
    fresh = done(*(price("1", old, s) for s in [*ended, *current]), *(price("1", new, s) for s in current),
                 *fuels.values())

    sources = [source for source in all_sources(None) if source.watch]
    assert {source.name for source in sources} == {*prices, *fuels}
    for source in sources:
        store.log_run(source.name, now - timedelta(days=9), now, 1, 0, 0, 1, None)

    def reported():
        return [p.title.removeprefix("Data out of date: ") for p in health.check(store, sources, now)]
    store.save("setup", [fresh])
    assert reported() == []
    for name, group in prices.items():
        for s in group:
            db.execute("""delete from prices using series s where s.id = series_id and starts_at = %s
                          and (market, product, location) = (%s, %s, %s)""", [new, s.market, s.product, s.location])
            assert reported() == [name], s
            store.save("setup", [fresh])
    for name, fuel in fuels.items():
        db.execute("delete from fuel_availability where (market, starts_at) = (%s, %s)", [fuel.market, fuel.starts_at])
        assert reported() == [name]
        store.save("setup", [fresh])


def test_stalest_fuel_goes_by_output_not_a_forecast(store):
    # British capacity is forecast days ahead. Counting it would hide a stalled output feed.
    assert store.stalest_fuel("GB") is None
    store.save("elexon", [done(Fuel("GB", "ccgt", T0, 100), Fuel("GB", "wind", T0 + timedelta(hours=1), 5),
                               Fuel("GB", "wind", T0 + timedelta(hours=2), 5), Fuel("GB", "coal", T0 - timedelta(days=9), 5),
                               Fuel("GB", "ccgt", T0 + timedelta(days=2), available_mw=900),
                               Fuel("ON", "gas", T0 + timedelta(hours=7), 1))])
    assert store.stalest_fuel("GB") == T0 - timedelta(days=9)
    stalest = store.stalest_fuel("GB", without=["coal"])
    assert stalest == T0 and stalest.tzinfo is UTC
    assert store.stalest_fuel("GB", forecast=True) == T0 + timedelta(days=2)
    assert store.stalest_fuel("ON", forecast=True) is None


def test_size_is_the_whole_database(store, db):
    (size,) = db.execute("select pg_database_size(current_database())").fetchone()
    assert store.size_bytes() == pytest.approx(size, rel=0.05)


def test_coverage_has_a_row_per_price_series_and_fuel(store):
    assert store.coverage() == []
    hour = timedelta(hours=1)
    store.save("ieso", [done(price("1"), price("2", T0 + hour), price("3", T0 + 3 * hour), price("1", series=TORONTO),
                             Fuel("ON", "gas", T0, 1), Fuel("ON", "gas", T0 + hour, available_mw=1),
                             Fuel("DE", "gas", T0, 1), AUCTION)])
    rows = store.coverage()
    assert rows == [
        CoverageRow("DE", "fuel: gas", "", 60, T0, T0, 1),
        CoverageRow("ON", "fuel: gas", "", 60, T0, T0 + hour, 2),
        CoverageRow("ON", "real_time", "ONTARIO", 5, T0, T0 + 3 * hour, 3),
        CoverageRow("ON", "real_time", "TORONTO", 5, T0, T0, 1)]
    assert all(at.tzinfo is UTC for row in rows for at in (row.first, row.last))
    with pytest.raises(FrozenInstanceError):
        rows[0].rows = 0


# --- Access

def test_the_public_api_roles_are_refused_everywhere(db):
    names = [name for (name,) in db.execute(
        "select relname from pg_class where relnamespace = 'public'::regnamespace and relkind in ('r', 'v')")]
    assert sorted(names) == sorted([*TABLES.split(", "), *VIEWS.split(", ")])
    for role in ("anon", "authenticated"):
        for name in names:
            assert db.execute("select has_table_privilege(%s, %s, 'select, insert, update, delete, truncate')",
                              [role, name]).fetchone() == (False,), (role, name)
            with pytest.raises(errors.InsufficientPrivilege), db.transaction():
                db.execute(f"set local role {role}")
                db.execute(f"select * from {name}")


def test_row_level_security_hides_everything_even_if_access_is_granted(store, db):
    log(store, T0)
    store.save("ieso", [done(price("1"), Fuel("ON", "gas", T0, 1), AUCTION)])
    with db.transaction(force_rollback=True):
        db.execute(f"grant select on {TABLES}, {VIEWS} to anon")
        for role, visible in (("fetcher", 1), ("anon", 0)):
            db.execute(f"set local role {role}")
            for name in [*TABLES.split(", "), *VIEWS.split(", ")]:
                assert db.execute(f"select count(*) from {name}").fetchone() == (visible,), (role, name)
            db.execute("reset role")


@pytest.mark.parametrize("table", ["prices", "series", "fuel_availability", "capacity_auctions"])
def test_the_job_cannot_delete_market_data(other, table):
    with pytest.raises(errors.InsufficientPrivilege):
        other.execute(f"delete from {table}")
