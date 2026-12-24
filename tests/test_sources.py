"""Listing and downloading: what each provider is asked for, and when."""

import itertools
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from conftest import utc

from power_archive.model import FINAL, Item, NotPublished
from power_archive.registry import all_sources, reserve_nodes
from power_archive.sources import elexon, ieso, neso, regelleistung, smard

NOW = utc(2026, 12, 24, 12)


class FakeHttp:
    """Answers from a table of URL fragments and remembers every request."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def get(self, url, params=None, lane="", gap=0.0):
        self.calls.append((url, params or {}, lane, gap))
        text = url + json.dumps(params or {})
        for fragment, body in self.answers.items():
            if fragment in text:
                return body if isinstance(body, bytes) else json.dumps(body).encode()
        raise AssertionError(f"unexpected request {text}")


def named(sources, name):
    return next(s for s in sources if s.name == name)


def test_every_source_has_a_unique_name_and_a_freshness_limit():
    sources = all_sources(FakeHttp({}))
    names = [s.name for s in sources]
    assert len(names) == len(set(names)) == 24
    # Only finished auctions and finished history have nothing to watch.
    unwatched = {s.name for s in sources if s.watch is None}
    assert unwatched == {"ieso_generators_monthly", "ieso_capacity", "neso_balancing_reserve_old",
                         "neso_response_old", "neso_stor", "neso_capacity"}
    limits = {"elexon_availability": (timedelta(0),)}  # a forecast has to stay ahead of now
    assert all(s.max_lag in limits.get(s.name, (timedelta(hours=6), timedelta(hours=36))) for s in sources if s.watch)


def test_reserve_nodes_match_the_prd():
    assert reserve_nodes() == ("RICHVIEW-230.REFERENCE:LMP", "NEXTSTAR-LT.T12", "PARRYSOUND-LT.T12",
                               "LAKESUPERIOR-LT.STG1")


# --- IESO

def listing(report, *entries):
    return "".join(f'<a href="PUB_{report}_{key}.xml">PUB_{report}_{key}.xml</a>  {stamp}  2K\n'
                   for key, stamp in entries).encode()


class Mirrors:
    """IESO's two servers: `behind` has not received the newest version yet. Requests alternate between them."""

    def __init__(self, report, ahead, behind):
        self.report, self.servers, self.calls = report, itertools.cycle([ahead, behind]), []

    def get(self, url, params=None, lane="", gap=0.0):
        files, name = next(self.servers), url.rpartition("/")[2]
        self.calls.append(name)
        if not name:
            return "".join(f'<a href="{f}">{f}</a>  {stamp}  2K\n' for f, (stamp, _) in files.items()).encode()
        if name not in files:
            response = requests.Response()
            response.status_code = 404
            raise requests.HTTPError("404 Not Found", response=response)
        return files[name][1]


def rt_ontario(price):
    return f"""<Document><DocBody><DeliveryDate>2026-12-24</DeliveryDate><DeliveryHour>14</DeliveryHour>
        <ZonalPrice><Interval>1</Interval><LmpCap>{price}</LmpCap><LossPriceCap/><CongPriceCap/></ZonalPrice>
        </DocBody></Document>""".encode()


def test_ieso_reads_the_numbered_file_and_leaves_it_for_later_if_a_mirror_lacks_it():
    report = "RealtimeOntarioZonalPrice"
    name = f"PUB_{report}_2026122414"
    old, new = rt_ontario(1), rt_ontario(2)
    behind = {f"{name}.xml": ("24-Dec-2026 13:47", old), f"{name}_v9.xml": ("24-Dec-2026 13:47", old)}
    ahead = {f"{name}.xml": ("24-Dec-2026 13:51", new), f"{name}_v9.xml": ("24-Dec-2026 13:46", old),
             f"{name}_v10.xml": ("24-Dec-2026 13:51", new)}
    http = Mirrors(report, ahead, behind)
    source = named(ieso.sources(http, ("X",)), "ieso_rt_ontario")

    (item,) = source.plan({}, NOW).items  # listed by the mirror that is ahead
    with pytest.raises(NotPublished):  # but asked of the one that is behind, which has only the old price
        source.fetch(item)
    assert [p.price for p in source.fetch(item).prices] == [2]
    assert http.calls == ["", f"{name}_v10.xml", f"{name}_v10.xml"]
    assert source.plan({item.key: item.version}, NOW).items == []  # listed by the one that is behind


