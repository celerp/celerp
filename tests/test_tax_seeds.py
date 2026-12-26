# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The tax codes a new company starts with match the law in force, each country has one
clear default, a new line's tax is built one way everywhere, and an existing company still
on a code that has been replaced is found so it can be told."""
from __future__ import annotations

import datetime as dt
import copy
import inspect

import pytest

from celerp import tax_regimes
from celerp.localization import packs
from celerp.localization.taxcodes import TaxCode, rate_on
from celerp.tax_regimes import default_line_taxes, get_regime
from test_helpers import line_snapshot, with_versions

_DAY = dt.date(2026, 10, 1)  # the day a document charges its taxes on


def _rows(country: str) -> dict[str, dict]:
    return {t["name"]: t for t in get_regime(country)["taxes"]}


def _rate(row: dict, day: dt.date = _DAY) -> float:
    """The rate of a catalog row in force on ``day``, read as the product reads it."""
    return rate_on(TaxCode.model_validate(row), day)


def _signed_rate(row: dict) -> float:
    """The row's rate on _DAY, a withholding code's written negative as _IN_FORCE writes it."""
    return -_rate(row) if row.get("category") == "withholding" else _rate(row)


@pytest.mark.real_packs
def test_every_regime_has_exactly_one_default():
    """A catalog with a standard rate has exactly one default, that standard code; a country with
    no general consumption tax has none, so a new line carries no tax until the user sets one."""
    for country, regime in packs().items():
        defaults = [t["category"] for t in regime["taxes"] if t.get("is_default")]
        standard = any(t["category"] == "standard" for t in regime["taxes"])
        assert defaults == (["standard"] if standard else []), (country, defaults)


# The rows each country's catalog must carry: (rate, tax_type, is_default); a withheld rate is negative.
_IN_FORCE = {
    "TH": {"VAT 0% (export)": (0.0, "both", False), "WHT 1%": (-1.0, "purchase", False),
           "WHT 2%": (-2.0, "purchase", False)},
    "ID": {"PPN 0% (export)": (0.0, "both", False), "PPh 15%": (-15.0, "purchase", False)},
    "ET": {"Zero-rated": (0.0, "both", False)},
    "SG": {"Zero-rated": (0.0, "both", False)},
    "PH": {"EWT 1%": (-1.0, "purchase", False)},
    "VN": {"VAT 0% (export)": (0.0, "both", False)},
    "GB": {"Exempt": (0.0, "both", False)},
    "FR": {"TVA 2.1%": (2.1, "both", False)},
    "CA": {"HST 13%": (13.0, "both", False), "HST 14%": (14.0, "both", False),
           "HST 15%": (15.0, "both", False), "PST 7%": (7.0, "both", False), "RST 7%": (7.0, "both", False),
           "PST 6%": (6.0, "both", False), "Zero-rated": (0.0, "both", False)},
    "IN": {"CGST 2.5%": (2.5, "both", False), "SGST 2.5%": (2.5, "both", False),
           "IGST 5%": (5.0, "both", False), "CGST 20%": (20.0, "both", False), "SGST 20%": (20.0, "both", False),
           "IGST 40%": (40.0, "both", False), "Zero-rated (export)": (0.0, "both", False)},
    "ES": {"IVA 21%": (21.0, "both", True), "IVA 10%": (10.0, "both", False),
           "IVA 4%": (4.0, "both", False), "Exento": (0.0, "both", False)},
    "IT": {"IVA 22%": (22.0, "both", True), "IVA 10%": (10.0, "both", False), "IVA 5%": (5.0, "both", False),
           "IVA 4%": (4.0, "both", False), "Esente": (0.0, "both", False)},
    "PT": {"IVA 23%": (23.0, "both", True), "IVA 13%": (13.0, "both", False),
           "IVA 6%": (6.0, "both", False), "Isento": (0.0, "both", False)},
    "MX": {"IVA 16%": (16.0, "both", True), "IVA 8% (border region)": (8.0, "both", False),
           "IVA 0%": (0.0, "both", False), "Exento": (0.0, "both", False)},
    "AE": {"VAT 5%": (5.0, "both", True), "Zero-rated": (0.0, "both", False), "Exempt": (0.0, "both", False)},
    "SA": {"VAT 15%": (15.0, "both", True), "Zero-rated": (0.0, "both", False), "Exempt": (0.0, "both", False)},
}
_NEW_COUNTRY_CURRENCY = {"ES": "EUR", "IT": "EUR", "PT": "EUR", "MX": "MXN", "AE": "AED", "SA": "SAR"}


@pytest.mark.real_packs
@pytest.mark.parametrize("country", sorted(_IN_FORCE))
def test_the_catalog_carries_the_rates_in_force(country):
    rows = _rows(country) if country in packs() else {}
    assert {name: (_signed_rate(rows[name]), rows[name]["tax_type"], rows[name]["is_default"])
            for name in _IN_FORCE[country] if name in rows} == _IN_FORCE[country]
    if country in _NEW_COUNTRY_CURRENCY:
        assert get_regime(country)["currency"] == _NEW_COUNTRY_CURRENCY[country]
        assert [x["name"] for x in get_regime(country)["taxes"]] == list(_IN_FORCE[country])


@pytest.mark.real_packs
def test_canada_seeds_each_province_rate_not_a_placeholder():
    """British Columbia, Manitoba and Saskatchewan have their own rows, not a "PST" at 0% to fill in."""
    assert "PST" not in _rows("CA")


@pytest.mark.real_packs
def test_rates_with_an_end_date_say_when_it_ends():
    assert "30 Sep 2027" in _rows("TH")["VAT 7%"]["description"]
    assert "31 Dec 2026" in _rows("MX")["IVA 8% (border region)"]["description"]


@pytest.mark.real_packs
def test_india_reduced_rate_follows_the_2025_slabs():
    assert "GST 5%" not in _rows("IN")


@pytest.mark.real_packs
def test_india_default_is_igst():
    taxes = get_regime("IN")["taxes"]
    assert [t["code"] for t in default_line_taxes(taxes, "invoice", _DAY, doc=None)] == ["IGST 18%"]
    assert [t["code"] for t in default_line_taxes(taxes, "bill", _DAY, doc=None)] == ["IGST 18%"]
    rows = _rows("IN")
    assert not rows["CGST 9%"]["is_default"] and not rows["SGST 9%"]["is_default"]
    assert "CGST 9%" in rows["IGST 18%"]["description"] and "SGST 9%" in rows["IGST 18%"]["description"]


@pytest.mark.real_packs
def test_ethiopia_seeds_current_law():
    rows = _rows("ET")
    assert not [n for n in rows if n.startswith("TOT")]
    assert "WHT 2%" not in rows
    wht = rows["WHT 3%"]
    assert _signed_rate(wht) == -3.0 and wht["tax_type"] == "purchase" and not wht["is_default"]
    assert "20,000" in wht["description"] and "10,000" in wht["description"] and "30%" in wht["description"]


@pytest.mark.real_packs
def test_quebec_qst_is_not_compound_and_charges_on_the_price():
    from celerp.localization.taxcodes import LineTaxSnapshot
    from celerp_docs.taxes import compute_tax_amounts

    rows = _rows("CA")
    qst = rows["QST 9.975%"]
    assert qst["is_compound"] is False
    applied = [LineTaxSnapshot(code=r["name"], rate=_rate(r), order=r["default_order"], is_compound=r["is_compound"])
               for r in (rows["GST 5%"], qst)]
    amounts = compute_tax_amounts(applied, 1000.0, "CAD")
    assert 1000.0 + sum(a.amount for a in amounts) == pytest.approx(1149.75)


@pytest.mark.real_packs
def test_malaysia_seeds_codes_in_force():
    rows = _rows("MY")
    assert "SST 6%" not in rows
    assert [t["code"] for t in default_line_taxes(get_regime("MY")["taxes"], "invoice", _DAY, doc=None)] == [
        "Sales Tax 10%"]
    assert _rate(rows["Sales Tax 10%"]) == 10.0 and rows["Sales Tax 10%"]["tax_type"] == "sales"
    assert _rate(rows["Sales Tax 5%"]) == 5.0 and not rows["Sales Tax 5%"]["is_default"]
    assert _rate(rows["Service Tax 8%"]) == 8.0
    assert _rate(rows["Service Tax 6%"]) == 6.0 and not rows["Service Tax 6%"]["is_default"]
    assert "Exempt" in rows


@pytest.mark.real_packs
def test_vietnam_reduced_rate_is_not_default():
    rows = _rows("VN")
    assert _rate(rows["VAT 8%"]) == 8.0 and rows["VAT 8%"]["tax_type"] == "both"
    assert _rate(rows["VAT 8%"], dt.date(2027, 1, 1)) == 10.0
    assert not rows["VAT 8%"]["is_default"] and rows["VAT 10%"]["is_default"]
    assert "2026" in rows["VAT 8%"]["description"]


@pytest.mark.real_packs
def test_indonesia_ppn_rows():
    rows = _rows("ID")
    assert "11/12" in rows["PPN 11%"]["description"] and rows["PPN 11%"]["is_default"]
    assert rows["PPN 11%"]["versions"][0]["rate"] == 12.0
    assert rows["PPN 11%"]["versions"][0]["base_fraction"] == pytest.approx(11 / 12)
    assert _rate(rows["PPN 12%"]) == 12.0 and not rows["PPN 12%"]["is_default"]
    assert rows["PPN 12%"]["tax_type"] == "both"


_EM_DASH = "\u2014"


@pytest.mark.real_packs
def test_no_seed_text_has_an_em_dash():
    for country, regime in packs().items():
        for tax in regime["taxes"]:
            assert _EM_DASH not in tax["name"] + tax.get("description", ""), (country, tax["name"])


def test_the_tax_regimes_docstring_has_no_em_dash():
    assert _EM_DASH not in (tax_regimes.__doc__ or "")


def test_default_line_taxes_matches_the_scan_line():
    """Every path that builds a new line (scan, from items, append, reorder, the editor) takes its
    tax from one helper, so a line looks the same whichever way it was added."""
    from celerp_docs import routes

    th = get_regime("TH")["taxes"]
    assert default_line_taxes(th, "invoice", _DAY, doc=None) == [
        line_snapshot("VAT 7%", 7.0, code_id="th-vat-7", category="standard")]
    assert default_line_taxes(get_regime("IN")["taxes"], "bill", _DAY, doc=None)[0]["code"] == "IGST 18%"
    assert default_line_taxes(get_regime("ZZ")["taxes"], "invoice", _DAY, doc=None) == []
    assert default_line_taxes(get_regime("MY")["taxes"], "bill", _DAY, doc=None) == []
    assert default_line_taxes(get_regime("TH")["taxes"], None, _DAY, doc={"doc_taxes": []})[0]["code"] == "VAT 7%"
    assert "line_taxes" in inspect.signature(routes._scan_doc_line).parameters
    assert '"is_compound": bool(' not in inspect.getsource(routes._scan_doc_line)


def test_a_new_line_takes_every_default_tax():
    """A company set up before IGST became the India default holds CGST 9% and SGST 9% both as
    defaults: a new line carries both (18%), never only the first. A zero-rate default adds
    nothing."""
    before = with_versions([
        {"name": "CGST 9%", "rate": 9.0, "tax_type": "both", "is_default": True},
        {"name": "SGST 9%", "rate": 9.0, "tax_type": "both", "is_default": True},
        {"name": "Exempt", "rate": 0.0, "tax_type": "both", "is_default": True},
        {"name": "IGST 18%", "rate": 18.0, "tax_type": "both", "is_default": False},
    ])
    assert [(t["code"], t["rate"]) for t in default_line_taxes(before, "invoice", _DAY, doc=None)] == [
        ("CGST 9%", 9.0), ("SGST 9%", 9.0)]
    assert [t["code"] for t in default_line_taxes(before, "bill", _DAY, doc=None)] == ["CGST 9%", "SGST 9%"]


_VAT = {"code": "VAT 7%", "rate": 7.0, "amount": 7.0, "order": 0, "is_compound": False, "label": ""}
_LEVY = {"code": "Levy 5%", "rate": 5.0, "amount": 0, "order": 0, "is_compound": False, "label": ""}


def _draft(doc_taxes, *line_taxes) -> dict:
    return {"doc_taxes": doc_taxes, "line_items": [{"quantity": 1, "unit_price": 100.0, "taxes": taxes}
                                                   for taxes in line_taxes]}


def _money(doc_taxes: list[dict], lines: list[dict]) -> tuple[float, float]:
    from celerp_docs.doc_money import document_money

    money = document_money({"doc_taxes": doc_taxes}, lines, "USD", keep_unrated_tax=True)
    return money["tax"], money["total"]


def test_a_document_taxed_as_a_whole_keeps_its_taxation_on_a_new_line():
    """While a draft charges a tax as a whole, a new line takes the taxes its lines all carry,
    copied whole with no amount or base (the server computes both for the new line), never a
    company default; None (the user sets it) when its lines
    differ or it has none. A stored value of another shape is no document tax."""
    th = get_regime("TH")["taxes"]
    compound = {**_LEVY, "order": 1, "is_compound": True, "amount": 5.25}
    stored = {**compound, "base": 105.0}
    assert default_line_taxes(th, "invoice", _DAY, doc=_draft([_VAT], [], [])) == []
    assert default_line_taxes(th, "invoice", _DAY, doc=_draft([_VAT], [stored], [stored])) == [{**compound, "amount": 0, "base": None}]
    assert default_line_taxes(th, "invoice", _DAY, doc=_draft([_VAT])) is None
    assert default_line_taxes(th, "invoice", _DAY, doc=_draft([_LEVY], [_VAT], [])) is None
    assert default_line_taxes(th, "invoice", _DAY, doc=_draft([_LEVY], [_VAT], [{**_VAT, "is_compound": True}])) is None
    assert default_line_taxes(th, "invoice", _DAY, doc=_draft("7%", []))[0]["code"] == "VAT 7%"
    with pytest.raises(TypeError):
        default_line_taxes(th, "invoice")


def test_a_line_left_for_the_user_leaves_the_next_line_to_the_user():
    """A line stored with its tax still to be set (None) has decided nothing: on a draft taxed as a
    whole, a new line next to it is left for the user too, never given no tax as if decided."""
    th = get_regime("TH")["taxes"]
    assert default_line_taxes(th, "invoice", _DAY, doc=_draft([_LEVY], None)) is None
    assert default_line_taxes(th, "invoice", _DAY, doc=_draft([_LEVY], None, None)) is None
    assert default_line_taxes(th, "invoice", _DAY, doc=_draft([_LEVY], None, [])) is None


def test_a_document_wide_levy_leaves_vat_on_a_line_added_next_to_it():
    """A draft with a $100 line taxed VAT 7% and a document-wide 5% levy: a $100 line added to it
    still takes VAT 7%, so VAT is $14, the levy $10 and the total $224 (not $217)."""
    th = get_regime("TH")["taxes"]
    added = default_line_taxes(th, "invoice", _DAY, doc=_draft([_LEVY], [_VAT]))
    assert [t["code"] for t in added] == ["VAT 7%"]
    lines = [{"quantity": 1, "unit_price": 100.0, "taxes": [_VAT]}, {"quantity": 1, "unit_price": 100.0, "taxes": added}]
    assert _money([_LEVY], lines) == (24.0, 224.0)


@pytest.mark.parametrize("change", [{"rate": 8.0}, {"is_compound": True}, {"rate": "8"}, {"name": "VAT 8%", "rate": 8.0}],
                         ids=["rate", "compound", "text", "renamed"])
def test_a_tax_changed_in_settings_is_never_added_to_a_draft_taxed_as_a_whole(change):
    """A draft with a $100 line and VAT 7% charged as a whole; the company then changes VAT 7% to
    8% (or to compound, or replaces it with VAT 8%). A $100 line added to the draft takes no VAT of
    its own: the document's VAT 7% covers it, $14, total $214 (not $222)."""
    th = [{**tax, **change} if tax["name"] == "VAT 7%" else tax for tax in get_regime("TH")["taxes"]]
    whole = [{**_VAT, "amount": 0}]
    added = default_line_taxes(th, "invoice", _DAY, doc=_draft(whole, []))
    lines = [{"quantity": 1, "unit_price": 100.0, "taxes": []}, {"quantity": 1, "unit_price": 100.0, "taxes": added}]
    assert added == []
    assert _money(whole, lines) == (14.0, 214.0)


