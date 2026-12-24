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
    halves: dict[datetime, dict[str, float]] = defaultdict(dict)
    for row in json.loads(body)["data"]:
        if _is_generator(row) and row["generation"] is not None:
            halves[datetime.fromisoformat(row["startTime"])][row["fuelType"].lower()] = row["generation"]
    batch = Batch()
    for hour in [start for start in halves if start.minute == 0 and start + HOUR / 2 in halves]:
        # A few times a year Elexon reports 0 MW for every generator at once. That is a missing reading, not a blackout.
        good = [half for half in (halves[hour], halves[hour + HOUR / 2]) if any(half.values())]
        if good:
            batch.fuels += [Fuel("GB", fuel, hour, output_mw=sum(half[fuel] for half in good) / len(good))
                            for fuel in good[0] if all(fuel in half for half in good)]
    return batch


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
        # A day's figure is the last forecast made two days before it, so it is final once that earlier day is over.
        return plan_windows(by_days(datetime(2024, 1, 1, tzinfo=UTC), 1, now + 2 * day), seen, now, settle=-2 * day)

    def availability(item: Item) -> Batch:
        # Forecasts made after midnight in London, which is 23:00 UTC in summer, no longer include this day.
        midnight = datetime.combine(item.start - day, time(), LONDON).astimezone(UTC)
        body = http.get(f"{API}/forecast/availability/daily/history",
                        {"publishTime": f"{midnight - timedelta(minutes=1):%Y-%m-%dT%H:%MZ}", "format": "json"})
        return parse_availability(body, item.start.date())

    return [
        Source("elexon_intraday", weekly(datetime(2016, 9, 12, tzinfo=UTC)), intraday, workers=4,
               watch=("price", "GB", "intraday_index"), max_lag=timedelta(hours=6)),
        Source("elexon_generation", weekly(datetime(2024, 1, 1, tzinfo=UTC)), generation, workers=4,
               watch=("fuel", "GB"), max_lag=timedelta(hours=6)),
        # Stored about two days ahead, so it is behind as soon as it no longer reaches past now.
        Source("elexon_availability", plan_availability, availability, workers=4,
               watch=("fuel", "GB", {"forecast": True}), max_lag=timedelta(0)),
    ]
