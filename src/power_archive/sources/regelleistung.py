"""regelleistung.net: German FCR, aFRR and mFRR capacity prices."""

import io
import warnings
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import openpyxl

from power_archive.http import Http
from power_archive.model import Batch, Item, NotPublished, Plan, Price, Series, Source
from power_archive.plan import by_days, by_month, plan_windows

FILES = "https://www.regelleistung.net/apps/cpp-publisher/api/v1/download/tenders/files"
FIRST_YEAR = 2021
BERLIN = ZoneInfo("Europe/Berlin")
SOURCE = "regelleistung.net"
FCR = Series("DE", "regulation_fcr", "DE", "EUR", "EUR/MW per 4h block", 240, SOURCE)
FCR_PRICE = "GERMANY_SETTLEMENTCAPACITY_PRICE_[EUR/MW]"
FCR_PRICE_OLD = "DE_SETTLEMENTCAPACITY_PRICE_[EUR/MW]"  # daily and monthly files from early 2022


def _rows(body: bytes) -> list[dict]:
    if not body:
        raise NotPublished("empty file")
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Workbook contains no default style")
        sheet = openpyxl.load_workbook(io.BytesIO(body)).active
    header, *rows = list(sheet.iter_rows(values_only=True)) or [()]
    if not rows:
        raise NotPublished("no results in the file")
    return [dict(zip(header, row)) for row in rows]


def block_start(day: date, product: str) -> datetime:
    """Turn a block such as POS_04_08, named in German local time, into its UTC start."""
    hour = int(product.split("_")[1])
    return datetime.combine(day, time(hour), BERLIN).astimezone(UTC)


def parse_fcr(body: bytes) -> Batch:
    rows = _rows(body)
    column = FCR_PRICE_OLD if FCR_PRICE_OLD in rows[0] else FCR_PRICE
    # Tender 2 is an occasional top-up for the same blocks, at 0 or no price. On 3 October 2021 it was the only one.
    blocks: dict[datetime, dict] = {}
    for row in sorted(rows, key=lambda row: row["TENDER_NUMBER"]):
        blocks.setdefault(block_start(row["DATE_FROM"], row["PRODUCTNAME"]), row)
    return Batch(prices=[
        Price(FCR, start, Decimal(str(row[column])))
        for start, row in blocks.items() if row[column] not in (None, "-")])


def _parse_up_down(body: bytes, product: str) -> Batch:
    batch = Batch()
    for row in _rows(body):
        direction = {"POS": "up", "NEG": "down"}[row["PRODUCT"].split("_")[0]]
        start = block_start(row["DATE_FROM"], row["PRODUCT"])
        for kind in ("average", "marginal"):
            value = row[f"GERMANY_{kind.upper()}_CAPACITY_PRICE_[(EUR/MW)/h]"]
            if value not in (None, "-"):
                series = Series("DE", f"{product}_{direction}_{kind}", "DE", "EUR", "EUR/MW/h", 240, SOURCE)
                batch.prices.append(Price(series, start, Decimal(str(value))))
    return batch


def parse_afrr(body: bytes) -> Batch:
    return _parse_up_down(body, "regulation_afrr")


def parse_mfrr(body: bytes) -> Batch:
    return _parse_up_down(body, "reserve_mfrr")


def sources(http: Http) -> list[Source]:
    return [
        _results(http, "regelleistung_fcr", "FCR", parse_fcr, "regulation_fcr"),
        _results(http, "regelleistung_afrr", "aFRR", parse_afrr, "regulation_afrr%"),
        _results(http, "regelleistung_mfrr", "mFRR", parse_mfrr, "reserve_mfrr%"),
    ]


def _results(http: Http, name: str, product: str, parse: Callable[[bytes], Batch], watch: str) -> Source:
    def fetch(item: Item) -> Batch:
        last = item.end - timedelta(days=1)
        span = f"{item.start:%Y-%m-%d}_{last:%Y-%m-%d}"
        return parse(http.get(f"{FILES}/RESULT_OVERVIEW_CAPACITY_MARKET_{product}_{span}.xlsx",
                              lane="regelleistung", gap=0.7))

    return Source(name, _plan_results, fetch, watch=("price", "DE", watch), max_lag=timedelta(hours=36))


def _plan_results(seen: dict[str, str], now: datetime) -> Plan:
    """The site serves whole years, whole finished months and single days, and an empty file for anything else.

    Recent days are read one by one, reaching back past the last month end so a late month file leaves no hole.
    """
    day = timedelta(days=1)
    today = datetime(now.year, now.month, now.day, tzinfo=UTC)
    this_year = datetime(now.year, 1, 1, tzinfo=UTC)
    days = by_days(today - 45 * day, 1, today + day)
    months = [w for w in by_month(this_year, now) if w[1] <= now]
    years = [(datetime(y, 1, 1, tzinfo=UTC), datetime(y + 1, 1, 1, tzinfo=UTC)) for y in range(FIRST_YEAR, now.year)]
    return Plan([
        # Results for a day are published the day before and don't change.
        *plan_windows(days, seen, now, settle=-2 * day, prefix="day:").items,
        *plan_windows(months, seen, now, settle=0 * day, prefix="month:").items,
        *plan_windows(years, seen, now, settle=0 * day, prefix="year:").items])
