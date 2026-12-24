"""NESO: GB day-ahead price, response and reserve auctions, Capacity Market.

Times arrive in UTC without an offset.
"""

import re
from datetime import UTC, date, datetime
from decimal import Decimal

from power_archive.model import Auction, Batch, Price, Series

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