def test_ieso_files_without_a_number_are_read_by_their_plain_name(fixture):
    http = FakeHttp({"_2026122412.xml": fixture("ieso_rt_ontario.xml"),
                     "/RealtimeOntarioZonalPrice/": listing("RealtimeOntarioZonalPrice", ("2026122412", "24-Dec-2026 11:55"))})
    source = named(ieso.sources(http, ("X",)), "ieso_rt_ontario")
    (item,) = source.plan({}, NOW).items
    assert len(source.fetch(item).prices) == 12
    assert http.calls[-1][0] == (
        "https://reports-public.ieso.ca/public/RealtimeOntarioZonalPrice/PUB_RealtimeOntarioZonalPrice_2026122412.xml")


def test_other_ieso_download_errors_are_still_errors():
    class Broken(Mirrors):
        def get(self, url, **kwargs):
            response = requests.Response()
            response.status_code = 503
            raise requests.HTTPError("503", response=response)
    source = named(ieso.sources(Broken("", {}, {}), ("X",)), "ieso_rt_ontario")
    with pytest.raises(requests.HTTPError):
        source.fetch(Item("2026122414", "v10"))


def test_adding_a_reserve_node_reads_the_files_again():
    http = FakeHttp({"/RealtimeORLMP/": listing("RealtimeORLMP", ("2026122412", "24-Dec-2026 11:55"))})
    (before,) = named(ieso.sources(http, ("A",)), "ieso_rt_reserve").plan({}, NOW).items
    same = named(ieso.sources(http, ("A",)), "ieso_rt_reserve").plan({before.key: before.version}, NOW)
    more = named(ieso.sources(http, ("A", "B")), "ieso_rt_reserve").plan({before.key: before.version}, NOW)
    assert (len(same.items), len(more.items)) == (0, 1)


def test_monthly_generator_files_cover_2024_up_to_last_month():
    stamps = [(m, "01-Jan-2026 06:01") for m in ("202312", "202401", "202611", "202612")]
    http = FakeHttp({"/GenOutputCapabilityMonth/": listing("GenOutputCapabilityMonth", *stamps)})
    items = named(ieso.sources(http, ("A",)), "ieso_generators_monthly").plan({}, NOW).items
    assert [i.key for i in items] == ["202611", "202401"]


# --- Elexon

def test_elexon_windows_fit_the_seven_day_limit():
    http = FakeHttp({"": {"data": []}})
    for source in elexon.sources(http)[:2]:
        plan = source.plan({}, NOW)
        assert all(i.end - i.start == timedelta(days=7) for i in plan.items)
        source.fetch(plan.items[1])
    (_, intraday, *_), (_, output, *_) = http.calls
    assert (intraday["from"], intraday["to"]) == ("2026-12-14T00:00Z", "2026-12-20T23:30Z")
    assert (output["settlementDateFrom"], output["settlementDateTo"]) == ("2026-12-14", "2026-12-20")


def test_elexon_history_starts_where_the_data_does():
    intraday, output, available = elexon.sources(FakeHttp({}))
    assert intraday.plan({}, NOW).items[-1].start == utc(2016, 9, 12)
    assert output.plan({}, NOW).items[-1].start == utc(2024, 1, 1)
    assert available.plan({}, NOW).items[-1].start == utc(2024, 1, 1)


def test_availability_uses_the_forecast_made_two_days_ahead():
    http = FakeHttp({"": {"data": []}})
    source = elexon.sources(http)[2]
    plan = source.plan({}, NOW)
    assert (plan.items[0].start, plan.items[0].version) == (utc(2026, 12, 26), NOW.isoformat())
    assert (plan.items[1].start, plan.items[1].version) == (utc(2026, 12, 25), FINAL)
    source.fetch(plan.items[1])
    assert http.calls[0][1]["publishTime"] == "2026-12-23T23:59Z"


# --- NESO

UID = "596f29ac-0387-4ba4-a6d3-95c243140707"


def package(*resources):
    return {"result": {"resources": [{"name": n, "id": UID, "last_modified": m} for n, m in resources]}}


def test_neso_reads_archives_once_and_the_live_file_every_time():
    http = FakeHttp({"datapackage_show": package(
        ("neso_response-reserve_results_summary", "2026-04-15"), ("neso_response-reserve_daily_results_summary", "x"),
        ("neso_response-reserve_results_by_unit", "x"), ("neso_response-reserve_results_summary_fy2025_(archive)", "2026-04-15"))})
    source = named(neso.sources(http), "neso_auctions")
    first = {i.key: i.version for i in source.plan({}, NOW).items}
    assert set(first) == {"neso_response-reserve_results_summary", "neso_response-reserve_results_summary_fy2025_(archive)"}
    later = NOW + timedelta(hours=1)
    (item,) = source.plan(first, later).items
    assert item.key == "neso_response-reserve_results_summary" and item.start == NOW - timedelta(days=10)


