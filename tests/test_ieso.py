from datetime import date
from decimal import Decimal as D

import pytest
from conftest import utc

from power_archive.model import NotPublished
from power_archive.runner import Incomplete
from power_archive.sources import ieso

NODES = ("RICHVIEW-230.REFERENCE:LMP", "NEXTSTAR-LT.T12")


def pick(batch, product, location):
    return [p for p in batch.prices if (p.series.product, p.series.location) == (product, location)]


def test_delivery_hour_is_the_hour_ending_in_standard_time():
    # Hour 14 runs 13:00-14:00 EST, which is 18:00-19:00 UTC.
    assert ieso.interval_start(date(2026, 12, 24), 14) == utc(2026, 12, 24, 18, 0)
    assert ieso.interval_start(date(2026, 12, 24), 14, 12) == utc(2026, 12, 24, 18, 55)


def test_ontario_ignores_daylight_saving():
    assert ieso.interval_start(date(2026, 7, 1), 1) == utc(2026, 7, 1, 5, 0)


def test_hour_24_belongs_to_the_delivery_date():
    assert ieso.interval_start(date(2026, 12, 24), 24) == utc(2026, 12, 25, 4, 0)


def test_real_time_ontario(fixture):
    rows = ieso.parse_rt_ontario(fixture("ieso_rt_ontario.xml")).prices
    assert len(rows) == 12
    last = rows[-1]
    assert (last.series.market, last.series.product, last.series.location) == ("ON", "real_time", "ONTARIO")
    assert (last.series.currency, last.series.unit, last.series.minutes) == ("CAD", "CAD/MWh", 5)
    assert last.starts_at == utc(2026, 12, 24, 16, 55)
    assert (last.price, last.loss, last.congestion) == (D("30.44"), D("-0.11"), D("0.00"))


def test_real_time_ontario_skips_intervals_without_a_price():
    xml = b"""<Document xmlns="http://www.ieso.ca/schema"><DocBody>
      <DeliveryDate>2026-12-24</DeliveryDate><DeliveryHour>14</DeliveryHour>
      <ZonalPrice><Interval>1</Interval><Flag>DSO-RD</Flag><LmpCap>29.49</LmpCap>
        <LossPriceCap>-0.09</LossPriceCap><CongPriceCap>0.00</CongPriceCap></ZonalPrice>
      <ZonalPrice><Interval>2</Interval><Flag/><LmpCap/><LossPriceCap/><CongPriceCap/></ZonalPrice>
      </DocBody></Document>"""
    assert len(ieso.parse_rt_ontario(xml).prices) == 1


def test_real_time_zones(fixture):
    batch = ieso.parse_rt_zones(fixture("ieso_rt_zones.xml"))
    assert {p.series.location for p in batch.prices} == {"EAST", "ESSA"}
    assert len(pick(batch, "real_time", "EAST")) == 12


def test_day_ahead_ontario(fixture):
    rows = ieso.parse_da_ontario(fixture("ieso_da_ontario.xml")).prices
    assert rows[0].series.product == "day_ahead" and rows[0].series.minutes == 60
    assert rows[0].starts_at == utc(2026, 12, 25, 5, 0)
    assert (rows[0].price, rows[0].loss, rows[0].congestion) == (D("22.48"), D("-0.03"), D("-0.66"))


def test_day_ahead_zones_joins_the_three_price_components(fixture):
    rows = pick(ieso.parse_da_zones(fixture("ieso_da_zones.xml")), "day_ahead", "EAST")
    assert len(rows) == 24
    assert rows[0].price == D("23.42")
    assert rows[0].loss is not None and rows[0].congestion is not None


def test_real_time_reserve_keeps_only_chosen_nodes(fixture):
    batch = ieso.parse_rt_reserve(fixture("ieso_rt_or.csv"), NODES)
    assert {p.series.location for p in batch.prices} == set(NODES)
    assert {p.series.product for p in batch.prices} == {
        "real_time_reserve_10s", "real_time_reserve_10n", "real_time_reserve_30r"}
    first = pick(batch, "real_time_reserve_10s", "NEXTSTAR-LT.T12")[0]
    assert first.starts_at == utc(2026, 12, 24, 16, 0)
    assert (first.price, first.congestion, first.loss) == (D("4.99"), D("0.00"), None)


