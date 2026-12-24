import io
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import openpyxl
import pytest
from conftest import utc

from power_archive.model import Item, NotPublished
from power_archive.sources import elexon, neso, regelleistung, smard


def js(value):
    return json.dumps(value).encode()


# --- Elexon

def test_intraday_index_uses_apx_only():
    # N2EX reports zero price and volume in this feed, so it is not a real price.
    body = js({"data": [
        {"startTime": "2026-12-22T02:00:00Z", "dataProvider": "APXMIDP", "price": 139.46, "volume": 3123.05},
        {"startTime": "2026-12-22T02:00:00Z", "dataProvider": "N2EXMIDP", "price": 0.0, "volume": 0.0}]})
    (row,) = elexon.parse_intraday(body).prices
    assert (row.series.market, row.series.product, row.series.location) == ("GB", "intraday_index", "GB")
    assert (row.starts_at, row.price, row.series.minutes) == (utc(2026, 12, 22, 2), D("139.46"), 30)


def test_intraday_index_drops_periods_with_no_trades():
    body = js({"data": [{"startTime": "2026-12-22T02:00:00Z", "dataProvider": "APXMIDP", "price": 0.0, "volume": 0.0}]})
    assert elexon.parse_intraday(body).prices == []


def half(hour, minute, fuel, mw):
    return {"startTime": f"2026-12-22T{hour:02}:{minute:02}:00Z", "fuelType": fuel, "generation": mw}


def test_generation_is_averaged_to_whole_hours():
    body = js({"data": [half(0, 0, "CCGT", 100), half(0, 30, "CCGT", 200), half(1, 0, "CCGT", 300)]})
    (row,) = elexon.parse_generation(body).fuels
    assert (row.market, row.fuel, row.starts_at, row.output_mw) == ("GB", "ccgt", utc(2026, 12, 22), 150)


def test_a_half_hour_with_every_generator_at_zero_was_not_published():
    # Elexon now and then reports 0 MW for every generator at once, while the interconnectors still have readings.
    zeros = [half(0, 30, "CCGT", 0), half(0, 30, "WIND", 0), half(0, 30, "INTFR", 2630)]
    good = [half(0, 0, "CCGT", 100), half(0, 0, "WIND", 0)]
    assert {f.fuel: f.output_mw for f in elexon.parse_generation(js({"data": good + zeros})).fuels} == {
        "ccgt": 100, "wind": 0}
    both = [{**row, "startTime": "2026-12-22T00:00:00Z"} for row in zeros] + zeros
    assert elexon.parse_generation(js({"data": both})).fuels == []


def test_an_hour_is_not_stored_until_both_halves_are_there():
    # Otherwise the newest hour would be written from its first half alone.
    body = js({"data": [half(0, 0, "CCGT", 0), half(1, 0, "CCGT", 100)]})
    assert elexon.parse_generation(body).fuels == []


def test_one_fuel_at_zero_is_a_real_reading():
    body = js({"data": [half(0, m, fuel, mw) for m in (0, 30) for fuel, mw in (("CCGT", 100), ("COAL", 0))]})
    assert {f.fuel: f.output_mw for f in elexon.parse_generation(body).fuels} == {"ccgt": 100, "coal": 0}


def test_interconnectors_are_not_generators():
    body = js({"data": [half(0, 0, "INTFR", 1), half(0, 30, "INTFR", 1)]})
    assert elexon.parse_generation(body).fuels == []


def test_availability_covers_the_local_day():
    def body(*days):
        return js({"data": [{"forecastDate": d, "fuelType": "CCGT", "outputUsable": 27592} for d in days]})
    summer = elexon.parse_availability(body("2026-07-01", "2026-07-02"), date(2026, 7, 1)).fuels
    assert len(summer) == 24 and summer[0].starts_at == utc(2026, 6, 30, 23)
    assert summer[0].available_mw == 27592 and summer[0].output_mw is None
    assert len(elexon.parse_availability(body("2026-10-25"), date(2026, 10, 25)).fuels) == 25
    assert len(elexon.parse_availability(body("2026-03-29"), date(2026, 3, 29)).fuels) == 23


@pytest.mark.parametrize("day, asked", [
    pytest.param((2024, 2, 3), "2024-02-01T23:59Z", id="winter"),
    pytest.param((2024, 6, 10), "2024-06-08T22:59Z", id="summer"),
    # London moves to summer time on 31 March 2024, so its midnight is an hour earlier from 1 April.
    pytest.param((2024, 4, 1), "2024-03-30T23:59Z", id="last winter midnight"),
    pytest.param((2024, 4, 2), "2024-03-31T22:59Z", id="first summer midnight"),
    # It moves back on 27 October 2024.
    pytest.param((2024, 10, 28), "2024-10-26T22:59Z", id="last summer midnight"),
    pytest.param((2024, 10, 29), "2024-10-27T23:59Z", id="first winter midnight")])