def test_a_new_line_takes_the_companys_calculation_order():
    """VAT 5% (order 0) and a compound 10% levy (order 1) listed levy first: a $100 line is taxed
    VAT $5 then levy $10.50, total $115.50 (not $115), whatever order the list is in."""
    taxes = with_versions([
        {"name": "Levy 10%", "rate": 10.0, "tax_type": "both", "is_default": True, "is_compound": True,
         "default_order": 1},
        {"name": "VAT 5%", "rate": 5.0, "tax_type": "both", "is_default": True, "is_compound": False,
         "default_order": 0},
    ])
    line_taxes = default_line_taxes(taxes, "invoice", _DAY, doc=None)
    assert [(t["code"], t["order"]) for t in line_taxes] == [("Levy 10%", 1), ("VAT 5%", 0)]
    assert _money([], [{"quantity": 1, "unit_price": 100.0, "taxes": line_taxes}]) == (15.5, 115.5)


def _settings(sales: list[dict] | None = None, purchasing: list[dict] | None = None) -> dict:
    settings: dict = {}
    if sales is not None:
        settings["taxes"] = copy.deepcopy(sales)
    if purchasing is not None:
        settings["purchasing_taxes"] = copy.deepcopy(purchasing)
    return settings


# The rows old seeds wrote, as a tax list stores them (schema 2: dated versions, a withholding
# code's rate positive with its category).
_OLD_ET = [
    {"name": "VAT 15%", "versions": [{"rate": 15.0}], "tax_type": "both", "is_default": True, "is_compound": False},
    {"name": "TOT 2%", "versions": [{"rate": 2.0}], "tax_type": "sales", "is_default": False, "is_compound": False},
    {"name": "TOT 10%", "versions": [{"rate": 10.0}], "tax_type": "sales", "is_default": False, "is_compound": False},
    {"name": "WHT 2%", "versions": [{"rate": 2.0}], "tax_type": "purchase", "category": "withholding",
     "withholding_point": "document", "is_default": False, "is_compound": False},
]
_OLD_IN = [
    {"name": "CGST 9%", "versions": [{"rate": 9.0}], "tax_type": "both", "is_default": True, "is_compound": False},
    {"name": "SGST 9%", "versions": [{"rate": 9.0}], "tax_type": "both", "is_default": True, "is_compound": False},
    {"name": "IGST 18%", "versions": [{"rate": 18.0}], "tax_type": "both", "is_default": False, "is_compound": False},
]


