"""Parsers for the public reports of IESO, Ontario's system operator."""

import csv
import hashlib
import xml.etree.ElementTree as ET
from collections.abc import Callable, Collection, Iterable, Iterator
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from xml.etree.ElementTree import Element

import requests

from power_archive.http import Http
from power_archive.model import Auction, Batch, Fuel, Item, NotPublished, Plan, Price, Series, Source
from power_archive.plan import plan_listing, read_listing
from power_archive.runner import Incomplete

PUBLIC = "https://reports-public.ieso.ca/public"
EST = timezone(timedelta(hours=-5))  # IESO keeps standard time all year
ONTARIO = "ONTARIO"
RESERVE_PRODUCTS = {"10S": "10s", "10N": "10n", "30R": "30r"}  # report name: ours
WEATHER_FUELS = {"wind", "solar"}


def interval_start(day: date, hour: int, interval: int = 1) -> datetime:
    """Start of a 5-minute interval, in UTC. Delivery hour N ends at N:00 EST."""
    offset = timedelta(hours=hour - 1, minutes=5 * (interval - 1))
    return (datetime.combine(day, time(), EST) + offset).astimezone(UTC)


def parse_rt_ontario(body: bytes) -> Batch:
    doc = _open(body)
    day, hour = _day(doc, "DeliveryDate"), int(_text(doc, "DeliveryHour"))
    series = _energy("real_time", ONTARIO, 5)
    return _prices(
        (series, interval_start(day, hour, int(_text(row, "Interval"))),
         _number(row, "LmpCap"), _number(row, "LossPriceCap"), _number(row, "CongPriceCap"))
        for row in _children(doc, "ZonalPrice"))


def parse_rt_zones(body: bytes) -> Batch:
    doc = _open(body)
    day, hour = _day(doc, "DELIVERYDATE"), int(_text(doc, "DELIVERYHOUR"))
    return _prices(
        (_energy("real_time", _zone(zone), 5), interval_start(day, hour, int(_text(row, "Interval"))),
         _number(row, "ZonalPrice"), _number(row, "EnergyLossPrice"), _number(row, "EnergyCongPrice"))
        for zone in _children(_child(doc, "ZonalPrices"), "TransactionZone")
        for row in _children(zone, "IntervalPrice"))


def parse_da_ontario(body: bytes) -> Batch:
    doc = _open(body)
    day = _day(doc, "DeliveryDate")
    series = _energy("day_ahead", ONTARIO, 60)
    return _prices(
        (series, interval_start(day, int(_text(row, "PricingHour"))),
         _number(row, "ZonalPrice"), _number(row, "LossPriceCapped"), _number(row, "CongestionPriceCapped"))
        for row in _children(doc, "HourlyPriceComponents"))


def parse_da_zones(body: bytes) -> Batch:
    doc = _open(body)
    day = _day(doc, "DeliveryDate")
    rows = []
    for zone in _children(_child(doc, "HourlyPrices"), "TransactionZone"):
        series = _energy("day_ahead", _zone(zone), 60)
        # Price, loss and congestion are three separate lists of hours.
        parts = {
            _text(part, "PriceComponent"): {
                int(_text(row, "Hour")): _number(row, "LMP") for row in _children(part, "DeliveryHour")}
            for part in _children(zone, "Components")}
        try:
            price, loss, congestion = (
                parts[name] for name in ("Zonal Price", "Energy Loss Price", "Energy Congestion Price"))
        except KeyError as error:
            raise ValueError(f"{series.location} has no {error} component") from error
        rows += [(series, interval_start(day, hour), price[hour], loss.get(hour), congestion.get(hour))
                 for hour in price]
    return _prices(rows)


def parse_rt_reserve(body: bytes, nodes: Collection[str]) -> Batch:
    return _reserve(body, nodes, "real_time", 5)


def parse_da_reserve(body: bytes, nodes: Collection[str]) -> Batch:
    return _reserve(body, nodes, "day_ahead", 60)


def _reserve(body: bytes, nodes: Collection[str], product: str, minutes: int) -> Batch:
    title, *lines = body.decode("utf-8-sig").splitlines() or [""]
    # The delivery date is only in the title: "CREATED AT 2026/12/24 11:53:08 FOR 2026/12/24"
    day = datetime.strptime(title.rpartition(" FOR ")[2].strip(), "%Y/%m/%d").date()
    table = csv.reader(lines)
    header = next(table, [])
    expected = {"Delivery Hour", "Pricing Location"} | {
        f"{kind} {name}" for kind in ("LMP", "Congestion Price") for name in RESERVE_PRODUCTS}
    if minutes == 5:
        expected.add("Interval")
    if set(header) != expected:
        raise ValueError(f"unexpected reserve columns: {header}")

    location = header.index("Pricing Location")
    chosen = [dict(zip(header, line, strict=True)) for line in table
              if len(line) > location and line[location] in nodes]
    batch = _prices(
        (Series("ON", f"{product}_reserve_{ours}", row["Pricing Location"], "CAD", "CAD/MW/h", minutes, "IESO"),
         interval_start(day, int(row["Delivery Hour"]), int(row.get("Interval", 1))),
         _decimal(row[f"LMP {name}"]), None, _decimal(row[f"Congestion Price {name}"]))
        for row in chosen for name, ours in RESERVE_PRODUCTS.items()) if chosen else Batch()
    if missing := set(nodes) - {row["Pricing Location"] for row in chosen}:
        raise Incomplete(f"reserve nodes not in the report: {', '.join(sorted(missing))}", batch)
    return batch