def test_availability_is_the_last_forecast_before_london_midnight(day, asked):
    # A forecast made after midnight in London starts a day later, so it lacks the day that is wanted.
    class Http:
        def get(self, url, params):
            self.asked = params["publishTime"]
            return js({"data": []})
    http, start = Http(), datetime(*day, tzinfo=UTC)
    elexon.sources(http)[2].fetch(Item("day", "v", start, start + timedelta(days=1)))
    assert http.asked == asked


# --- NESO

def test_day_ahead_periods_are_utc_on_the_stated_date():
    rows = [{"Date": "2026-12-25", "Delivery Period": "00:00 - 01:00", "Price": 50.5},
            {"Date": "2026-12-25", "Delivery Period": "23:00 - 00:00", "Price": "60.25"},
            {"Date": "2026-12-25", "Delivery Period": "05:00 - 06:00", "Price": None}]
    a, b = neso.parse_day_ahead(rows).prices
    assert (a.starts_at, a.price) == (utc(2026, 12, 25, 0), D("50.5"))
    assert (b.starts_at, b.price) == (utc(2026, 12, 25, 23), D("60.25"))
    assert a.series.product == "day_ahead" and a.series.minutes == 60


def auction(product, service, start, end, price):
    return {"auctionProduct": product, "serviceType": service, "deliveryStart": start, "deliveryEnd": end,
            "clearingPrice": price, "clearedVolume": 10}


def test_auction_results_split_regulation_and_reserve():
    rows = [auction("DCH", "Response", "2026-12-25T19:00:00", "2026-12-25T23:00:00", -11.97),
            auction("PBR", "Balancing Reserve", "2026-12-25T22:30:00", "2026-12-25T23:00:00", 0.28)]
    a, b = neso.parse_auctions(rows).prices
    assert (a.series.product, a.series.minutes, a.price) == ("regulation_dch", 240, D("-11.97"))
    assert (b.series.product, b.series.minutes, b.starts_at) == ("reserve_pbr", 30, utc(2026, 12, 25, 22, 30))
    assert a.series.unit == "GBP/MW/h"


def test_older_response_file_has_its_own_column_names():
    rows = [{"Service": "DCH", "Delivery Start": "2021-09-15T23:00:00", "Delivery End": "2021-09-16T03:00:00",
             "Clearing Price": 17}]
    (row,) = neso.parse_old_response(rows).prices
    assert (row.series.product, row.starts_at, row.price) == ("regulation_dch", utc(2021, 9, 15, 23), D("17"))


def test_unit_level_auctions_collapse_to_one_clearing_price():
    rows = [{"Delivery Start": "2026-12-25T19:00:00", "Clearing Price": 6.16}] * 3
    (row,) = neso.parse_static_ffr(rows).prices
    assert (row.series.product, row.price) == ("regulation_sffr", D("6.16"))


def test_conflicting_clearing_prices_are_reported_not_guessed():
    rows = [{"Delivery Start": "2026-12-25T19:00:00", "Clearing Price": p} for p in (6.16, 7.0)]
    with pytest.raises(ValueError, match="clearing price"):
        neso.parse_static_ffr(rows)


def test_capacity_market_skips_auctions_not_yet_held():
    rows = [{"Auction Name": "2027-28 (T-4) Four Year Ahead Capacity Auction",
             "Clearing Price_GBP per kW per year": 65, "Total Volume of Agreements Awarded": 42830.829},
            {"Auction Name": "2027-28 (T-1) One Year Ahead Capacity Auction",
             "Clearing Price_GBP per kW per year": None, "Total Volume of Agreements Awarded": None}]
    (row,) = neso.parse_capacity(rows).auctions
    assert (row.auction, row.zone, row.season, row.starts_on, row.ends_on) == (
        "2027-28 (T-4)", "GB", "", date(2027, 10, 1), date(2028, 9, 30))
    assert (row.price, row.unit, row.cleared_mw) == (D("65"), "GBP/kW-year", D("42830.829"))


# --- SMARD

def ms(*parts):
    return int(utc(*parts).timestamp() * 1000)


def test_day_ahead_before_october_2025_is_stored_hourly():
    quarters = [[ms(2025, 9, 30, 21, m), 80.5] for m in (0, 15, 30, 45)]
    (row,) = smard.parse_day_ahead(js({"series": quarters})).prices
    assert (row.series.product, row.series.minutes, row.price) == ("day_ahead", 60, D("80.5"))


def test_day_ahead_from_october_2025_is_quarter_hourly():
    quarters = [[ms(2025, 9, 30, 22, m), 80 + m] for m in (0, 15, 30, 45)] + [[ms(2025, 9, 30, 23, 0), None]]
    rows = smard.parse_day_ahead(js({"series": quarters})).prices
    assert len(rows) == 4 and {(r.series.product, r.series.minutes) for r in rows} == {("day_ahead", 15)}
    assert rows[0].series.location == "DE-LU" and rows[0].series.currency == "EUR"


