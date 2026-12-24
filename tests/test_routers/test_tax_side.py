# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A document carries only taxes for its own side.

Withholding tax (TH WHT, PH EWT, ID PPh, IN TDS) is a purchase tax. On a sale it would be
netted into output tax, so a sales document refuses it, naming the tax. A tax below zero is
refused on either side, and a sales-only tax is refused on a purchase.
"""
from __future__ import annotations

import datetime as dt

import pytest

from test_helpers import new_rows, save_taxes

from celerp.tax_regimes import get_regime, taxes_on
from test_money_boundary import _company, _je
from ui.i18n import refusal_text

_WHT = {"code": "WHT 3%", "rate": -3.0, "order": 1, "is_compound": False}
_VAT = {"code": "VAT 7%", "rate": 7.0, "order": 0, "is_compound": False}

_DAY = dt.date(2026, 10, 1)  # the day a document charges its taxes on


async def _with_taxes(client, session, country: str) -> dict:
    auth = await _company(session, "THB")
    r = await save_taxes(client, auth["headers"], new_rows(get_regime(country)["taxes"]))
    assert r.status_code == 200, r.text
    return auth


def _doc(doc_type: str, *, doc_taxes=(), line_taxes=None, line_tax_rate=None) -> dict:
    line = {"description": "Service", "quantity": 1, "unit_price": 1000.0}
    if line_taxes is not None:
        line["taxes"] = line_taxes
    if line_tax_rate is not None:
        line["tax_rate"] = line_tax_rate
    return {"doc_type": doc_type, "line_items": [line], "doc_taxes": list(doc_taxes)}


@pytest.mark.asyncio
@pytest.mark.parametrize("doc_type", ["invoice", "credit_note", "memo", "proforma"])
async def test_a_sales_document_with_withholding_tax_is_refused_naming_the_tax(client, session, doc_type):
    auth = await _with_taxes(client, session, "TH")
    withholding = {**_WHT, "rate": 3.0}
    for payload in (_doc(doc_type, doc_taxes=[_VAT, withholding]), _doc(doc_type, line_taxes=[withholding])):
        r = await client.post("/docs", headers=auth["headers"], json=payload)
        assert r.status_code == 422, r.text
        assert "WHT 3%" in refusal_text(r.json()["detail"])
        assert "sales document" in refusal_text(r.json()["detail"])


@pytest.mark.asyncio
async def test_a_negative_rate_no_tax_list_names_is_refused_on_a_sale(client, session):
    auth = await _with_taxes(client, session, "TH")
    r = await client.post("/docs", headers=auth["headers"], json=_doc("invoice", line_tax_rate=-3.0))
    assert r.status_code == 422, r.text
    r = await client.post("/docs", headers=auth["headers"],
                          json=_doc("invoice", doc_taxes=[{**_WHT, "code": "Withheld"}]))
    assert r.status_code == 422 and "Withheld" in refusal_text(r.json()["detail"])


@pytest.mark.asyncio
async def test_withholding_added_to_a_draft_invoice_is_refused_and_the_draft_keeps_its_taxes(client, session):
    auth = await _with_taxes(client, session, "TH")
    r = await client.post("/docs", headers=auth["headers"], json=_doc("invoice", doc_taxes=[_VAT]))
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    r = await client.patch(f"/docs/{doc_id}", headers=auth["headers"],
                           json={"fields_changed": {"doc_taxes": {"new": [_VAT, _WHT]}}})
    assert r.status_code == 422 and "WHT 3%" in refusal_text(r.json()["detail"])
    doc = (await client.get(f"/docs/{doc_id}", headers=auth["headers"])).json()
    assert [t["code"] for t in doc["doc_taxes"]] == ["VAT 7%"]
    assert doc["total"] == pytest.approx(1070.0)


@pytest.mark.asyncio
async def test_a_negative_rate_is_refused_on_a_bill(client, session):
    """Tax withheld from a supplier is a withholding code with a positive rate; a negative rate
    on a bill is refused naming it."""
    auth = await _with_taxes(client, session, "TH")
    r = await client.post("/docs", headers=auth["headers"], json=_doc("bill", doc_taxes=[_VAT, _WHT]))
    assert r.status_code == 422, r.text
    assert "WHT 3%" in refusal_text(r.json()["detail"]) and "below zero" in refusal_text(r.json()["detail"])


@pytest.mark.asyncio
async def test_a_sales_only_tax_is_refused_on_a_purchase_bill(client, session):
    auth = await _with_taxes(client, session, "MY")
    r = await client.post("/docs", headers=auth["headers"],
                          json=_doc("bill", line_taxes=[{"code": "Sales Tax 10%", "rate": 10.0, "order": 0, "is_compound": False}]))
    assert r.status_code == 422, r.text
    assert "Sales Tax 10%" in refusal_text(r.json()["detail"]) and "purchase document" in refusal_text(r.json()["detail"])


@pytest.mark.asyncio
async def test_a_tax_amount_below_zero_is_refused_and_a_draft_keeps_its_tax(client, session):
    """A tax amount below zero, sent with no rate, is refused when the document is written, so
    no negative output tax can reach a posting."""
    auth = await _with_taxes(client, session, "TH")
    body = {"doc_type": "invoice", "line_items": [{"description": "Service", "quantity": 1, "unit_price": 1000.0}],
            "subtotal": 1000.0, "tax": -30.0, "total": 970.0}
    r = await client.post("/docs", headers=auth["headers"], json=body)
    assert r.status_code == 422, r.text
    assert "below zero" in refusal_text(r.json()["detail"])
    r = await client.post("/docs", headers=auth["headers"], json={**body, "tax": 30.0, "total": 1030.0})
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    r = await client.patch(f"/docs/{doc_id}", headers=auth["headers"], json={"fields_changed": {"tax": {"new": -30.0}}})
    assert r.status_code == 422, r.text
    assert (await client.get(f"/docs/{doc_id}", headers=auth["headers"])).json()["tax"] == pytest.approx(30.0)


@pytest.mark.asyncio
async def test_a_no_tax_invoice_posts_no_zero_lines(client, session):
    auth = await _with_taxes(client, session, "TH")
    r = await client.post("/docs", headers=auth["headers"], json=_doc("invoice"))
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    assert (await client.post(f"/docs/{doc_id}/finalize", headers=auth["headers"])).status_code == 200
    lines = await _je(session, auth, f"je:auto:{doc_id}:fin")
    assert lines and all(d or c for _, d, c in lines), lines
    assert sum(d for _, d, _ in lines) == pytest.approx(sum(c for _, _, c in lines)) == pytest.approx(1000.0)


def test_each_document_offers_only_taxes_for_its_side():
    """The tax picker and the taxes a new document starts with list only taxes for the
    document's side: no withholding on a sale, no sales-only tax on a purchase."""
    from fasthtml.common import to_xml

    from ui.routes.documents import _doc_detail

    th = taxes_on(get_regime("TH")["taxes"], dt.date.today())

    def picker(doc_type: str) -> str:
        doc = {"entity_id": "doc:1", "doc_type": doc_type, "status": "draft", "ref_id": "D-1",
               "line_items": [{"description": "Service", "quantity": 1, "unit_price": 1000.0}]}
        return to_xml(_doc_detail(doc, company_taxes=th))

    assert "WHT 3%" not in picker("invoice") and "VAT 7%" in picker("invoice")
    assert "WHT 3%" in picker("bill")

    from celerp.tax_regimes import taxes_for

    def side(tax_types: tuple[str, ...]) -> list[str]:
        return [t["name"] for t in th if t["tax_type"] in tax_types]

    assert side(("purchase",)) and [t["name"] for t in taxes_for(th, "invoice")] == side(("both", "sales"))
    assert [t["name"] for t in taxes_for(th, "bill")] == side(("both", "purchase"))
    assert "Sales Tax 10%" not in [t["name"] for t in taxes_for(get_regime("MY")["taxes"], "bill")]


def test_a_new_line_starts_with_the_default_tax_for_its_side():
    """A new line takes its document side's default tax: never a withholding tax on a sale or a purchase."""
    from celerp.tax_regimes import default_line_taxes

    th = get_regime("TH")["taxes"]
    assert [t["code"] for t in default_line_taxes(th, "invoice", _DAY, doc=None)] == ["VAT 7%"]
    assert [t["code"] for t in default_line_taxes(th, "bill", _DAY, doc=None)] == ["VAT 7%"]
