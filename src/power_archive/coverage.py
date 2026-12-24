"""Renders COVERAGE.md: what the database holds, as dates and counts. No prices, because the repo is public."""

from datetime import UTC, timedelta

MARKETS = {"ON": "Ontario", "GB": "Great Britain", "DE": "Germany"}  # in report order


def render(rows, now):
    lines = [
        "# Coverage",
        "",
        f"Generated on {now.astimezone(UTC):%Y-%m-%d}. Times are in UTC. "
        '"Present" is the share of expected intervals stored between the first and last.',
    ]
    for market, title in MARKETS.items():
        found = [row for row in rows if row.market == market]
        if found:
            lines += ["", f"## {title} ({market})", "",
                      "| Series | Location | Resolution | First | Last | Rows | Present |",
                      "|---|---|---|---|---|---:|---:|"]
            lines += map(_line, sorted(found, key=lambda row: (row.name, row.location, row.minutes)))
    return "\n".join(lines) + "\n"


def _line(row):
    step = f"{row.minutes // 60} h" if row.minutes % 60 == 0 else f"{row.minutes} min"
    return (f"| {row.name} | {row.location} | {step} | {_utc(row.first)} | {_utc(row.last)} "
            f"| {row.rows:,} | {_present(row)} |")


def _present(row):
    # Rounding absorbs clock changes, when a local-time block is an hour longer or shorter.
    expected = round((row.last - row.first) / timedelta(minutes=row.minutes)) + 1
    # Rounded down, so a series with a gap never shows as 100%.
    return f"{row.rows * 1000 // expected / 10:.1f}%"


def _utc(moment):
    return f"{moment.astimezone(UTC):%Y-%m-%d %H:%M}"
