"""Elexon: GB intraday index price, generation and forecast capacity by fuel."""

import json
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from power_archive.model import Batch, Fuel, Price, Series

LONDON = ZoneInfo("Europe/London")
HOUR = timedelta(hours=1)
INTRADAY = Series("GB", "intraday_index", "GB", "GBP", "GBP/MWh", 30, "Elexon")


def _is_generator(row: dict) -> bool:
    return not row["fuelType"].startswith("INT")  # INT... are interconnectors


def parse_intraday(body: bytes) -> Batch:
    """APX only: the N2EX rows in this feed always report zero."""
    return Batch(prices=[
        Price(INTRADAY, datetime.fromisoformat(row["startTime"]), Decimal(str(row["price"])))
        for row in json.loads(body)["data"]
        if row["dataProvider"] == "APXMIDP" and row["volume"] and row["price"] is not None])


def parse_generation(body: bytes) -> Batch:
    """Average the two half hours of each hour. An hour missing one half is left out."""
    hours: dict[tuple[str, datetime], dict[int, float]] = defaultdict(dict)
    for row in json.loads(body)["data"]:
        if _is_generator(row) and row["generation"] is not None:
            start = datetime.fromisoformat(row["startTime"])
            hours[row["fuelType"].lower(), start.replace(minute=0)][start.minute] = row["generation"]
    return Batch(fuels=[
        Fuel("GB", fuel, hour, output_mw=(halves[0] + halves[30]) / 2)
        for (fuel, hour), halves in hours.items() if halves.keys() == {0, 30}])


def parse_availability(body: bytes, day: date) -> Batch:
    """Give every hour of the London calendar day that day's one forecast figure."""
    start = datetime.combine(day, time(), LONDON).astimezone(UTC)
    end = datetime.combine(day + timedelta(days=1), time(), LONDON).astimezone(UTC)
    hours = [start + n * HOUR for n in range((end - start) // HOUR)]
    return Batch(fuels=[
        Fuel("GB", row["fuelType"].lower(), hour, available_mw=row["outputUsable"])
        for row in json.loads(body)["data"]
        if row["forecastDate"] == day.isoformat() and _is_generator(row) and row["outputUsable"] is not None
        for hour in hours])
