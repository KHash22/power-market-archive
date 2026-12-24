"""NESO: GB day-ahead price, response and reserve auctions, Capacity Market.

Times arrive in UTC without an offset.
"""

import json
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from power_archive.http import Http
from power_archive.model import Auction, Batch, Item, Plan, Price, Series, Source

API = "https://api.neso.energy/api/3/action"
PAGE = 32_000  # the most rows one request may return
LOOKBACK = timedelta(days=10)
DAY_AHEAD = Series("GB", "day_ahead", "GB", "GBP", "GBP/MWh", 60, "NESO (Nord Pool N2EX)")
CAPACITY_PRICE = "Clearing Price_GBP per kW per year"


def _auction_series(product: str, minutes: int) -> Series:
    return Series("GB", product, "GB", "GBP", "GBP/MW/h", minutes, "NESO")


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _decimal(value) -> Decimal | None:
    return None if value in (None, "-") else Decimal(str(value))


def parse_day_ahead(rows: list[dict]) -> Batch:
    batch = Batch()
    for row in rows:
        price = _decimal(row["Price"])
        if price is not None:
            start = _utc(f"{row['Date'][:10]}T{row['Delivery Period'][:5]}")
            batch.prices.append(Price(DAY_AHEAD, start, price))
    return batch


def parse_auctions(rows: list[dict]) -> Batch:
    batch = Batch()
    for row in rows:
        price = _decimal(row["clearingPrice"])
        if price is not None:
            kind, minutes = ("regulation", 240) if row["serviceType"] == "Response" else ("reserve", 30)
            series = _auction_series(f"{kind}_{row['auctionProduct'].lower()}", minutes)
            batch.prices.append(Price(series, _utc(row["deliveryStart"]), price))
    return batch


def parse_old_response(rows: list[dict]) -> Batch:
    """Response results from before the current auction platform."""
    batch = Batch()
    for row in rows:
        price = _decimal(row["Clearing Price"])
        if price is not None:
            series = _auction_series(f"regulation_{row['Service'].lower()}", 240)
            batch.prices.append(Price(series, _utc(row["Delivery Start"]), price))
    return batch


def _one_price_per_start(rows: list[dict], start_column: str, price_column: str, series: Series) -> Batch:
    """Collapse one row per unit to the single clearing price they share."""
    prices: dict[datetime, Decimal] = {}
    for row in rows:
        price = _decimal(row[price_column])
        if price is not None:  # rejected bids carry no price
            start = _utc(row[start_column])
            if prices.setdefault(start, price) != price:
                raise ValueError(f"{series.product} has more than one clearing price for {start}")
    return Batch(prices=[Price(series, start, price) for start, price in prices.items()])


def parse_static_ffr(rows: list[dict]) -> Batch:
    return _one_price_per_start(
        rows, "Delivery Start", "Clearing Price", _auction_series("regulation_sffr", 240))


def parse_stor(rows: list[dict]) -> Batch:
    return _one_price_per_start(
        rows, "Service Delivery From", "Market Clearing Price", _auction_series("reserve_stor", 1440))


def parse_capacity(rows: list[dict]) -> Batch:
    batch = Batch()
    for row in rows:
        price = _decimal(row[CAPACITY_PRICE])
        if price is None:  # not held yet
            continue
        label = re.match(r"(\d{4})-\d{2} \([^)]+\)", row["Auction Name"])
        if not label:
            raise ValueError(f"unexpected Capacity Market auction name: {row['Auction Name']}")
        year = int(label[1])
        batch.auctions.append(Auction(
            "GB", label[0], "GB", "", date(year, 10, 1), date(year + 1, 9, 30), price, "GBP", "GBP/kW-year",
            _decimal(row["Total Volume of Agreements Awarded"])))
    return batch


