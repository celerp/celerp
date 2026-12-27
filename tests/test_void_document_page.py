# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A void document's page shows its values without offering to edit them, and the Payments page
colours its net total by sign."""
from __future__ import annotations

import re
from unittest.mock import AsyncMock, patch

import pytest
from fasthtml.common import to_xml
from httpx import ASGITransport, AsyncClient

from tax_money_support import code, codes, company, doc, finalized, get, line, ok, pay, post
from test_helpers import make_test_token
from ui.routes.documents import _doc_detail

_LINE = {"line_id": "l1", "name": "Row", "description": "Row", "quantity": 1, "unit_price": 1, "line_total": 1}
_EDITS = re.compile(r'hx-(?:get="[^"]*/field/[^"]*/edit"|patch="[^"]*/field/[^"]*")')
_LOCATIONS = [{"id": "loc1", "name": "Main", "address": "1 Road"}]


def _page(doc_type: str, status: str) -> str:
    kind = "list" if doc_type == "list" else "doc"
    doc = {"entity_id": f"{kind}:v1", "id": f"{kind}:v1", "doc_type": doc_type, "status": status, "currency": "USD",
           "line_items": [_LINE], "contact_id": "contact:c1", "contact_name": "Buyer", "reference": "PO-77",
           **({"list_type": "shipping_doc"} if kind == "list" else {})}
    return to_xml(_doc_detail(doc, locations=_LOCATIONS, company_locations=_LOCATIONS))


@pytest.mark.parametrize("doc_type", ["invoice", "bill", "purchase_order", "credit_note", "memo", "list"])
def test_a_void_document_offers_no_edit(doc_type):
    html = _page(doc_type, "void")
    assert _EDITS.findall(html) == []
    assert "PO-77" in html


def test_an_issued_document_still_offers_its_edits():
    assert _EDITS.findall(_page("invoice", "final"))


async def _payments_page(docs: list[dict], query: str = "") -> str:
    from ui.app import app as ui_app
    with patch("ui.api_client.list_docs", new=AsyncMock(return_value={"items": docs})), \
         patch("ui.api_client.get_company", new=AsyncMock(return_value={"currency": "USD", "settings": {}})):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
            c.cookies.update({"celerp_token": make_test_token(role="owner")})
            r = await c.get(f"/payments?preset=all{query}")
    assert r.status_code == 200
    return r.text


def _paid(doc_type: str, amount: float, method: str = "cash") -> dict:
    return {"entity_id": f"doc:{doc_type}-{method}", "doc_number": f"{doc_type}-{method}", "doc_type": doc_type,
            "currency": "USD",
            "payments": [{"amount": amount, "method": method, "payment_date": "2026-01-02", "status": "active"}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("received,sent,alert", [(100, 40, False), (40, 40, False), (40, 100, True)])
async def test_the_net_total_is_red_only_when_negative(received, sent, alert):
    html = await _payments_page([_paid("invoice", received), _paid("bill", sent)])
    assert "val-chip" in html
    assert ("val-chip--alert" in html) is alert


_MOVES = [_paid("invoice", 100), _paid("invoice", 7, "credit_note"), _paid("credit_note", 7, "applied"),
          _paid("credit_note", 30, "refund"), _paid("bill", 50), _paid("bill", 3, "supplier_credit"),
          _paid("debit_note", 3, "applied"), _paid("debit_note", 20, "refund")]


@pytest.mark.asyncio
async def test_a_refund_counts_the_way_its_money_went_and_an_applied_credit_moves_none():
    chips = re.findall(r'class="val-chip[^"]*">([^<]*)<', await _payments_page(_MOVES))
    assert [re.search(r"[\d.,]+", chip).group() for chip in chips] == ["120.00", "80.00", "40.00"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tab,shown", [("received", {"invoice-cash", "debit_note-refund"}),
                                       ("sent", {"bill-cash", "credit_note-refund"})])
async def test_the_tabs_list_the_payments_their_total_counts(tab, shown):
    html = await _payments_page(_MOVES, f"&tab={tab}")
    assert {d["doc_number"] for d in _MOVES if f">{d['doc_number']}<" in html} == shown


def _chips(html: str) -> list[str]:
    return [re.search(r"-?[\d.,]+", chip).group() for chip in re.findall(r'class="val-chip[^"]*">([^<]*)<', html)]


async def _browse(client, auth, monkeypatch, query: str = "preset=all") -> str:
    """The Payments page over the real API."""
    from ui.app import app as ui_app
    token = auth["headers"]["Authorization"].split()[1]

    async def list_docs(_token, params=None):
        return (await client.get("/docs", headers=auth["headers"], params=params or {})).json()
    monkeypatch.setattr("ui.api_client.list_docs", list_docs)
    monkeypatch.setattr("ui.api_client.get_company", AsyncMock(return_value={"currency": "USD", "settings": {}}))
    async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
        c.cookies.update({"celerp_token": token})
        r = await c.get(f"/payments?{query}")
    assert r.status_code == 200
    return r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("withheld", [0.0, 20.0])
async def test_full_payment_refund_offsets_original_cash(client, session, monkeypatch, withheld):
    """A payment given back in full is money in on its own day and money out on the day of the refund."""
    auth = await company(session)
    saved = await codes(client, auth, [code("EWT 2", 2, "sales", "withholding", withholding_point="payment")])
    inv = (await finalized(client, auth, await doc(client, auth, "invoice", [line(1000.0)])))["id"]
    part = [{"code_id": saved["EWT 2"]["id"], "amount": withheld}] if withheld else None
    ok(await pay(client, auth, inv, 1000.0 - withheld, part, date="2026-01-10"))
    cash = f"{1000 - withheld:,.2f}"
    [payment] = (await get(client, auth, inv))["payments"]
    ok(await post(client, auth, f"/docs/{inv}/refund", {
        "payment_index": payment["index"], "amount": 1000.0 - withheld, "payment_date": "2026-02-10"}))
    html = await _browse(client, auth, monkeypatch)
    assert _chips(html) == [cash, cash, "0.00"]
    assert html.count(">Refund<") == 1
    january = await _browse(client, auth, monkeypatch, "preset=custom&from=2026-01-01&to=2026-01-31")
    assert _chips(january) == [cash, "0.00", cash]


@pytest.mark.asyncio
async def test_payment_totals_exclude_withholding(client, session, monkeypatch):
    auth = await company(session)
    saved = await codes(client, auth, [code("VAT", 7, "sales"),
                                       code("EWT 2", 2, "sales", "withholding", withholding_point="payment")])
    inv = (await finalized(client, auth, await doc(client, auth, "invoice", [line(1000.0, saved["VAT"]["id"])])))["id"]
    ok(await pay(client, auth, inv, 1050.0, [{"code_id": saved["EWT 2"]["id"], "amount": 20.0}]))
    assert (await get(client, auth, inv))["status"] == "paid"
    assert _chips(await _browse(client, auth, monkeypatch)) == ["1,050.00", "0.00", "1,050.00"]


@pytest.mark.asyncio
async def test_recent_payment_on_document_beyond_first_5000_is_counted():
    from ui.app import app as ui_app
    docs = [{"entity_id": f"doc:{n}", "doc_type": "invoice", "currency": "USD"} for n in range(5000)] + [
        _paid("invoice", 500)]

    async def list_docs(_token, params=None):
        first = int((params or {}).get("offset", 0))
        size = (params or {}).get("limit")
        return {"items": docs[first:first + size if size else None], "total": len(docs)}
    with patch("ui.api_client.list_docs", new=list_docs), \
         patch("ui.api_client.get_company", new=AsyncMock(return_value={"currency": "USD", "settings": {}})):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
            c.cookies.update({"celerp_token": make_test_token(role="owner")})
            html = (await c.get("/payments?preset=all")).text
    assert _chips(html) == ["500.00", "0.00", "500.00"]
    assert html.count(">invoice-cash<") == 1