def test_day_ahead_reserve(fixture):
    batch = ieso.parse_da_reserve(fixture("ieso_da_or.csv"), NODES)
    rows = pick(batch, "day_ahead_reserve_30r", "NEXTSTAR-LT.T12")
    assert [r.starts_at for r in rows] == [utc(2026, 12, 25, 5), utc(2026, 12, 25, 6)]


@pytest.mark.parametrize("parse, sample, count", [
    (ieso.parse_rt_reserve, "ieso_rt_or.csv", 36), (ieso.parse_da_reserve, "ieso_da_or.csv", 6)])
def test_a_missing_node_is_reported_with_the_rows_of_the_others(fixture, parse, sample, count):
    with pytest.raises(Incomplete, match="not in the report: NO-SUCH-NODE$") as caught:
        parse(fixture(sample), ("NEXTSTAR-LT.T12", "NO-SUCH-NODE"))
    prices = caught.value.batch.prices
    assert len(prices) == count and {p.series.location for p in prices} == {"NEXTSTAR-LT.T12"}


def test_reserve_fails_loudly_when_every_chosen_node_is_missing(fixture):
    with pytest.raises(Incomplete, match="NO-SUCH-NODE") as caught:
        ieso.parse_rt_reserve(fixture("ieso_rt_or.csv"), ("NO-SUCH-NODE",))
    assert len(caught.value.batch) == 0


def test_daily_generators_are_summed_by_fuel(fixture):
    fuels = ieso.parse_generators_day(fixture("ieso_generators_day.xml")).fuels
    assert {f.fuel for f in fuels} == {"gas", "wind"}
    gas = [f for f in fuels if f.fuel == "gas"]
    assert len(gas) == 24 and gas[0].starts_at == utc(2026, 12, 23, 5)
    assert gas[0].output_mw is not None and gas[0].available_mw is not None


def test_monthly_generators_use_available_capacity_for_wind(fixture):
    fuels = ieso.parse_generators_month(fixture("ieso_generators_month.csv")).fuels
    first = {f.fuel: f for f in fuels if f.starts_at == utc(2026, 11, 1, 5)}
    assert (first["hydro"].output_mw, first["hydro"].available_mw) == (7, 11)
    assert (first["wind"].output_mw, first["wind"].available_mw) == (10, 60)


def test_generator_hours_with_no_reading_are_not_zero():
    xml = b"""<IMODocument xmlns="http://www.theIMO.com/schema"><IMODocBody><Date>2026-12-24</Date><Generators>
      <Generator><GeneratorName>A</GeneratorName><FuelType>GAS</FuelType>
       <Outputs><Output><Hour>1</Hour><EnergyMW>5</EnergyMW></Output></Outputs>
       <Capabilities><Capability><Hour>1</Hour><EnergyMW>9</EnergyMW></Capability>
        <Capability><Hour>2</Hour><EnergyMW>9</EnergyMW></Capability></Capabilities><Capacities/></Generator>
      </Generators></IMODocBody></IMODocument>"""
    one, two = ieso.parse_generators_day(xml).fuels
    assert (one.output_mw, two.output_mw, two.available_mw) == (5, None, 9)


def test_capacity_auction(fixture):
    rows = ieso.parse_capacity(fixture("ieso_capacity_2027.xml"), "2027").auctions
    total = [a for a in rows if a.zone == "ONTARIO"]
    assert [(a.auction, a.season, a.starts_on, a.ends_on, a.price, a.cleared_mw) for a in total] == [
        ("2027", "Summer", date(2027, 5, 1), date(2027, 10, 31), D("521"), D("2309.9")),
        ("2027", "Winter", date(2027, 11, 1), date(2028, 4, 30), D("333"), D("1875.7"))]
    assert {a.zone for a in rows} == {"ONTARIO", "BRUCE", "EAST"}
    assert total[0].unit == "CAD/MW per business day"


def test_an_error_page_is_not_mistaken_for_data():
    with pytest.raises((ValueError, NotPublished)):
        ieso.parse_rt_ontario(b"<html><body>Service Unavailable</body></html>")
