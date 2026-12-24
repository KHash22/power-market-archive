"""Small excerpts of what the UK and German sources really returned."""

import json
from datetime import date
from decimal import Decimal as D

from conftest import utc

from power_archive.sources import elexon, neso, regelleistung, smard


def index(batch):
    return {(p.series.product, p.starts_at): p.price for p in batch.prices}


def test_elexon_intraday(fixture):
    got = index(elexon.parse_intraday(fixture("elexon_intraday.json")))
    assert len(got) == 4
    assert got["intraday_index", utc(2026, 11, 7, 23, 30)] == D("184.11")


def test_elexon_generation(fixture):
    fuels = {f.fuel: f for f in elexon.parse_generation(fixture("elexon_generation.json")).fuels}
    assert fuels["ccgt"].output_mw == (2632 + 2765) / 2
    assert fuels["nuclear"].starts_at == utc(2024, 1, 2)
    assert not [name for name in fuels if name.startswith("int")]


def test_elexon_generation_skips_half_hours_where_every_generator_is_zero(fixture):
    # Real spells of false zeros: 11:00 and 11:30 on 23 January 2024, and 10:30 and 11:00 on 12 March.
    fuels = elexon.parse_generation(fixture("elexon_generation_zeros.json")).fuels
    ten, eleven = utc(2024, 3, 12, 10), utc(2024, 3, 12, 11)
    assert {(f.fuel, f.starts_at): f.output_mw for f in fuels} == {
        ("ccgt", ten): 15984, ("nuclear", ten): 3495, ("oil", ten): 0,
        ("ccgt", eleven): 8041, ("nuclear", eleven): 1745, ("oil", eleven): 0}


def test_elexon_availability(fixture):
    fuels = elexon.parse_availability(fixture("elexon_availability.json"), date(2024, 2, 3)).fuels
    ccgt = [f for f in fuels if f.fuel == "ccgt"]
    assert len(ccgt) == 24 and {f.available_mw for f in ccgt} == {25960}


def test_neso_auctions(fixture):
    got = index(neso.parse_auctions(json.loads(fixture("neso_auctions.json"))))
    assert got["reserve_pbr", utc(2026, 12, 25, 22, 30)] == D("0.28")
    assert got["regulation_drh", utc(2026, 12, 24, 23)] == D("-11.97")


def test_neso_older_files(fixture):
    old = index(neso.parse_old_response(json.loads(fixture("neso_old_response.json"))))
    assert old["regulation_dch", utc(2021, 9, 15, 23)] == D("0")
    ffr = index(neso.parse_static_ffr(json.loads(fixture("neso_static_ffr.json"))))
    assert ffr == {("regulation_sffr", utc(2026, 12, 25, 19)): D("6.16")}


def test_stor_rejected_bids_carry_no_clearing_price(fixture):
    rows = json.loads(fixture("neso_stor.json"))
    assert any(r["Market Clearing Price"] is None for r in rows)
    got = index(neso.parse_stor(rows))
    assert got and {product for product, _ in got} == {"reserve_stor"}


def test_neso_capacity(fixture):
    rows = neso.parse_capacity(json.loads(fixture("neso_capacity.json"))).auctions
    assert {(a.auction, a.price) for a in rows} == {
        ("2026-27 (T-1)", D("5")), ("2026-27 (T-4)", D("63")), ("2027-28 (T-4)", D("65"))}


def test_smard_day_ahead_across_the_switch_to_quarter_hours(fixture):
    rows = smard.parse_day_ahead(fixture("smard_day_ahead.json")).prices
    assert [(r.series.minutes, r.starts_at, r.price) for r in rows] == [
        (60, utc(2025, 9, 30, 21), D("92.54")), (15, utc(2025, 9, 30, 22), D("102.6")),
        (15, utc(2025, 9, 30, 22, 15), D("92.24")), (15, utc(2025, 9, 30, 22, 30), D("86.03")),
        (15, utc(2025, 9, 30, 22, 45), D("85.39"))]


def test_smard_generation(fixture):
    rows = smard.parse_generation(fixture("smard_generation.json"), "gas").fuels
    assert (len(rows), rows[0].starts_at, rows[0].output_mw) == (4, utc(2026, 12, 13, 23), 10595.51)


def test_regelleistung(fixture):
    fcr = index(regelleistung.parse_fcr(fixture("regelleistung_fcr.xlsx")))
    assert len(fcr) == 6 and fcr["regulation_fcr", utc(2026, 12, 21, 23)] == D("11.29")
    # 12 June and 6 July 2021 have a second tender at 0 or no price. 3 October has only a second one.
    tenders = regelleistung.parse_fcr(fixture("regelleistung_fcr_tenders.xlsx")).prices
    assert len(tenders) == 18 and min(p.price for p in tenders) == D("46")
    assert [p.price for p in tenders if p.starts_at >= utc(2021, 10, 2, 22)] == [
        D("1634.52"), D("1395.4"), D("949.84"), D("868.8"), D("761.92"), D("720.52")]
    afrr = index(regelleistung.parse_afrr(fixture("regelleistung_afrr.xlsx")))
    assert len(afrr) == 24 and afrr["regulation_afrr_up_marginal", utc(2026, 12, 21, 23)] == D("1.54")
    mfrr = index(regelleistung.parse_mfrr(fixture("regelleistung_mfrr.xlsx")))
    assert len(mfrr) == 24 and mfrr["reserve_mfrr_up_average", utc(2026, 12, 21, 23)] == D("0.1")