def parse_generators_day(body: bytes) -> Batch:
    doc = _open(body)
    day = _day(doc, "Date")

    def readings() -> Iterator[tuple[str, datetime, str, str | None]]:
        for generator in _children(_child(doc, "Generators"), "Generator"):
            fuel = _text(generator, "FuelType").lower()
            available = "Capacities" if fuel in WEATHER_FUELS else "Capabilities"
            for group, column in (("Outputs", "output_mw"), (available, "available_mw")):
                for row in _child(generator, group):
                    # EnergyMW is left out altogether when there is no reading.
                    yield fuel, interval_start(day, int(_text(row, "Hour"))), column, row.findtext("EnergyMW")

    return _fuel_totals(readings())


def parse_generators_month(body: bytes) -> Batch:
    lines = body.decode("utf-8-sig").splitlines()
    table = csv.reader(line for line in lines if not line.startswith("\\\\"))
    header = ["Delivery Date", "Generator", "Fuel Type", "Measurement", *(f"Hour {n}" for n in range(1, 25))]
    if next(table, None) != header:
        raise ValueError("not a monthly generator report")

    def readings() -> Iterator[tuple[str, datetime, str, str | None]]:
        for line in table:
            # Data lines end in a comma, so they are one field longer than the header.
            day, _, fuel, measurement, *hours = line[:len(header)]
            if len(hours) != 24:
                raise ValueError(f"incomplete line: {line}")
            fuel = fuel.lower()
            available = "Available Capacity" if fuel in WEATHER_FUELS else "Capability"
            column = {"Output": "output_mw", available: "available_mw"}.get(measurement)
            if column:
                for hour, value in enumerate(hours, start=1):
                    yield fuel, interval_start(date.fromisoformat(day), hour), column, value

    return _fuel_totals(readings())


def _fuel_totals(readings: Iterable[tuple[str, datetime, str, str | None]]) -> Batch:
    """Add up (fuel, hour, column, value) readings, leaving a column out where nothing was read."""
    totals: dict[tuple[str, datetime], dict[str, float]] = {}
    for fuel, starts_at, column, value in readings:
        if value and value.strip():
            total = totals.setdefault((fuel, starts_at), {})
            total[column] = total.get(column, 0) + float(value)
    if not totals:
        raise NotPublished("the generator report has no readings yet")
    return Batch(fuels=[Fuel("ON", fuel, starts_at, **total)
                        for (fuel, starts_at), total in sorted(totals.items())])


def parse_capacity(body: bytes, year: str) -> Batch:
    capacity = _child(_open(body), "Capacity")
    periods = {_text(row, "Season"): (_day(row, "Start"), _day(row, "End"))
               for row in _children(_child(capacity, "ObligationPeriod"), "SeasonData")}
    cleared = {(zone, _text(row, "Season")): _number(part, "ClearedMW")
               for zone, row in _seasons(_child(capacity, "ClearedMWData"))
               for part in _children(row, "CapacityData") if _text(part, "Type") == "TOTAL"}
    auctions = []
    # The 2021 report lists a winter period but has no winter price, so prices decide the rows.
    for zone, row in _seasons(_child(capacity, "ClearingPriceData")):
        season, price = _text(row, "Season"), _number(row, "ClearingPrice")
        if price is not None:
            starts_on, ends_on = periods[season]
            auctions.append(Auction("ON", year, zone, season, starts_on, ends_on, price,
                                    "CAD", "CAD/MW per business day", cleared.get((zone, season))))
    if not auctions:
        raise NotPublished("the capacity report has no clearing prices yet")
    return Batch(auctions=auctions)


def _seasons(section: Element) -> Iterator[tuple[str, Element]]:
    """Each season's figures: first for the whole province, then for every zone."""
    for row in _children(section, "SeasonData"):
        yield ONTARIO, row
    for zone in _children(section, "ZoneData"):
        for row in _children(zone, "SeasonData"):
            yield _text(zone, "Zone"), row


def _energy(product: str, location: str, minutes: int) -> Series:
    return Series("ON", product, location, "CAD", "CAD/MWh", minutes, "IESO")


def _zone(zone: Element) -> str:
    return _text(zone, "ZoneName").removesuffix(":HUB")


def _prices(rows: Iterable[tuple[Series, datetime, Decimal | None, Decimal | None, Decimal | None]]) -> Batch:
    """Prices from (series, start, price, loss, congestion), skipping rows with a blank price."""
    prices = [Price(series, starts_at, price, loss, congestion)
              for series, starts_at, price, loss, congestion in rows if price is not None]
    if not prices:
        raise NotPublished("every price in the report is blank")
    return Batch(prices=prices)


