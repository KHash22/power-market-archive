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
        if success is None or success < now - source.max_silence:
            since = f"No successful run since {_utc(success)}." if success else "No successful run is recorded."
            detail = f"{since} {_limit(source.max_silence)}"
            if error := store.last_error(source.name):
                detail += f" Latest error: `{error}`"
            problems.append(Problem(f"Data source failing: {source.name}", detail))

        if source.watch and source.max_lag is not None:
            newest = _newest(store, source.watch)
            if newest is None or newest < now - source.max_lag:
                age = f"The newest data is from {_utc(newest)}." if newest else "No data is stored."
                problems.append(Problem(f"Data out of date: {source.name}", f"{age} {_limit(source.max_lag)}"))

    size = store.size_bytes()
    if size > WARN_MB * MB:
        problems.append(Problem(
            "Database nearly full",
            f"The database is {size / MB:.0f} MB. Warnings start at {WARN_MB} MB, "
            "and the free plan's quota is 500 MB."))
    return problems


def _newest(store, watch):
    kind, *where = watch
    return {"price": store.newest_price, "fuel": store.newest_fuel}[kind](*where)


def _utc(moment):
    return f"{moment.astimezone(UTC):%Y-%m-%d %H:%M} UTC"


def _limit(delta):
    return f"The limit is {delta.total_seconds() / 3600:g} hours."
