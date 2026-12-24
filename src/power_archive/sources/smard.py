"""SMARD: German day-ahead price and generation by fuel."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from power_archive.http import Http
from power_archive.model import Batch, Fuel, Item, Plan, Price, Series, Source
from power_archive.plan import plan_windows

CHARTS = "https://www.smard.de/app/chart_data"
DAY_AHEAD_FILTER = "4169"
FUELS = {
    "1223": "lignite", "1224": "nuclear", "1225": "wind offshore", "1226": "hydro", "1227": "other conventional",
    "1228": "other renewable", "4066": "biomass", "4067": "wind onshore", "4068": "solar", "4069": "hard coal",
    "4070": "pumped storage", "4071": "gas"}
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


def sources(http: Http) -> list[Source]:
    return [
        _weekly(http, "smard_day_ahead", [DAY_AHEAD_FILTER], "DE-LU", "quarterhour", datetime(2018, 9, 30, tzinfo=UTC),
                lambda body, _: parse_day_ahead(body), ("price", "DE", "day_ahead"), timedelta(hours=36)),
        _weekly(http, "smard_generation", list(FUELS), "DE", "hour", datetime(2023, 12, 31, tzinfo=UTC),
                # Germany's nuclear output ended in January 2024.
                lambda body, code: parse_generation(body, FUELS[code]), ("fuel", "DE", {"without": ["nuclear"]}),
                timedelta(hours=6)),
    ]


def _weekly(http: Http, name: str, codes: list[str], region: str, resolution: str, since: datetime,
            parse, watch: tuple, max_lag: timedelta) -> Source:
    """One file per series and week. An index for each series lists the weeks by start time."""
    week = timedelta(days=7)

    def get(code: str, file: str) -> bytes:
        return http.get(f"{CHARTS}/{code}/{region}/{file}.json", lane="smard", gap=0.1)

    def plan(seen: dict[str, str], now: datetime) -> Plan:
        items = []
        for code in codes:
            starts = [datetime.fromtimestamp(ms / 1000, UTC)
                      for ms in json.loads(get(code, f"index_{resolution}"))["timestamps"]]
            windows = [(start, start + week) for start in starts if start >= since]
            items += plan_windows(windows, seen, now, settle=week, prefix=f"{code}:").items
        return Plan(sorted(items, key=lambda i: i.start, reverse=True))

    def fetch(item: Item) -> Batch:
        code = item.key.partition(":")[0]
        return parse(get(code, f"{code}_{region}_{resolution}_{int(item.start.timestamp()) * 1000}"), code)

    return Source(name, plan, fetch, workers=4, watch=watch, max_lag=max_lag)