# A tag that isn't there means the report changed or isn't the right one, so the
# helpers below raise. A tag that is there but empty means the value isn't known yet.


def _open(body: bytes) -> Element:
    """The body of an XML report, with namespaces removed because they differ between reports."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError as error:
        raise ValueError(f"not an XML report: {error}") from error
    for element in root.iter():
        element.tag = element.tag.rpartition("}")[2]
    return _child(root, "IMODocBody" if root.tag == "IMODocument" else "DocBody")


def _child(parent: Element, tag: str) -> Element:
    found = parent.find(tag)
    if found is None:
        raise ValueError(f"no {tag} in {parent.tag}")
    return found


def _children(parent: Element, tag: str) -> list[Element]:
    found = parent.findall(tag)
    if not found:
        raise ValueError(f"no {tag} in {parent.tag}")
    return found


def _text(parent: Element, tag: str) -> str:
    return (_child(parent, tag).text or "").strip()


def _day(parent: Element, tag: str) -> date:
    return date.fromisoformat(_text(parent, tag))


def _number(parent: Element, tag: str) -> Decimal | None:
    return _decimal(_text(parent, tag))


def _decimal(text: str) -> Decimal | None:
    return Decimal(text) if text.strip() else None


def sources(http: Http, nodes: Collection[str]) -> list[Source]:
    # Reserve files hold every node. Changing the chosen ones changes this tag, so files are read again.
    chosen = hashlib.sha256("\n".join(sorted(nodes)).encode()).hexdigest()[:8]
    hourly, daily = timedelta(hours=6), timedelta(hours=36)

    def last_month(key: str, now: datetime) -> bool:
        return "202401" <= key < f"{now.astimezone(EST):%Y%m}"

    return [
        _report(http, "ieso_rt_ontario", "RealtimeOntarioZonalPrice", "xml", _body(parse_rt_ontario),
                ("price", "ON", "real_time", {"only": [ONTARIO]}), hourly),
        _report(http, "ieso_rt_zones", "RealtimeZonalEnergyPrices", "xml", _body(parse_rt_zones),
                ("price", "ON", "real_time", {"without": [ONTARIO]}), hourly),
        _report(http, "ieso_rt_reserve", "RealtimeORLMP", "csv", lambda body, _: parse_rt_reserve(body, nodes),
                ("price", "ON", "real_time_reserve%", {"only": nodes}), hourly, tag=chosen),
        _report(http, "ieso_da_ontario", "DAHourlyOntarioZonalPrice", "xml", _body(parse_da_ontario),
                ("price", "ON", "day_ahead", {"only": [ONTARIO]}), daily),
        _report(http, "ieso_da_zones", "DAHourlyZonal", "xml", _body(parse_da_zones),
                ("price", "ON", "day_ahead", {"without": [ONTARIO]}), daily),
        _report(http, "ieso_da_reserve", "DAHourlyORLMP", "csv", lambda body, _: parse_da_reserve(body, nodes),
                ("price", "ON", "day_ahead_reserve%", {"only": nodes}), daily, tag=chosen),
        _report(http, "ieso_generators_daily", "GenOutputCapability", "xml", _body(parse_generators_day),
                ("fuel", "ON"), hourly),
        # Finished months only: the daily files cover the current one.
        _report(http, "ieso_generators_monthly", "GenOutputCapabilityMonth", "csv", _body(parse_generators_month),
                keep=last_month),
        _report(http, "ieso_capacity", "CA-PostAuction", "xml", parse_capacity),
    ]


def _body(parse: Callable[[bytes], Batch]) -> Callable[[bytes, str], Batch]:
    return lambda body, _: parse(body)


def _report(http: Http, name: str, report: str, extension: str, parse: Callable[[bytes, str], Batch],
            watch: tuple | None = None, max_lag: timedelta | None = None, tag: str = "",
            keep: Callable[[str, datetime], bool] = lambda key, now: True) -> Source:
    def plan(seen: dict[str, str], now: datetime) -> Plan:
        published = read_listing(http.get(f"{PUBLIC}/{report}/").decode(), report)
        return plan_listing({key: f"{version} {tag}".strip() for key, version in published.items() if keep(key, now)}, seen)

    def fetch(item: Item) -> Batch:
        # The plain name can be an older issue on one of the mirrors, so ask for the numbered file.
        version = item.version.split()[0]
        name = f"{item.key}_{version}" if version.startswith("v") else item.key
        try:
            body = http.get(f"{PUBLIC}/{report}/PUB_{report}_{name}.{extension}")
        except requests.HTTPError as error:
            if error.response.status_code == 404:
                raise NotPublished("listed, but not on this mirror yet") from error
            raise
        return parse(body, item.key)

    return Source(name, plan, fetch, workers=4, watch=watch, max_lag=max_lag)
