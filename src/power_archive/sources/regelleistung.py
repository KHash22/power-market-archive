"""regelleistung.net: German FCR, aFRR and mFRR capacity prices."""

import io
import warnings
from datetime import UTC, date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

import openpyxl

from power_archive.model import Batch, NotPublished, Price, Series

BERLIN = ZoneInfo("Europe/Berlin")
SOURCE = "regelleistung.net"
FCR = Series("DE", "regulation_fcr", "DE", "EUR", "EUR/MW per 4h block", 240, SOURCE)
FCR_PRICE = "GERMANY_SETTLEMENTCAPACITY_PRICE_[EUR/MW]"
FCR_PRICE_MID_2022 = "DE_SETTLEMENTCAPACITY_PRICE_[EUR/MW]"  # seen in the 1 July 2022 file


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
    column = FCR_PRICE_MID_2022 if FCR_PRICE_MID_2022 in rows[0] else FCR_PRICE
    return Batch(prices=[
        Price(FCR, block_start(row["DATE_FROM"], row["PRODUCTNAME"]), Decimal(str(row[column])))
        for row in rows if row[column] not in (None, "-")])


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
