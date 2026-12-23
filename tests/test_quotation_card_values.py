# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Quotations list: each status card shows its count and the value quoted (GEN-070), on the
cards of the design standard (GEN-095): All, Draft, Issued, Sent, Accepted, Expired and Void.
Values are in the company currency; a quotation in another currency has no rate to convert by,
so it is counted, left out of the values, and the page says how many were left out."""
from __future__ import annotations

import re

import pytest
from fasthtml.common import to_xml

from test_helpers import register_admin
from ui.i18n import t
from ui.routes.documents import _list_status_cards


def _h(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


async def _quote(client, tok, total: float, currency: str | None = None) -> str:
    body = {"list_type": "quotation", "contact_name": "Ann",
            "line_items": [{"name": "Ring", "quantity": 1, "unit_price": total, "line_total": total}],
            "subtotal": total, "total": total, **({"currency": currency} if currency else {})}
    r = await client.post("/lists", json=body, headers=_h(tok))
    assert r.status_code == 200, r.text
    return r.json()["id"]


@pytest.mark.asyncio
async def test_the_summary_values_each_status_in_the_company_currency(client):
    tok = await register_admin(client)
    currency = (await client.get("/companies/me", headers=_h(tok))).json().get("currency") or "USD"
    other = "EUR" if currency != "EUR" else "GBP"
    await _quote(client, tok, 100)                      # draft
    await _quote(client, tok, 7, currency=other)        # draft, another currency
    issued = await _quote(client, tok, 200)
    to_invoice = await _quote(client, tok, 300)
    to_memo = await _quote(client, tok, 400)
    voided = await _quote(client, tok, 50)
    for eid in (issued, to_invoice, to_memo, voided):
        assert (await client.post(f"/lists/{eid}/finalize", headers=_h(tok))).status_code == 200
    assert (await client.post(f"/lists/{to_invoice}/convert", json={"target_type": "invoice"}, headers=_h(tok))).status_code == 200
    assert (await client.post(f"/lists/{to_memo}/convert", json={"target_type": "memo"}, headers=_h(tok))).status_code == 200
    assert (await client.post(f"/lists/{voided}/void", json={}, headers=_h(tok))).status_code == 200

    s = (await client.get("/lists/summary", params={"list_type": "quotation"}, headers=_h(tok))).json()
    assert s["draft_count"] == 2 and s["draft_total"] == "100.00"
    assert s["converted_to_invoice_total"] == "300.00"
    assert s["converted_to_memo_total"] == "400.00"
    assert s["total_by_status"]["void"] == "50.00"
    issued_total = sum(float(v) for st, v in s["total_by_status"].items() if st not in ("draft", "void"))
    assert issued_total == pytest.approx(900)
    assert s["unvalued_count"] == 1
    # The finalized quotations by the status they show: none was sent or accepted yet.
    assert s["count_by_status_key"] == {"issued": 1} and s["total_by_status_key"] == {"issued": "200.00"}
    # The figures already there keep their meaning.
    assert s["total_count"] == 6 and s["all_issued_count"] == 3


def _cards(html: str) -> dict[str, tuple[str, str | None]]:
    out = {}
    for card in re.findall(r'<a [^>]*class="status-card[^"]*"[^>]*>(.*?)</a>', html, re.S):
        label = re.search(r'status-card-label">([^<]*)<', card).group(1)
        count = re.search(r'status-card-count">([^<]*)<', card).group(1)
        total = re.search(r'status-card-total">([^<]*)<', card)
        out[label] = (count, total.group(1) if total else None)
    return out


_SUMMARY = {
    "draft_count": 2, "draft_total": 100.0, "all_issued_count": 3,
    "converted_to_memo_count": 1, "converted_to_memo_total": 400.0,
    "converted_to_invoice_count": 1, "converted_to_invoice_total": 300.0,
    "count_by_status": {"draft": 2, "final": 1, "closed": 2, "void": 1},
    "total_by_status": {"draft": 100.0, "final": 200.0, "closed": 700.0, "void": 50.0},
    "count_by_status_key": {"issued": 1}, "total_by_status_key": {"issued": 200.0},
    "unvalued_count": 0,
}


def test_quotation_cards_show_count_and_value():
    html = to_xml(_list_status_cards(_SUMMARY, list_type="quotation", currency="USD"))
    cards = _cards(html)
    assert list(cards) == [t("doc.all"), t("status.draft"), t("enum.doc_status.issued"), t("enum.doc_status.sent"),
                           t("enum.doc_status.accepted"), t("enum.doc_status.expired"), t("enum.doc_status.void")]
    assert cards[t("doc.all")] == ("3", "$900.00")
    assert cards[t("status.draft")] == ("2", "$100.00")
    assert cards[t("enum.doc_status.issued")] == ("1", "$200.00")
    assert cards[t("enum.doc_status.sent")][0] == "0"
    assert cards[t("enum.doc_status.accepted")][0] == "0"
    assert cards[t("enum.doc_status.expired")][0] == "0"
    assert cards[t("enum.doc_status.void")] == ("1", "$50.00")


def test_quotation_cards_say_how_many_quotations_the_values_leave_out():
    html = to_xml(_list_status_cards({**_SUMMARY, "unvalued_count": 2}, list_type="quotation", currency="USD"))
    assert t("chip.not_in_totals", n=2) in html
    assert t("chip.not_in_totals", n=2) not in to_xml(_list_status_cards(_SUMMARY, list_type="quotation", currency="USD"))


@pytest.mark.parametrize("list_type", ["transfer", "writeoff", "audit", "shipping_doc"])
def test_lists_with_no_quoted_value_keep_count_only_cards(list_type):
    cards = _cards(to_xml(_list_status_cards(_SUMMARY, list_type=list_type, currency="USD")))
    assert cards and all(total is None for _count, total in cards.values())
