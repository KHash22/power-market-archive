"""Everything that reads or writes the database."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

import psycopg
from psycopg.rows import class_row, namedtuple_row

from power_archive.model import Batch, Item, Series


@dataclass(frozen=True)
class CoverageRow:
    market: str
    name: str  # the product, or for example "fuel: gas"
    location: str  # empty for fuels
    minutes: int
    first: datetime
    last: datetime
    rows: int


def _key(series: Series):
    return series.market, series.product, series.location, series.minutes


class Store:
    def __init__(self, conn):
        self._conn = conn
        self._series = {}

    @classmethod
    def connect(cls, dsn):
        # The pooler reuses server connections, where names of old prepared statements would clash.
        conn = psycopg.connect(dsn, autocommit=True, prepare_threshold=None, connect_timeout=15)
        conn.execute("set time zone 'UTC'")
        return cls(conn)

    def close(self):
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def seen(self, source: str) -> dict[str, str]:
        """The version recorded for each item of a source."""
        return dict(self._conn.execute("select item, version from fetched_items where source = %s", [source]))

    def save(self, source: str, done: list[tuple[Item, Batch]]) -> int:
        """Store fetched items with their rows, all or nothing. Returns how many rows were new or changed."""
        # One statement can't write the same row twice, so later entries replace earlier ones here.
        prices, fuels, auctions = {}, {}, {}
        for _, batch in done:
            for p in batch.prices:
                prices[_key(p.series), p.starts_at] = p
            for f in batch.fuels:
                output, available = fuels.get((f.market, f.fuel, f.starts_at), (None, None))
                fuels[f.market, f.fuel, f.starts_at] = (
                    output if f.output_mw is None else float(f.output_mw),
                    available if f.available_mw is None else float(f.available_mw))
            for a in batch.auctions:
                auctions[a.market, a.auction, a.zone, a.season] = a
        items = {item.key: item.version for item, _ in done}

        with self._conn.transaction():
            known = self._resolve({p.series for _, batch in done for p in batch.prices})
            written = self._upsert("""
                insert into prices as p (series_id, starts_at, price, loss, congestion)
                select * from unnest(%s::smallint[], %s::timestamptz[], %s::numeric[], %s::numeric[], %s::numeric[])
                on conflict (series_id, starts_at) do update
                set price = excluded.price, loss = excluded.loss, congestion = excluded.congestion
                where (p.price, p.loss, p.congestion)
                  is distinct from (excluded.price, excluded.loss, excluded.congestion)""",
                [(known[key].id, starts_at, p.price, p.loss, p.congestion)
                 for (key, starts_at), p in prices.items()])
            # Output and available capacity can come from different feeds, so a missing value keeps the stored one.
            written += self._upsert("""
                insert into fuel_availability as f (market, fuel, starts_at, output_mw, available_mw)
                select * from unnest(%s::text[], %s::text[], %s::timestamptz[], %s::real[], %s::real[])
                on conflict (market, fuel, starts_at) do update
                set output_mw = coalesce(excluded.output_mw, f.output_mw),
                    available_mw = coalesce(excluded.available_mw, f.available_mw)
                where (f.output_mw, f.available_mw) is distinct from
                  (coalesce(excluded.output_mw, f.output_mw), coalesce(excluded.available_mw, f.available_mw))""",
                [key + values for key, values in fuels.items()])
            written += self._upsert("""
                insert into capacity_auctions as a
                  (market, auction, zone, season, starts_on, ends_on, price, currency, unit, cleared_mw)
                select * from unnest(%s::text[], %s::text[], %s::text[], %s::text[], %s::date[], %s::date[],
                                     %s::numeric[], %s::text[], %s::text[], %s::numeric[])
                on conflict (market, auction, zone, season) do update
                set starts_on = excluded.starts_on, ends_on = excluded.ends_on, price = excluded.price,
                    currency = excluded.currency, unit = excluded.unit, cleared_mw = excluded.cleared_mw
                where (a.starts_on, a.ends_on, a.price, a.currency, a.unit, a.cleared_mw)
                  is distinct from (excluded.starts_on, excluded.ends_on, excluded.price, excluded.currency,
                                    excluded.unit, excluded.cleared_mw)""",
                [key + (a.starts_on, a.ends_on, a.price, a.currency, a.unit, a.cleared_mw)
                 for key, a in auctions.items()])
            self._upsert("""
                insert into fetched_items (source, item, version)
                select * from unnest(%s::text[], %s::text[], %s::text[])
                on conflict (source, item) do update set version = excluded.version, fetched_at = now()""",
                [(source, key, version) for key, version in items.items()])
        self._series = known  # only now: a rollback also undoes new series
        return written

    def forget(self, source: str, keys):
        """Drop the record of these items, but not their rows."""
        self._conn.execute("delete from fetched_items where source = %s and item = any(%s::text[])",
                           [source, list(keys)])

    def log_run(self, source: str, started_at: datetime, finished_at: datetime,
                ok: int, failed: int, left: int, rows: int, error: str | None):
        """Log one source's run, and drop its log entries from more than 90 days before."""
        with self._conn.transaction():
            self._conn.execute("""
                insert into fetch_runs
                  (source, started_at, finished_at, items_ok, items_failed, items_left, rows_written, error)
                values (%s, %s, %s, %s, %s, %s, %s, %s)""",
                [source, started_at, finished_at, ok, failed, left, rows, error])
            self._conn.execute("delete from fetch_runs where source = %s and started_at < %s - interval '90 days'",
                               [source, started_at])

    def last_success(self, source: str) -> datetime | None:
        """When the source last finished a run with no error and no failed item."""
        return self._value("""select max(finished_at) from fetch_runs
                              where source = %s and error is null and items_failed = 0""", source)

    def first_run(self, source: str) -> datetime | None:
        """When the oldest run still in the log started, whether or not it went well."""
        return self._value("select min(started_at) from fetch_runs where source = %s", source)

    def last_error(self, source: str) -> str | None:
        """The error from the source's most recent run that had one, even if later runs went well."""
        return self._value("""select (select error from fetch_runs where source = %s and error is not null
                                      order by finished_at desc limit 1)""", source)

    def stalest_price(self, market: str, products: str | Collection[str], only: Collection[str] | None = None,
                      without: Collection[str] = ()) -> datetime | None:
        """Start of the newest price of whichever product and location is furthest behind.

        `products` is an SQL LIKE pattern, or several. `only` and `without` choose locations."""
        patterns = [products] if isinstance(products, str) else list(products)
        # One index lookup per series, instead of reading every price. A product that changes resolution
        # starts a new series, and the one that ended then must not count as behind.
        return self._value("""
            select min(newest) from (
              select max((select max(p.starts_at) from prices p where p.series_id = s.id)) as newest
              from series s
              where s.market = %s and s.product like any(%s::text[])
                and s.location = any(coalesce(%s::text[], array[s.location])) and s.location <> all(%s::text[])
              group by s.product, s.location) as latest""",
            market, patterns, None if only is None else list(only), list(without))

    def stalest_fuel(self, market: str, forecast: bool = False, without: Collection[str] = ()) -> datetime | None:
        """Start of the newest generator output of whichever fuel is furthest behind or, for a forecast,
        of the newest available capacity.

        They are asked for separately because Britain's capacity is forecast days ahead of its output."""
        column = "available_mw" if forecast else "output_mw"
        return self._value(f"""
            select min(newest) from (
              select max(starts_at) as newest from fuel_availability
              where market = %s and {column} is not null and fuel <> all(%s::text[]) group by fuel) as latest""",
            market, list(without))

    def size_bytes(self) -> int:
        return self._value("select pg_database_size(current_database())")

    def coverage(self) -> list[CoverageRow]:
        """What is stored: one row per price series, and one per market and fuel."""
        with self._conn.cursor(row_factory=class_row(CoverageRow)) as cur:
            return cur.execute("""
                select s.market, s.product as name, s.location, s.minutes,
                       min(p.starts_at) as first, max(p.starts_at) as last, count(*) as rows
                from series s join prices p on p.series_id = s.id group by s.id
                union all
                select market, 'fuel: ' || fuel, '', 60, min(starts_at), max(starts_at), count(*)
                from fuel_availability group by market, fuel
                order by market, name, location, minutes""").fetchall()

    def _value(self, sql, *params):
        return self._conn.execute(sql, params).fetchone()[0]

    def _resolve(self, wanted: set[Series]) -> dict:
        """Series rows by key, with any missing ones created. Refuses to mix units or currencies."""
        known = self._series
        if any(_key(series) not in known for series in wanted):
            known = self._load_series()
        # Only what is missing: an insert uses up one of the 32,767 ids even when the series exists.
        missing = [(*_key(s), s.currency, s.unit, s.source) for s in wanted if _key(s) not in known]
        if missing:
            self._upsert("""
                insert into series (market, product, location, minutes, currency, unit, source)
                select * from unnest(%s::text[], %s::text[], %s::text[], %s::smallint[], %s::text[], %s::text[],
                                     %s::text[])
                on conflict do nothing""", missing)  # another process may be creating it too
            known = self._load_series()
        for series in wanted:
            stored = known[_key(series)]
            if (series.currency, series.unit) != (stored.currency, stored.unit):
                raise ValueError(f"{_key(series)} is stored in {stored.unit} ({stored.currency}), "
                                 f"not {series.unit} ({series.currency})")
        return known

    def _load_series(self) -> dict:
        with self._conn.cursor(row_factory=namedtuple_row) as cur:
            return {_key(row): row for row in cur.execute("select * from series")}

    def _upsert(self, sql, rows) -> int:
        """Run an upsert that takes one array per column. Returns how many rows it inserted or updated.

        Rows start with their key and are written in that order, so two processes can't deadlock."""
        if not rows:
            return 0
        return self._conn.execute(sql, [list(column) for column in zip(*sorted(rows))]).rowcount