def test_german_generation():
    (row,) = smard.parse_generation(js({"series": [[ms(2026, 12, 20, 23), 4321.5], [ms(2026, 12, 21), None]]}), "gas").fuels
    assert (row.market, row.fuel, row.output_mw, row.available_mw) == ("DE", "gas", 4321.5, None)


# --- regelleistung.net

def sheet(*rows):
    book, out = openpyxl.Workbook(), io.BytesIO()
    for row in rows:
        book.active.append(row)
    book.save(out)
    return out.getvalue()


def test_fcr_uses_the_german_price():
    body = sheet(["DATE_FROM", "PRODUCTNAME", "CROSSBORDER_SETTLEMENTCAPACITY_PRICE_[EUR/MW]",
                  "GERMANY_SETTLEMENTCAPACITY_PRICE_[EUR/MW]", "TENDER_NUMBER"],
                 [datetime(2026, 12, 22), "NEGPOS_04_08", 81.9, 29.94, 1.0])
    (row,) = regelleistung.parse_fcr(body).prices
    assert (row.series.product, row.price, row.starts_at) == ("regulation_fcr", D("29.94"), utc(2026, 12, 22, 3))
    assert row.series.unit == "EUR/MW per 4h block"


def test_fcr_ignores_supplementary_tenders():
    # On 6 March 2022 a second tender for the same blocks cleared at 0. It isn't the market price.
    header = ["DATE_FROM", "TENDER_NUMBER", "PRODUCTNAME", "DE_SETTLEMENTCAPACITY_PRICE_[EUR/MW]"]
    body = sheet(header, [datetime(2022, 3, 6), 1.0, "NEGPOS_00_04", 93.0],
                 [datetime(2022, 3, 6), 2.0, "NEGPOS_00_04", 0.0])
    (row,) = regelleistung.parse_fcr(body).prices
    assert row.price == D("93.0")


def test_fcr_uses_a_second_tender_only_for_blocks_without_a_first():
    header = ["DATE_FROM", "TENDER_NUMBER", "PRODUCTNAME", "DE_SETTLEMENTCAPACITY_PRICE_[EUR/MW]"]
    day = datetime(2021, 10, 3)
    body = sheet(header, [day, 2.0, "NEGPOS_00_04", 1634.52], [day, 2.0, "NEGPOS_04_08", 7.0],
                 [day, 1.0, "NEGPOS_04_08", "-"], [day, 2.0, "NEGPOS_08_12", "-"])
    (row,) = regelleistung.parse_fcr(body).prices
    assert (row.starts_at, row.price) == (utc(2021, 10, 2, 22), D("1634.52"))


def test_afrr_keeps_average_and_marginal_by_direction():
    body = sheet(["DATE_FROM", "PRODUCT", "GERMANY_AVERAGE_CAPACITY_PRICE_[(EUR/MW)/h]",
                  "GERMANY_MARGINAL_CAPACITY_PRICE_[(EUR/MW)/h]"],
                 [datetime(2026, 7, 1), "POS_00_04", 1.33, 1.54], [datetime(2026, 7, 1), "NEG_20_24", 2, 3])
    got = {(p.series.product, p.starts_at): p.price for p in regelleistung.parse_afrr(body).prices}
    assert got == {("regulation_afrr_up_average", utc(2026, 6, 30, 22)): D("1.33"),
                   ("regulation_afrr_up_marginal", utc(2026, 6, 30, 22)): D("1.54"),
                   ("regulation_afrr_down_average", utc(2026, 7, 1, 18)): D("2"),
                   ("regulation_afrr_down_marginal", utc(2026, 7, 1, 18)): D("3")}


def test_mfrr_counts_as_reserve():
    body = sheet(["DATE_FROM", "PRODUCT", "GERMANY_AVERAGE_CAPACITY_PRICE_[(EUR/MW)/h]",
                  "GERMANY_MARGINAL_CAPACITY_PRICE_[(EUR/MW)/h]"], [datetime(2026, 7, 1), "POS_00_04", 0.1, 0.12])
    assert {p.series.product for p in regelleistung.parse_mfrr(body).prices} == {
        "reserve_mfrr_up_average", "reserve_mfrr_up_marginal"}


def test_blocks_follow_the_german_clock_on_change_days():
    assert regelleistung.block_start(date(2026, 3, 29), "POS_04_08") == utc(2026, 3, 29, 2)
    assert regelleistung.block_start(date(2026, 10, 25), "POS_04_08") == utc(2026, 10, 25, 3)


def test_empty_file_means_not_published():
    with pytest.raises(NotPublished):
        regelleistung.parse_fcr(b"")
