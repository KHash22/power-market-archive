"""Deciding what to fetch: compare what a source publishes with what is already stored."""

import re
from datetime import UTC, datetime, timedelta

from .model import FINAL, Item, Plan

Window = tuple[datetime, datetime]


def read_listing(html: str, report: str) -> dict[str, str]:
    """Map each dated file of an IESO report to its published version, such as "v12".

    IESO reissues files with corrected prices and numbers every issue. The listing comes from two
    mirrors that show times a minute or two apart, so a time only counts for a file with no number.
    """
    found = re.findall(rf'href="PUB_{re.escape(report)}_(\d+)(?:_v(\d+))?\.\w+">[^<]*</a>\s+(\S+ \S+)', html)
    if not found:
        raise ValueError(f"no {report} files found in the listing page")
    newest: dict[str, tuple[int, str]] = {}
    for key, number, time in found:
        newest[key] = max(newest.get(key, (0, "")), (int(number or 0), time))
    return {key: f"v{number}" if number else time for key, (number, time) in newest.items()}


def plan_listing(published: dict[str, str], seen: dict[str, str]) -> Plan:
    new = [Item(key, version) for key, version in published.items() if _is_news(version, seen.get(key))]
    new.sort(key=lambda i: i.key, reverse=True)
    # From both ends in turn: the newest are wanted first, and the oldest are the next to be deleted.
    items = [new.pop(-(n % 2)) for n in range(len(new))]
    # Only files older than the whole listing were deleted. A newer one is just missing from this mirror.
    return Plan(items, [k for k in seen if k < min(published)])


def _is_news(version: str, seen: str | None) -> bool:
    """A lower number isn't: it comes from a mirror that is behind the one read before."""
    new, old = (re.fullmatch(r"v(\d+)(.*)", text or "") for text in (version, seen))
    if new and old and new[2] == old[2]:
        return int(new[1]) > int(old[1])
    return version != seen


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
