# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A tax held on the document itself reads the way the same tax on a line does: the printed form
carries the pack's reverse charge wording, the tax rows list only what the document charges, and
the EN 16931 file states the reverse charge category."""
from __future__ import annotations

import re
from decimal import Decimal

import pytest

WORDING = "Reverse charge: the customer accounts for the VAT."
RC = {"code": "ISP 21", "rate": 21.0, "amount": 21.0, "category": "reverse_charge", "code_id": "c-isp"}
VAT = {"code": "VAT 10", "rate": 10.0, "amount": 10.0, "category": "standard", "code_id": "c-vat"}
WHT = {"code": "WHT 3", "rate": 3.0, "amount": 3.0, "category": "withholding", "code_id": "c-wht"}
LINE = {"description": "svc", "quantity": 1, "unit_price": 100.0, "line_total": 100.0}


def _doc(line_taxes: list, doc_taxes: list, tax: float = 0.0, **fields) -> dict:
    return {"doc_type": "invoice", "status": "final", "currency": "EUR", "subtotal": 100.0, "tax": tax,
            "total": 100.0 + tax, "legal": {"strings": {"reverse_charge": {"en": WORDING}}},
            "line_items": [{**LINE, "taxes": line_taxes}], "doc_taxes": doc_taxes, **fields}


def _categories(doc: dict) -> list[str]:
    from celerp.exchange.en16931 import exported

    invoice = exported({**doc, "ref_id": "INV-1", "issue_date": "2026-12-01", "company_name": "Seller",
                        "contact_company_name": "Buyer",
                        "company_postal": {"country": "ES"}, "contact_postal": {"country": "FR"}}, "d1")
    return sorted({sub.category for sub in invoice.tax_subtotals})


@pytest.mark.parametrize("held", ["line", "document"])
def test_reverse_charge_prints_its_wording_wherever_the_document_holds_it(held):
    from celerp.output.layout import legal_notes

    doc = _doc([RC], []) if held == "line" else _doc([], [RC])
    assert legal_notes(doc) == [WORDING]
    assert legal_notes(_doc([VAT], [VAT], tax=20.0)) == []


def test_tax_rows_list_only_what_the_document_charges():
    """A reverse charge or a withholding on the document is in no tax row, as on a line, so the
    rows add up to the document's tax and keep their names."""
    from celerp.tax_regimes import tax_summary

    for uncharged in (RC, WHT):
        rows = tax_summary(_doc([VAT], [uncharged], tax=10.0))
        assert [(row["name"], row["amount"], row["document"]) for row in rows] == [("VAT 10", 10.0, False)]
    charged = tax_summary(_doc([], [VAT], tax=10.0))
    assert [(row["name"], row["amount"], row["document"]) for row in charged] == [("VAT 10", 10.0, True)]


@pytest.mark.parametrize("held", ["line", "document"])
def test_reverse_charge_exports_in_its_category_wherever_the_document_holds_it(held):
    assert _categories(_doc([RC], []) if held == "line" else _doc([], [RC])) == ["AE"]


def test_reverse_charge_on_the_document_covers_the_shipping_and_leaves_a_taxed_line_its_own_group():
    assert _categories(_doc([], [RC], shipping=20.0, total=120.0)) == ["AE"]
    assert _categories(_doc([VAT], [RC], tax=10.0)) == ["S"]
    assert _categories(_doc([], [WHT])) == ["Z"]


def test_a_tax_charged_on_the_document_is_refused_by_the_export_not_sent_as_untaxed():
    from celerp.exchange.en16931 import Unexportable

    with pytest.raises(Unexportable):
        _categories(_doc([], [{**VAT, "amount": Decimal("10.00")}], tax=10.0))


def test_the_editor_adds_to_its_live_total_only_what_a_document_tax_charges():
    """A reverse charge held on the document shows in the editor so it can be removed, charging
    nothing, beside a line's own tax row."""
    from fasthtml.common import to_xml
    from ui.routes.documents import _doc_tax_rows

    line_rows, stored_rows = (to_xml(part) for part in _doc_tax_rows(
        {**_doc([VAT], [RC], tax=10.0), "status": "draft"}, "EUR", True))
    assert "VAT 10" in line_rows
    def added(rows: str) -> list[Decimal]:
        """The amounts the page adds to its live total, one per stored row."""
        return [Decimal(amount) for amount in re.findall(r'data-amount="([^"]*)"', rows)]

    assert "ISP 21" in stored_rows and added(stored_rows) == [Decimal(0)]
    charged_rows = to_xml(_doc_tax_rows({**_doc([], [VAT], tax=10.0), "status": "draft"}, "EUR", True)[1])
    assert "VAT 10" in charged_rows and added(charged_rows) == [Decimal(10)]
