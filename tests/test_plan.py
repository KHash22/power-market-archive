from datetime import timedelta

import pytest
from conftest import utc

from power_archive.model import FINAL
from power_archive.plan import by_days, by_month, plan_listing, plan_windows, read_listing

NOW = utc(2026, 12, 24, 12)
DAY = timedelta(days=1)

LISTING = """
<a href="PUB_Rt.xml">PUB_Rt.xml</a>     24-Dec-2026 13:50  2.7K  Report
<a href="PUB_Rt_2026091516.xml">PUB_Rt_2026091516.xml</a>     25-Sep-2026 10:56  2.8K  Report
<a href="PUB_Rt_2026091516_v12.xml">PUB_Rt_2026091516_v12.xml</a> 25-Sep-2026 10:56  2.8K  Report
<a href="PUB_Rt_2026091517.xml">PUB_Rt_2026091517.xml</a>     15-Sep-2026 17:01  2.8K  Report
<a href="PUB_RtOther_2026091517.xml">PUB_RtOther_2026091517.xml</a>  15-Sep-2026 17:01  2.8K  Report
"""


def test_listing_gives_each_file_its_published_time():
    assert read_listing(LISTING, "Rt") == {
        "2026091516": "25-Sep-2026 10:56", "2026091517": "15-Sep-2026 17:01"}


def test_an_unreadable_listing_is_an_error_not_an_empty_plan():
    # Otherwise a changed page layout would look like "everything was deleted".
    with pytest.raises(ValueError, match="Rt"):
        read_listing("<html>maintenance</html>", "Rt")


def test_new_and_revised_files_are_fetched_newest_first():
    published = {"01": "a", "02": "b2", "03": "c"}
    plan = plan_listing(published, seen={"01": "a", "02": "b1"})
    assert [(i.key, i.version) for i in plan.items] == [("03", "c"), ("02", "b2")]


def test_deleted_files_are_forgotten():
    assert plan_listing({"02": "b"}, seen={"01": "a", "02": "b"}).gone == ["01"]


def test_windows_cover_the_range_without_holes():
    weeks = by_days(utc(2026, 12, 1), 7, NOW)
    assert weeks[0][0] == utc(2026, 12, 1) and weeks[-1] == (utc(2026, 12, 22), utc(2026, 12, 29))
    assert all(a[1] == b[0] for a, b in zip(weeks, weeks[1:]))
    months = by_month(utc(2026, 11, 1), utc(2027, 1, 1))
    assert months == [(utc(2026, 11, 1), utc(2026, 12, 1)), (utc(2026, 12, 1), utc(2027, 1, 1)),
                      (utc(2027, 1, 1), utc(2027, 2, 1))]


def windows(seen, now=NOW):
    spans = by_days(utc(2026, 12, 8), 7, now)
    return plan_windows(spans, seen, now, settle=3 * DAY, lookback=2 * DAY).items


def test_first_run_fetches_every_window_in_full_newest_first():
    items = windows({})
    assert [i.key for i in items] == ["2026-12-22", "2026-12-15", "2026-12-08"]
    assert items[0].start == utc(2026, 12, 22) and items[0].version == NOW.isoformat()
    assert items[2].version == FINAL


def test_a_settled_window_is_not_fetched_again():
    assert "2026-12-08" not in [i.key for i in windows({"2026-12-08": FINAL})]


def test_an_open_window_resumes_from_the_last_fetch_not_from_now():
    # The job was down for days: everything since the last success is fetched.
    seen = {"2026-12-22": utc(2026, 12, 27).isoformat()}
    item = windows(seen, now=utc(2026, 12, 28, 12))[0]
    assert item.key == "2026-12-22" and item.start == utc(2026, 12, 25)


def test_a_window_is_read_in_full_once_more_when_it_settles():
    seen = {"2026-12-08": utc(2026, 12, 14).isoformat()}
    item = next(i for i in windows(seen) if i.key == "2026-12-08")
    assert (item.start, item.version) == (utc(2026, 12, 8), FINAL)