# The retired rows core listed before the country packs carried them, at pack schema 2 (a rate
# in the stored sign, with its category). The packs must keep telling the same companies the
# same things (golden), and a company is told, never changed.
OLD_CORE_RETIRED = {
    "IN": [{"id": "in-default-2025", "match": "all",
            "rows": [{"name": "CGST 9%", "is_default": True}, {"name": "SGST 9%", "is_default": True}]}],
    "ET": [{"id": "et-wht-2025", "match": "any", "currency": "ETB", "rows": [{"name": "WHT 2%", "rate": 2.0, "category": "withholding"}]},
           {"id": "et-tot-2025", "match": "any", "rows": [{"name": "TOT 2%"}, {"name": "TOT 10%"}]}],
    "CA": [{"id": "ca-qst-compound", "match": "any", "rows": [{"name": "QST 9.975%", "is_compound": True}]}],
    "MY": [{"id": "my-sst-6", "match": "any", "rows": [{"name": "SST 6%", "rate": 6.0}]}],
}


def with_retired(monkeypatch, retired: dict[str, list[dict]]) -> None:
    """Read the loaded packs with ``retired`` as their retired lists (a country not loaded is added
    with no taxes of its own), the way the app reads them."""
    loaded = copy.deepcopy(tax_regimes.packs())
    for code, entries in retired.items():
        loaded.setdefault(code, {"currency": "", "taxes": [], "retired": []})["retired"] = copy.deepcopy(entries)
    monkeypatch.setattr(tax_regimes, "packs", lambda: loaded)


