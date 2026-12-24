from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest
from conftest import utc

from power_archive.health import Problem, check

NOW = utc(2026, 12, 24, 12, 0)
MB = 1024 * 1024


@dataclass
class Source:
    name: str = "ieso_rt_zones"
    max_silence: timedelta = timedelta(hours=6)
    watch: tuple | None = None
    max_lag: timedelta | None = None


class Store:
    """Answers the questions check() asks, from plain dictionaries."""

    def __init__(self, success=NOW, prices=None, fuels=None, size=100 * MB, error=None, first=utc(2026, 10, 1)):
        self.error, self.first = error, first
        self.success, self.prices, self.fuels, self.size = success, prices or {}, fuels or {}, size

    def last_success(self, source):
        return self.success.get(source) if isinstance(self.success, dict) else self.success

    def first_run(self, source):
        return self.first

    def last_error(self, source):
        return self.error

    def stalest_price(self, market, products, only=None, without=()):
        return self.prices.get((market, products, *(only or ()), *(f"not {name}" for name in without)))

    def stalest_fuel(self, market, forecast=False, without=()):
        return self.fuels.get(f"{market} forecast" if forecast else market)

    def size_bytes(self):
        return self.size


PRICES = Source(watch=("price", "ON", "real_time"), max_lag=timedelta(hours=6))
FUELS = Source(name="elexon_generation", watch=("fuel", "GB"), max_lag=timedelta(hours=36))
FORECAST = Source(name="elexon_availability", watch=("fuel", "GB", {"forecast": True}), max_lag=timedelta(0))


def test_nothing_to_report_when_all_is_well():
    store = Store(prices={("ON", "real_time"): utc(2026, 12, 24, 11)}, fuels={"GB": utc(2026, 12, 24, 1)})
    assert check(store, [PRICES, FUELS], NOW) == []


def test_a_source_with_no_recent_success_is_failing():
    (problem,) = check(Store(success=utc(2026, 12, 24, 5, 59)), [Source()], NOW)
    assert problem == Problem("Data source failing: ieso_rt_zones",
                              "No successful run since 2026-12-24 05:59 UTC. The limit is 6 hours.")


def test_a_failing_source_shows_its_latest_error():
    (problem,) = check(Store(success=utc(2026, 12, 23), error="2026122414: HTTPError: 503"), [Source()], NOW)
    assert problem.detail.endswith("Latest error: `2026122414: HTTPError: 503`")


def test_a_source_that_never_succeeded_is_failing_six_hours_after_its_first_run():
    (problem,) = check(Store(success=None, first=utc(2026, 12, 24, 5, 59)), [Source()], NOW)
    assert problem == Problem(
        "Data source failing: ieso_rt_zones",
        "No run has succeeded since the first at 2026-12-24 05:59 UTC. The limit is 6 hours.")


@pytest.mark.parametrize("first", [utc(2026, 12, 24, 6), utc(2026, 12, 24, 11, 59), None])
@pytest.mark.parametrize("watched", [PRICES, FORECAST])
def test_a_new_source_is_not_reported_for_its_first_failed_runs(first, watched):
    # Nothing is stored yet either, and that must not raise the other alert instead.
    assert check(Store(success=None, first=first), [watched], NOW) == []


def test_only_the_failing_source_is_reported():
    store = Store(success={"good": NOW, "bad": utc(2026, 12, 23)})
    assert [p.title for p in check(store, [Source("good"), Source("bad")], NOW)] == ["Data source failing: bad"]


def test_old_prices_are_reported_even_when_runs_succeed():
    (problem,) = check(Store(prices={("ON", "real_time"): utc(2026, 12, 24, 5)}), [PRICES], NOW)
    assert problem == Problem("Data out of date: ieso_rt_zones",
                              "At least one series has nothing after 2026-12-24 05:00 UTC. The limit is 6 hours.")


def test_old_fuel_data_is_reported():
    (problem,) = check(Store(fuels={"GB": utc(2026, 12, 22, 23)}), [FUELS], NOW)
    assert problem == Problem("Data out of date: elexon_generation",
                              "At least one series has nothing after 2026-12-22 23:00 UTC. The limit is 36 hours.")


def test_missing_data_is_reported_six_hours_after_the_first_run():
    (problem,) = check(Store(first=utc(2026, 12, 24, 5, 59)), [PRICES], NOW)
    assert problem == Problem("Data out of date: ieso_rt_zones", "No data is stored. The limit is 6 hours.")


def test_a_forecast_must_stay_ahead_of_now():
    assert check(Store(fuels={"GB forecast": utc(2026, 12, 24, 13)}), [FORECAST], NOW) == []
    (problem,) = check(Store(fuels={"GB forecast": utc(2026, 12, 24, 11)}), [FORECAST], NOW)
    assert problem == Problem("Data out of date: elexon_availability",
                              "At least one series has nothing after 2026-12-24 11:00 UTC. It should be ahead of now.")


def test_sources_of_the_same_product_are_told_apart_by_location():
    # The Ontario-wide price and the zone prices are the same product. Fresh ones used to hide stale ones.
    ontario = Source("ontario", watch=("price", "ON", "real_time", {"only": ["ONTARIO"]}), max_lag=timedelta(hours=6))
    zones = Source("zones", watch=("price", "ON", "real_time", {"without": ["ONTARIO"]}), max_lag=timedelta(hours=6))
    store = Store(prices={("ON", "real_time", "ONTARIO"): NOW, ("ON", "real_time", "not ONTARIO"): utc(2026, 12, 23)})
    assert [p.title for p in check(store, [ontario, zones], NOW)] == ["Data out of date: zones"]


@pytest.mark.parametrize("source", [
    Source(watch=None, max_lag=timedelta(hours=6)),
    Source(watch=("price", "ON", "real_time"), max_lag=None),
])
def test_freshness_is_skipped_without_both_a_watch_and_a_limit(source):
    assert check(Store(), [source], NOW) == []


def test_exactly_at_the_limits_is_still_fine():
    six_hours_ago = NOW - timedelta(hours=6)
    store = Store(success=six_hours_ago, prices={("ON", "real_time"): six_hours_ago}, size=400 * MB)
    assert check(store, [PRICES], NOW) == []


def test_times_are_reported_in_utc_whatever_zone_the_database_uses():
    eastern = timezone(timedelta(hours=-5))
    (problem,) = check(Store(success=datetime(2026, 12, 24, 0, 30, tzinfo=eastern)), [Source()], NOW)
    assert "2026-12-24 05:30 UTC" in problem.detail


def test_a_large_database_is_reported_with_its_size():
    (problem,) = check(Store(size=412 * MB), [], NOW)
    assert problem == Problem(
        "Database nearly full",
        "The database is 412 MB. Warnings start at 400 MB, and the free plan's quota is 500 MB.")


def test_titles_do_not_change_between_runs():
    def titles(hour, size):
        store = Store(success=utc(2026, 12, 23), prices={("ON", "real_time"): utc(2026, 12, 23, hour)}, size=size)
        return [p.title for p in check(store, [PRICES], NOW + timedelta(hours=hour))]

    assert titles(1, 401 * MB) == titles(5, 430 * MB) == [
        "Data source failing: ieso_rt_zones", "Data out of date: ieso_rt_zones", "Database nearly full"]
