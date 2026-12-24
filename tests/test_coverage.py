from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from conftest import utc

from power_archive.coverage import render

NOW = utc(2026, 12, 24, 12, 0)


@dataclass
class Row:
    market: str = "ON"
    name: str = "real_time"
    location: str = "ONTARIO"
    minutes: int = 5
    first: datetime = utc(2026, 12, 1)
    last: datetime = utc(2026, 12, 1, 0, 45)
    rows: int = 10


def cells(row):
    """The cells of the one table row this produces."""
    return [cell.strip() for cell in render([row], NOW).splitlines()[-1].strip("|").split("|")]


def present(**fields):
    return cells(Row(**fields))[-1]


def test_a_row_shows_its_dates_and_counts():
    assert cells(Row(rows=9)) == [
        "real_time", "ONTARIO", "5 min", "2026-12-01 00:00", "2026-12-01 00:45", "9", "90.0%"]


def test_the_whole_report():
    rows = [Row(market="GB", name="day_ahead", location="GB", minutes=60, last=utc(2026, 12, 1, 9)), Row()]
    assert render(rows, NOW) == """\
# Coverage

Generated on 2026-12-24. Times are in UTC. "Present" is the share of expected intervals stored between the first and last.

## Ontario (ON)

| Series | Location | Resolution | First | Last | Rows | Present |
|---|---|---|---|---|---:|---:|
| real_time | ONTARIO | 5 min | 2026-12-01 00:00 | 2026-12-01 00:45 | 10 | 100.0% |

## Great Britain (GB)

| Series | Location | Resolution | First | Last | Rows | Present |
|---|---|---|---|---|---:|---:|
| day_ahead | GB | 1 h | 2026-12-01 00:00 | 2026-12-01 09:00 | 10 | 100.0% |
"""


def test_markets_and_rows_keep_the_same_order_whatever_the_database_returns():
    rows = [Row(market="DE"), Row(location="WEST"), Row(market="GB"), Row(name="day_ahead"), Row(location="EAST")]
    report = render(rows, NOW)
    assert report == render(rows[::-1], NOW)
    assert [line for line in report.splitlines() if line.startswith("## ")] == [
        "## Ontario (ON)", "## Great Britain (GB)", "## Germany (DE)"]
    assert report.index("day_ahead") < report.index("EAST") < report.index("WEST")


def test_a_single_interval_is_complete():
    assert present(last=utc(2026, 12, 1), rows=1) == "100.0%"


def test_one_missing_interval_never_rounds_up_to_complete():
    first = utc(2026, 1, 1)
    last = first + timedelta(minutes=5 * 99_999)
    assert present(first=first, last=last, rows=100_000) == "100.0%"
    assert present(first=first, last=last, rows=99_999) == "99.9%"


def test_large_counts_are_readable():
    assert cells(Row(last=utc(2026, 12, 31), rows=1234567))[5] == "1,234,567"


def test_german_blocks_are_complete_across_both_clock_changes():
    # Local midnight is 23:00 UTC in winter and 22:00 UTC in summer. Six blocks a day, always.
    winter, summer, winter_again = utc(2026, 3, 1, 23), utc(2026, 7, 1, 22), utc(2026, 12, 1, 23)
    assert present(minutes=240, first=winter, last=summer, rows=122 * 6 + 1) == "100.0%"
    assert present(minutes=240, first=summer, last=winter_again, rows=153 * 6 + 1) == "100.0%"


def test_times_are_shown_in_utc_whatever_zone_the_database_uses():
    eastern = timezone(timedelta(hours=-5))
    row = cells(Row(first=datetime(2026, 11, 30, 19, tzinfo=eastern)))
    assert row[3] == "2026-12-01 00:00"


def test_an_empty_database_still_gives_a_dated_report():
    assert "Generated on 2026-12-24" in render([], NOW)


def test_a_new_day_always_changes_the_report():
    assert render([Row()], NOW) != render([Row()], NOW + timedelta(days=1))
