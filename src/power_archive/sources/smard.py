"""SMARD: German day-ahead price and generation by fuel."""

import json
from datetime import UTC, datetime
from decimal import Decimal

from power_archive.model import Batch, Fuel, Price, Series

HOURLY = Series("DE", "day_ahead", "DE-LU", "EUR", "EUR/MWh", 60, "SMARD")
QUARTER_HOURLY = Series("DE", "day_ahead", "DE-LU", "EUR", "EUR/MWh", 15, "SMARD")
QUARTER_HOURLY_FROM = datetime(2025, 9, 30, 22, tzinfo=UTC)  # 1 October 2025, German time


def _points(body: bytes) -> list[tuple[datetime, float]]:
    return [(datetime.fromtimestamp(ms / 1000, UTC), value)
            for ms, value in json.loads(body)["series"] if value is not None]


def parse_day_ahead(body: bytes) -> Batch:
    """Before the switch SMARD repeats each hourly price four times, so keep only the first."""
    batch = Batch()
    for start, value in _points(body):
        if start >= QUARTER_HOURLY_FROM:
            batch.prices.append(Price(QUARTER_HOURLY, start, Decimal(str(value))))
        elif start.minute == 0:
            batch.prices.append(Price(HOURLY, start, Decimal(str(value))))
    return batch


def parse_generation(body: bytes, fuel: str) -> Batch:
    """Values are MWh in each hour, which equals the average MW."""
    return Batch(fuels=[Fuel("DE", fuel, start, output_mw=value) for start, value in _points(body)])
