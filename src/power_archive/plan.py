"""Deciding what to fetch: compare what a source publishes with what is already stored."""

import re
from datetime import UTC, datetime, timedelta

from .model import FINAL, Item, Plan

Window = tuple[datetime, datetime]


def read_listing(html: str, report: str) -> dict[str, str]:
    """Map each dated file of an IESO report to its published time.

    IESO reissues files with corrected prices, and the published time is what changes.
    """
    found = re.findall(rf'href="PUB_{re.escape(report)}_(\d+)\.\w+">[^<]*</a>\s+(\S+ \S+)', html)
    if not found:
        raise ValueError(f"no {report} files found in the listing page")
    return dict(found)


def plan_listing(published: dict[str, str], seen: dict[str, str]) -> Plan:
    new = [Item(key, version) for key, version in published.items() if seen.get(key) != version]
    return Plan(sorted(new, key=lambda i: i.key, reverse=True), [k for k in seen if k not in published])


def by_days(start: datetime, days: int, until: datetime) -> list[Window]:
    step, windows = timedelta(days=days), []
    while start <= until:
        windows.append((start, start + step))
        start += step
    return windows


def by_month(start: datetime, until: datetime) -> list[Window]:
    windows = []
    while start <= until:
        end = datetime(start.year + start.month // 12, start.month % 12 + 1, 1, tzinfo=UTC)
        windows.append((start, end))
        start = end
    return windows


def plan_windows(windows: list[Window], seen: dict[str, str], now: datetime,
                 settle: timedelta, lookback: timedelta | None = None, prefix: str = "") -> Plan:
    """Plan date ranges for sources that are queried by time.

    A range is read again on every run until `settle` after it ends, then once more in full.
    Before that, a rerun starts `lookback` before the last successful fetch, so an outage of
    any length is covered. Without a lookback the whole range is read every time.
    """
    items = []
    for start, end in reversed(windows):
        key = f"{prefix}{start:%Y-%m-%d}"
        last = seen.get(key)
        if last == FINAL:
            continue
        if end + settle <= now:
            items.append(Item(key, FINAL, start, end))
        else:
            since = max(start, datetime.fromisoformat(last) - lookback) if last and lookback else start
            items.append(Item(key, now.isoformat(), since, end))
    return Plan(items)