def test_neso_fails_loudly_if_its_file_is_renamed():
    http = FakeHttp({"datapackage_show": package(("something_else", "x"))})
    with pytest.raises(ValueError, match="neso_auctions"):
        named(neso.sources(http), "neso_auctions").plan({}, NOW)


def row(n):
    return {"auctionProduct": "PBR", "serviceType": "Balancing Reserve", "clearingPrice": 1,
            "deliveryStart": (utc(2026, 1, 1) + n * timedelta(minutes=30)).isoformat()[:19]}


def test_neso_pages_through_a_whole_file(monkeypatch):
    monkeypatch.setattr(neso, "PAGE", 2)
    http = FakeHttp({"datapackage_show": package(("neso_response-reserve_results_summary", "x")),
                     '"offset": 0': {"result": {"records": [row(0), row(1)]}},
                     '"offset": 2': {"result": {"records": [row(2)]}}})
    source = named(neso.sources(http), "neso_auctions")
    assert len(source.fetch(source.plan({}, NOW).items[0]).prices) == 3


def test_neso_asks_only_for_recent_rows_after_the_first_time():
    http = FakeHttp({"datapackage_show": package(("neso_response-reserve_results_summary", "x")),
                     "datastore_search_sql": {"result": {"records": [row(0)]}}})
    source = named(neso.sources(http), "neso_auctions")
    seen = {"neso_response-reserve_results_summary": NOW.isoformat()}
    source.fetch(source.plan(seen, NOW).items[0])
    _, params, lane, gap = http.calls[-1]
    assert """WHERE "deliveryStart" >= '2026-12-14T12:00:00'""" in params["sql"]
    assert (lane, gap) == ("neso-data", 30)  # NESO asks for at most two data requests a minute


# --- SMARD

def test_smard_reads_whole_weeks_from_the_published_index():
    weeks = [int(utc(2026, 12, day, 23).timestamp() * 1000) for day in (6, 13, 20)]
    point = int(utc(2026, 12, 20, 23).timestamp() * 1000)
    http = FakeHttp({"index_quarterhour.json": {"timestamps": weeks},
                     f"_{weeks[2]}.json": {"series": [[point, 50.0]]}})
    source = smard.sources(http)[0]
    seen = {i.key: i.version for i in source.plan({}, NOW).items}
    assert list(seen.values()).count(FINAL) == 1
    newest = source.plan(seen, NOW + timedelta(days=1)).items[0]
    assert len(source.fetch(newest).prices) == 1


def test_smard_generation_starts_in_2024():
    weeks = [int(utc(2023, 12, day, 23).timestamp() * 1000) for day in (24, 31)]
    http = FakeHttp({"index_hour.json": {"timestamps": weeks}})
    items = smard.sources(http)[1].plan({}, NOW).items
    assert len(items) == 12 and {i.start for i in items} == {utc(2023, 12, 31, 23)}


# --- regelleistung.net

def test_reserve_results_are_read_by_year_then_month_then_day():
    # The site only serves whole years, whole finished months and single days.
    items = regelleistung.sources(FakeHttp({}))[0].plan({}, NOW).items
    keys = [i.key for i in items]
    assert keys[:2] == ["day:2026-12-25", "day:2026-12-24"]
    assert {k for k in keys if k.startswith("year")} == {f"year:{y}-01-01" for y in range(2021, 2026)}
    assert {k for k in keys if k.startswith("month")} == {f"month:2026-{m:02}-01" for m in range(1, 12)}


def test_a_day_is_read_once():
    source = regelleistung.sources(FakeHttp({}))[0]
    seen = {i.key: i.version for i in source.plan({}, NOW).items}
    assert set(seen.values()) == {FINAL}
    assert [i.key for i in source.plan(seen, NOW + timedelta(days=1)).items] == ["day:2026-12-26"]


def test_reserve_file_names_carry_an_inclusive_range():
    http = FakeHttp({"": b""})
    source = regelleistung.sources(http)[1]
    items = {i.key: i for i in source.plan({}, NOW).items}
    for key in ("day:2026-12-25", "month:2026-02-01", "year:2025-01-01"):
        with pytest.raises(NotPublished):
            source.fetch(items[key])
    assert [urlsplit(c[0]).path.rsplit("aFRR_")[1] for c in http.calls] == [
        "2026-12-25_2026-12-25.xlsx", "2026-02-01_2026-02-28.xlsx", "2025-01-01_2025-12-31.xlsx"]
    assert parse_qs(urlsplit(http.calls[0][0]).query) == {}
