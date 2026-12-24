"""Elexon: GB intraday index price, generation and forecast capacity by fuel."""

import json
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from power_archive.http import Http
from power_archive.model import Batch, Fuel, Item, Price, Series, Source
from power_archive.plan import by_days, plan_windows

API = "https://data.elexon.co.uk/bmrs/api/v1"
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


def sources(http: Http) -> list[Source]:
    day = timedelta(days=1)

    def weekly(start: datetime):  # requests may not span more than seven days
        return lambda seen, now: plan_windows(by_days(start, 7, now), seen, now, settle=3 * day, lookback=2 * day)

    def intraday(item: Item) -> Batch:
        last = item.end - timedelta(minutes=30)
        return parse_intraday(http.get(f"{API}/balancing/pricing/market-index", {
            "from": f"{item.start:%Y-%m-%dT%H:%MZ}", "to": f"{last:%Y-%m-%dT%H:%MZ}", "format": "json"}))

    def generation(item: Item) -> Batch:
        return parse_generation(http.get(f"{API}/datasets/FUELHH", {
            "settlementDateFrom": f"{item.start:%Y-%m-%d}", "settlementDateTo": f"{item.end - day:%Y-%m-%d}",
            "format": "json"}))

    def plan_availability(seen: dict[str, str], now: datetime):
        # A day's figure is the last forecast made two days before it, so it is final once that day is over.
        return plan_windows(by_days(datetime(2024, 1, 1, tzinfo=UTC), 1, now + 2 * day), seen, now, settle=-2 * day)

    def availability(item: Item) -> Batch:
        published = item.start - 2 * day
        body = http.get(f"{API}/forecast/availability/daily/history",
                        {"publishTime": f"{published:%Y-%m-%d}T23:59Z", "format": "json"})
        return parse_availability(body, item.start.date())

    return [
        Source("elexon_intraday", weekly(datetime(2016, 9, 12, tzinfo=UTC)), intraday, workers=4,
               watch=("price", "GB", "intraday_index"), max_lag=timedelta(hours=6)),
        Source("elexon_generation", weekly(datetime(2024, 1, 1, tzinfo=UTC)), generation, workers=4,
               watch=("fuel", "GB"), max_lag=timedelta(hours=6)),
        # Writes days ahead into the same rows as generation, so only failed runs can show a problem.
        Source("elexon_availability", plan_availability, availability, workers=4),
    ]
