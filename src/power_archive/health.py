"""Decides which problems deserve an alert."""

from dataclasses import dataclass
from datetime import UTC

MB = 1024 * 1024  # as Postgres and the Supabase dashboard count it
WARN_MB = 400


@dataclass(frozen=True)
class Problem:
    title: str  # identifies the alert, so it must not change from run to run
    detail: str


def check(store, sources, now):
    problems = []
    for source in sources:
        success = store.last_success(source.name)
        # Until a source has its first success, or its first data, the clock starts at its first run.
        first = store.first_run(source.name) or now
        if (success or first) < now - source.max_silence:
            since = f"No successful run since {_utc(success)}." if success else (
                f"No run has succeeded since the first at {_utc(first)}.")
            detail = f"{since} {_limit(source.max_silence)}"
            if error := store.last_error(source.name):
                detail += f" Latest error: `{error}`"
            problems.append(Problem(f"Data source failing: {source.name}", detail))

        if source.watch and source.max_lag is not None:
            newest = _newest(store, source.watch)
            detail = None
            if newest is None and first < now - source.max_silence:
                detail = f"No data is stored. {_limit(source.max_silence)}"
            elif newest and newest < now - source.max_lag:
                detail = f"At least one series has nothing after {_utc(newest)}. {_limit(source.max_lag)}"
            if detail:
                problems.append(Problem(f"Data out of date: {source.name}", detail))

    size = store.size_bytes()
    if size > WARN_MB * MB:
        problems.append(Problem(
            "Database nearly full",
            f"The database is {size / MB:.0f} MB. Warnings start at {WARN_MB} MB, "
            "and the free plan's quota is 500 MB."))
    return problems


def _newest(store, watch):
    kind, *where = watch
    options = where.pop() if isinstance(where[-1], dict) else {}
    return {"price": store.stalest_price, "fuel": store.stalest_fuel}[kind](*where, **options)


def _utc(moment):
    return f"{moment.astimezone(UTC):%Y-%m-%d %H:%M} UTC"


def _limit(delta):
    if not delta:
        return "It should be ahead of now."
    return f"The limit is {delta.total_seconds() / 3600:g} hours."
