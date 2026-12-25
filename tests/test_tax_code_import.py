# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Imported tax codes say what they are. Each source system's tax types map to a category
through one shared table; a type with no mapping is refused by name while the rest of the
batch imports. Importing the same code again is not a conflict, a different rate is, and the
side a code applies to comes from the source, never from the sign of its rate."""
from __future__ import annotations

from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from celerp.importers.results import message_text
from celerp.importers.schema import CIFTaxCode
from celerp.models.company import Company
from celerp.services.migration_core_sink import _apply_tax_code
from celerp.tax_regimes import purchasing_taxes, sales_taxes
from fixtures.manager_io import specs
from fixtures.manager_io.support import adapter as manager_adapter, artifact
from fixtures.xero_snapshot import build as xero_snapshot
from test_export_set_adapters import FULL, _qbo, _qbo_adapter, _qbo_zip, _set


def _cif(name: str, rate, **fields) -> CIFTaxCode:
    return CIFTaxCode(source_system="xero", source_type="TaxRate", source_external_id=f"tax:{name}",
                      name=name, rate_percent=D(str(rate)), **fields)


def _company() -> Company:
    return Company(settings={"taxes": [{
        "id": "u-0123456789ab", "name": "VAT 7%", "tax_type": "both", "category": "standard",
        "versions": [{"rate": 7.0}], "is_default": True, "is_compound": False, "description": ""}]})


def _all_taxes(company: Company) -> list[dict]:
    return sales_taxes(company.settings) + purchasing_taxes(company.settings)


def test_importer_reimport_same_code_is_no_conflict():
    company = _company()
    before = _all_taxes(company)
    assert _apply_tax_code(company, _cif("VAT 7%", 7, category="standard")) is None
    assert _all_taxes(company) == before

    error = _apply_tax_code(company, _cif("vat 7%", 9, category="standard"))
    assert error and "vat 7%" in message_text(error).lower() and "rate" in message_text(error)
    assert _all_taxes(company) == before

    assert _apply_tax_code(company, _cif("WHT 3%", 3, category="withholding", tax_type="purchase")) is None
    [wht] = [row for row in sales_taxes(company.settings) if row["name"] == "WHT 3%"]
    assert wht["tax_type"] == "purchase" and wht["category"] == "withholding"
    assert "rate" not in wht and wht["versions"][0]["rate"] == 3.0

    with pytest.raises(ValidationError):
        _cif("Withheld", -3, category="withholding")


def _kinds(codes) -> dict[str, str | None]:
    return {code.name: code.category for code in codes}


def test_importer_maps_tax_types_to_categories(tmp_path):
    from celerp.importers.tax_types import tax_fields

    (tmp_path / "x").mkdir()
    (tmp_path / "q").mkdir()
    assert tax_fields("xero", "Tourism Levy")["category"] is None
    from celerp.importers.adapters.exports.adapter import XeroAdapter

    snapshot = _set(tmp_path / "x", [("xero-snapshot.json", xero_snapshot.snapshot_bytes())])
    xero = XeroAdapter().build_manifest(snapshot, FULL).bundle.tax_codes
    assert _kinds(xero) == {"20% (VAT on Income)": "standard", "20% (VAT on Expenses)": "standard",
                            "20% (VAT on Capital Purchases)": "standard", "Zero Rated Income": "zero",
                            "No VAT": "out_of_scope"}
    sides = {code.name: code.tax_type for code in xero}
    assert sides["20% (VAT on Income)"] == "sales" and sides["20% (VAT on Expenses)"] == "purchase"

    qbo = _qbo_adapter().build_manifest(_qbo_zip(tmp_path / "q", _qbo()), FULL).bundle.tax_codes
    assert _kinds(qbo) == {"20.0% S": "standard", "0.0% Z": "zero", "No VAT": "out_of_scope"}

    rc = specs.obj("TaxCode", "RC", {1: "Reverse charge 10%", 5: specs.CUSTOM_RATE, 6: specs.SINGLE_RATE,
                                     4: D("10"), 11: True})
    book = specs.write_manager_file(tmp_path / "rc.manager", [*specs.basic_objects(), rc], specs.basic_blobs())
    manager = manager_adapter().build_manifest([artifact(book)], FULL).bundle.tax_codes
    assert _kinds(manager)["Reverse charge 10%"] == "reverse_charge"
    assert _kinds(manager)["VAT 10%"] == "standard"
    # A total-rate code still stops the scan: its rate is the sum of other codes, not its own.
    total = specs.obj("TaxCode", "TOT", {1: "Total 12%", 5: 1, 6: specs.SINGLE_RATE, 4: D("12")})
    book = specs.write_manager_file(tmp_path / "total.manager", [*specs.basic_objects(), total], specs.basic_blobs())
    coverage = {r.source_type: r for r in manager_adapter().inspect([artifact(book)]).coverage}
    assert coverage["TaxCode (unsupported feature)"].count == 1

    company = _company()
    errors = [_apply_tax_code(company, code) for code in (
        _cif("Levy 2%", 2, category=None, source_tax_type="Tourism Levy"),
        _cif("Zero", 0, category="zero", tax_type="sales"))]
    assert errors[0] and "Levy 2%" in message_text(errors[0]) and "Tourism Levy" in message_text(errors[0])
    assert errors[1] is None
    names = {row["name"] for row in _all_taxes(company)}
    assert "Zero" in names and "Levy 2%" not in names


def test_importer_tax_code_the_tax_list_refuses_is_reported_and_not_added():
    """A code the tax list cannot hold comes back as the record's refusal and nothing is added:
    one whose component is too long to store, and any code while the list already holds a cash
    basis code the company has no cut-off for."""
    company = _company()
    before = _all_taxes(company)
    error = _apply_tax_code(company, _cif("Levy 2%", 2, category="standard", component="x" * 40))
    assert error and "Levy 2%" in message_text(error) and "2" in message_text(error)
    assert _all_taxes(company) == before

    cash = {"id": "u-cash00000000", "name": "VAT on receipt", "tax_type": "sales", "category": "standard",
            "cash_basis": True, "versions": [{"rate": 7.0}], "is_default": False, "is_compound": False,
            "description": ""}
    company = Company(settings={"taxes": [cash]})
    before = _all_taxes(company)
    error = _apply_tax_code(company, _cif("Zero", 0, category="zero", tax_type="sales"))
    assert error and "VAT on receipt" in message_text(error)
    assert _all_taxes(company) == before


# A code whose rate changed: 7% until 2026-01-31, 10% from 2026-02-01; and one that has ended.
_VAT = {"id": "u-vat000000001", "name": "VAT", "tax_type": "both", "category": "standard", "is_default": False,
        "is_compound": False, "description": "",
        "versions": [{"rate": 7.0, "valid_to": "2026-01-31"}, {"rate": 10.0, "valid_from": "2026-02-01"}]}
_OLD = {**_VAT, "id": "u-old000000001", "name": "Old VAT", "versions": [{"rate": 5.0, "valid_to": "2025-12-31"}]}


def test_importer_code_matches_any_rate_version_whatever_today_is():
    """A migrated code is the stored code of its name when one of its rate versions has the
    imported rate, whichever dates it covers: a 7% code from a source that predates the change
    to 10% is the same code, as is a code that has since ended; another rate is a conflict."""
    company = Company(settings={"taxes": [dict(_VAT), dict(_OLD)]})
    before = _all_taxes(company)
    assert _apply_tax_code(company, _cif("VAT", 7, category="standard")) is None
    assert _apply_tax_code(company, _cif("VAT", 10, category="standard")) is None
    assert _apply_tax_code(company, _cif("Old VAT", 5, category="standard")) is None
    assert _all_taxes(company) == before
    error = _apply_tax_code(company, _cif("VAT", 9, category="standard"))
    assert error and error["message_key"] == "migration.record.tax_rate_differs"
    assert _all_taxes(company) == before


def _migrated_line_taxes(monkeypatch, issue_date: str | None):
    """The line taxes the docs migration sink stores for one invoice charging VAT and Old VAT."""
    import asyncio
    import datetime as dt
    import uuid
    from types import SimpleNamespace

    import celerp_docs.migration_sink as sink
    from celerp.importers.schema import CIFDocument, CIFLineItem, CIFLineTax

    company = Company(settings={"taxes": [_VAT, _OLD], "currency": "USD"})

    async def get(_cls, _id):
        return company

    async def mapped(_context, _kind, codes):
        return {"T-VAT": "VAT", "T-OLD": "Old VAT"}

    monkeypatch.setattr(sink, "mapped_targets", mapped)
    context = SimpleNamespace(run_id=uuid.uuid4(), company_id=uuid.uuid4(), session=SimpleNamespace(get=get),
                              idempotency_key=lambda r, op: f"k:{op}")
    record = CIFDocument(
        source_system="xero", source_type="Invoice", source_external_id="inv-1", doc_type="invoice",
        status="awaiting_payment", ref="INV-1", issue_date=issue_date, total=D("112.00"),
        amount_paid=D("0"), amount_outstanding=D("112.00"),
        line_items=[CIFLineItem(account_external_id="4000", description="Service", quantity=D("1"),
                                unit_price=D("100.00"), total_price=D("100.00"),
                                taxes=[CIFLineTax(tax_code_external_id="T-VAT", tax_account_external_id="2100",
                                                        amount=D("7.00")),
                                       CIFLineTax(tax_code_external_id="T-OLD", tax_account_external_id="2100",
                                                  amount=D("5.00"))])])
    taxes, today = asyncio.run(sink._tax_codes(context, [record]))
    assert isinstance(today, dt.date)
    out = sink._doc_record(context, record, "USD", {}, {}, {}, {"4000": "4000", "2100": "2100"}, taxes, today, {})
    return out if isinstance(out, dict) else out.data["line_items"][0]["taxes"]


def test_migrated_document_charges_each_code_at_its_own_issue_date(monkeypatch):
    """A migrated invoice charges each tax at the rate in force on its issue date, not the
    server's today: a 2025 invoice keeps VAT at 7% though the code is 10% now, and a code that
    has since ended still resolves for a document of its own time."""
    taxes = _migrated_line_taxes(monkeypatch, "2025-06-01")
    assert [(tax["code"], tax["rate"]) for tax in taxes] == [("VAT", 7.0), ("Old VAT", 5.0)]


def test_migrated_document_on_a_day_a_code_has_no_rate_is_refused_naming_it(monkeypatch):
    """A document dated after its code ended is refused naming the code and the day, never
    charged at a rate of another day nor reported as a code that was not imported."""
    refusal = _migrated_line_taxes(monkeypatch, "2026-03-01")
    assert refusal["message_key"] == "settings.no_rate_in_force"
    assert refusal["params"] == {"name": "Old VAT", "date": "2026-03-01"}
