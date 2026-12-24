"""The shapes every source produces and the store accepts."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal


class NotPublished(Exception):
    """The source has nothing for this item yet. Try again on a later run."""


@dataclass(frozen=True)
class Series:
    market: str  # ON, GB or DE
    product: str
    location: str
    currency: str
    unit: str
    minutes: int  # length of one delivery interval
    source: str


@dataclass(frozen=True)
class Price:
    series: Series
    starts_at: datetime  # start of the delivery interval, UTC
    price: Decimal
    loss: Decimal | None = None
    congestion: Decimal | None = None


@dataclass(frozen=True)
class Fuel:
    market: str
    fuel: str
    starts_at: datetime
    output_mw: float | None = None
    available_mw: float | None = None


@dataclass(frozen=True)
class Auction:
    market: str
    auction: str
    zone: str
    season: str  # empty when the auction covers a full year
    starts_on: date
    ends_on: date
    price: Decimal
    currency: str
    unit: str
    cleared_mw: Decimal | None = None


@dataclass
class Batch:
    prices: list[Price] = field(default_factory=list)
    fuels: list[Fuel] = field(default_factory=list)
    auctions: list[Auction] = field(default_factory=list)

    def __len__(self):
        return len(self.prices) + len(self.fuels) + len(self.auctions)

    def add(self, other: "Batch"):
        self.prices += other.prices
        self.fuels += other.fuels
        self.auctions += other.auctions


class Incomplete(Exception):
    """Only part of an item could be read. Those rows are stored, but the item counts as failed and stays outstanding."""

    def __init__(self, reason: str, batch: Batch):
        super().__init__(reason)
        self.batch = batch


FINAL = "final"  # version of an item that will not change again


@dataclass(frozen=True)
class Item:
    """One thing to fetch. `version` is what gets recorded once it is stored."""

    key: str
    version: str
    start: datetime | None = None
    end: datetime | None = None


@dataclass
class Plan:
    items: list[Item]  # to fetch, in this order
    gone: list[str] = field(default_factory=list)  # recorded keys the source no longer publishes


@dataclass
class Source:
    """One feed: how to plan it, how to fetch it, and when to worry about it."""

    name: str
    plan: Callable[[dict[str, str], datetime], Plan]
    fetch: Callable[[Item], Batch]
    workers: int = 1
    # Alert limits: PRD section 7.
    max_silence: timedelta = timedelta(hours=6)
    # The stored data that shows whether this source is up to date. A last entry in braces narrows it down:
    #   ("price", market, product pattern or several, {"only": locations} or {"without": locations})
    #   ("fuel", market, {"forecast": True} or {"without": fuels})
    watch: tuple | None = None
    max_lag: timedelta | None = None