def sources(http: Http) -> list[Source]:
    daily = timedelta(hours=36)
    auctions = "eac-auction-results"
    static_ffr = "static-firm-frequency-response-auction-results"
    stor = "short-term-operating-reserve-stor-day-ahead-auction-results"
    return [
        _dataset(http, "neso_day_ahead", "day-ahead-power-exchange-prices-nordpool", r"_n2ex_gb_day-ahead_price",
                 parse_day_ahead, live="Date", watch=("price", "GB", "day_ahead"), max_lag=daily),
        # Each April the live file starts again and the past year moves to a new archive.
        _dataset(http, "neso_auctions", auctions, r"neso_response-reserve_results_summary(_fy\d+_\(archive\))?",
                 parse_auctions, live="deliveryStart",
                 # Every response and reserve product in this file, which leaves out STOR: its auctions have ended.
                 watch=("price", "GB", ("regulation_d%", "reserve_n%", "reserve_p%")), max_lag=daily),
        _dataset(http, "neso_balancing_reserve_old", "eac-br-auction-results",
                 r"neso_balancing-reserve_results_summary_.*", parse_auctions),
        _dataset(http, "neso_response_old", "dynamic-containment-data", r"dc,_dr_&_dm_results_summary_.*",
                 parse_old_response),
        _dataset(http, "neso_static_ffr", static_ffr, r"static_firm_frequency_response_auction_results",
                 parse_static_ffr, live="Delivery Start", columns=("Delivery Start", "Clearing Price"),
                 watch=("price", "GB", "regulation_sffr"), max_lag=daily),
        _dataset(http, "neso_stor", stor, r"stor_da_auction_results_", parse_stor,
                 columns=("Service Delivery From", "Market Clearing Price")),
        _dataset(http, "neso_capacity", "capacity-market-register", r"capacity_market_auction_static_data",
                 parse_capacity),
    ]


def _dataset(http: Http, name: str, package: str, pattern: str, parse: Callable[[list[dict]], Batch],
             live: str = "", columns: tuple[str, ...] = (), watch: tuple | None = None,
             max_lag: timedelta | None = None) -> Source:
    """Files of one NESO dataset, found by name because their ids change.

    `live` is the date column of a file that keeps growing. Other files are read again only when
    NESO changes them. `columns` reduces unit-level files to their distinct rows on the server.
    """
    ids: dict[str, str] = {}

    def plan(seen: dict[str, str], now: datetime) -> Plan:
        listing = json.loads(http.get(f"{API}/datapackage_show", {"id": package}, lane="neso-list", gap=1))
        items = []
        for resource in listing["result"]["resources"]:
            key = resource["name"]
            if not re.fullmatch(pattern, key):
                continue
            ids[key] = resource["id"]
            if live and "archive" not in key:
                last = seen.get(key)
                items.append(Item(key, now.isoformat(), datetime.fromisoformat(last) - LOOKBACK if last else None))
            elif seen.get(key) != (version := str(resource.get("last_modified"))):
                items.append(Item(key, version))
            else:
                continue
        if not any(re.fullmatch(pattern, r["name"]) for r in listing["result"]["resources"]):
            raise ValueError(f"{name}: no file matching {pattern} in {package}")
        return Plan(items)

    def fetch(item: Item) -> Batch:
        return parse(_records(http, ids[item.key], columns, live, item.start))

    return Source(name, plan, fetch, watch=watch, max_lag=max_lag)


def _records(http: Http, resource: str, columns: tuple[str, ...], date_column: str, since: datetime | None) -> list[dict]:
    def get(action: str, params: dict) -> list[dict]:
        # NESO asks for no more than two data requests a minute.
        return json.loads(http.get(f"{API}/{action}", params, lane="neso-data", gap=30))["result"]["records"]

    if columns or since:
        wanted = "DISTINCT " + ", ".join(f'"{c}"' for c in columns) if columns else "*"
        where = f""" WHERE "{date_column}" >= '{since:%Y-%m-%dT%H:%M:%S}'""" if since else ""
        rows = get("datastore_search_sql", {"sql": f'SELECT {wanted} FROM "{resource}"{where}'})
        if len(rows) < PAGE:
            return rows
        if columns:
            raise ValueError(f"more than {PAGE} distinct rows, so the answer was cut short")
    rows = []
    while True:
        page = get("datastore_search", {"resource_id": resource, "limit": PAGE, "offset": len(rows), "sort": "_id"})
        rows += page
        if len(page) < PAGE:
            return rows