@pytest.fixture()
def old_retired(monkeypatch):
    with_retired(monkeypatch, OLD_CORE_RETIRED)


def test_fixture_packs_carry_the_retired_rows_of_their_country():
    assert {code: pack["retired"] for code, pack in packs().items() if pack["retired"]} == {
        code: OLD_CORE_RETIRED[code] for code in ("IN", "MY")}


@pytest.mark.real_packs
def test_real_packs_retire_exactly_what_core_retired():
    assert {code: pack["retired"] for code, pack in packs().items() if pack["retired"]} == OLD_CORE_RETIRED


def test_retired_seed_rows_matches_old_seeds(old_retired):
    from celerp.tax_regimes import retired_seed_rows

    found = {m["id"]: m["lists"] for m in retired_seed_rows(_settings(_OLD_ET))}
    assert set(found) == {"et-wht-2025", "et-tot-2025"}
    assert found["et-tot-2025"] == {"sales"}
    assert {m["id"] for m in retired_seed_rows(_settings(_OLD_IN))} == {"in-default-2025"}
    # Names match whatever their case and surrounding spaces.
    renamed = [{**t, "name": f"  {t['name'].lower()} "} for t in _OLD_IN]
    assert {m["id"] for m in retired_seed_rows(_settings(renamed))} == {"in-default-2025"}
    # A row only in the saved purchasing list is found there, once.
    purchasing_only = retired_seed_rows(_settings([_OLD_ET[0]], [_OLD_ET[3]]))
    assert [(m["id"], m["lists"]) for m in purchasing_only] == [("et-wht-2025", {"purchase"})]
    # The same old row in both saved lists is one entry naming both lists.
    both = retired_seed_rows(_settings([_OLD_ET[3]], [_OLD_ET[3]]))
    assert [(m["id"], m["lists"]) for m in both] == [("et-wht-2025", {"sales", "purchase"})]
    # Without a saved purchasing list the derived copy of the sales list is not read twice.
    assert [m["lists"] for m in retired_seed_rows(_settings([_OLD_ET[3]]))] == [{"sales"}]
    # Old Quebec compound QST and Malaysia SST 6%.
    qst = {"name": "QST 9.975%", "versions": [{"rate": 9.975}], "tax_type": "both", "is_default": False,
           "is_compound": True}
    sst = {"name": "SST 6%", "versions": [{"rate": 6.0}], "tax_type": "sales", "is_default": True,
           "is_compound": False}
    assert {m["id"] for m in retired_seed_rows(_settings([qst, sst]))} == {"ca-qst-compound", "my-sst-6"}
    # A fixed row no longer matches: one default left, QST not compound.
    fixed = [{**_OLD_IN[0], "is_default": False}, _OLD_IN[1], _OLD_IN[2]]
    assert retired_seed_rows(_settings(fixed)) == []
    assert retired_seed_rows(_settings([{**qst, "is_compound": False}])) == []


@pytest.mark.parametrize("bad", [{}, {"taxes": None}, {"taxes": "VAT"}, {"taxes": [{"rate": 2}, "x", None]},
                                 {"taxes": [], "purchasing_taxes": {"name": "WHT 2%"}}])
def test_retired_seed_rows_reads_bad_shapes_as_empty(bad):
    from celerp.tax_regimes import retired_seed_rows

    assert retired_seed_rows(bad) == []


@pytest.mark.real_packs
def test_retired_seed_rows_finds_no_match_on_any_fresh_seed():
    from celerp.tax_regimes import retired_seed_rows

    for country, regime in packs().items():
        taxes = regime["taxes"]
        seeded = {**_settings(taxes, taxes), "currency": regime["currency"]}
        assert retired_seed_rows(seeded) == [], country


def test_a_retired_row_of_one_country_is_not_read_in_the_books_of_another(old_retired):
    from celerp.tax_regimes import retired_seed_rows

    old = _settings(_OLD_ET)
    assert {m["id"] for m in retired_seed_rows({**old, "currency": "ETB"})} == {"et-wht-2025", "et-tot-2025"}
    assert {m["id"] for m in retired_seed_rows({**old, "currency": "THB"})} == {"et-tot-2025"}
