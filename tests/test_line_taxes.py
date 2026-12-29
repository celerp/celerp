# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A line's taxes follow its amount, and every view reads its rate the same way.

A line edit recomputes each tax amount on the line from its rate, so the tax rows of
the summary agree with the subtotal and total. The tax select and the TAX % cell read
the line's rate from its taxes, or its tax_rate when it has none."""
from __future__ import annotations

import re

import pytest
from fasthtml.common import to_xml

from line_actions_support import h, state  # noqa: F401
from test_helpers import doc_version, with_versions

_L0 = "11111111-1111-4111-8111-111111111111"


@pytest.mark.asyncio
async def test_a_quantity_edit_recomputes_the_line_tax_amounts(client, h):
    r = await client.post("/docs", headers=h, json={"doc_type": "invoice", "line_items": [
        {"description": "Serum", "quantity": 5, "unit_price": 29, "line_total": 145,
         "taxes": [{"code": "VAT", "rate": 10}]}]})
    assert r.status_code == 200, r.text
    d = r.json()["id"]
    lines = [dict(li) for li in (await state(client, h, d))["line_items"]]
    assert lines[0]["taxes"][0]["amount"] == 14.5
    # The editor sends the stored taxes back as they are, old amount included.
    lines[0].update(quantity=6, line_total=174)
    r = await client.patch(f"/docs/{d}", headers=h, json={"expected_version": await doc_version(client, h, d), "fields_changed": {
        "line_items": {"new": lines}, "subtotal": {"new": 174}, "tax": {"new": 17.4}, "total": {"new": 191.4}}})
    assert r.status_code == 200, r.text
    assert (await state(client, h, d))["line_items"][0]["taxes"][0]["amount"] == 17.4


def _render(status: str, li: dict, company_taxes: list[dict] | None = None) -> str:
    from ui.routes.documents import _doc_detail
    d = {"entity_id": "doc:inv-1", "doc_type": "invoice", "status": status, "ref_id": "I-1",
         "line_items": [{"line_id": _L0, "sku": "S-1", "quantity": 6, "unit_price": 29,
                         "line_total": 174, **li}]}
    return to_xml(_doc_detail(d, company_taxes=with_versions(company_taxes or [])))


def _selected_tax(html: str) -> str:
    # The last select is the line's; the first belongs to the blank row template.
    select = re.findall(r'<select[^>]*data-name="tax_select".*?</select>', html, re.S)[-1]
    return re.search(r"<option[^>]*selected[^>]*>([^<]*)</option>", select).group(1)


def test_the_tax_select_names_a_configured_tax_the_line_carries():
    html = _render("draft", {"taxes": [{"code": "VAT 10%", "rate": 10, "amount": 17.4}]},
                   [{"name": "VAT 10%", "rate": 10}])
    assert _selected_tax(html) == "VAT 10% (10%)"


def test_the_tax_select_names_a_line_tax_the_company_has_not_configured():
    html = _render("draft", {"taxes": [{"code": "VAT", "rate": 10, "amount": 17.4}]},
                   [{"name": "Standard Tax", "rate": 0}])
    assert _selected_tax(html) == "VAT (10%)"


# An issued line's tax reads as a rate, 0% when the line charges none. GEN-103: only a value the
# user can still set reads Not set, and an issued line's tax can no longer be set, so a tax never
# set reads 0% there too.
@pytest.mark.parametrize("li, shown", [
    ({"taxes": [{"code": "VAT", "rate": 10, "amount": 17.4}]}, "10%"),
    ({"taxes": [{"code": "A", "rate": 5}, {"code": "B", "rate": 2.5}]}, "7.5%"),
    ({"tax_rate": 7}, "7%"),
    ({}, "0%"),
    ({"taxes": []}, "0%"),
])
def test_the_tax_cell_reads_the_line_taxes(li, shown):
    html = _render("sent", li)
    assert re.search(r'<td class="col-tax">([^<]*)</td>', html).group(1) == shown


def test_an_issued_tax_never_set_reads_zero():
    html = _render("sent", {"taxes": None})
    assert re.search(r'<td class="col-tax">(.*?)</td>', html, re.S).group(1) == "0%"


@pytest.mark.parametrize("li, shown", [({"discount_pct": 5}, "5%"), ({"discount_pct": 12.5}, "12.5%"),
                                       ({"discount_pct": 0}, "0%"), ({}, "0%")])
def test_the_discount_cell_reads_a_rate_and_zero_as_zero(li, shown):
    html = _render("sent", li)
    assert re.search(r'<td class="col-disc">([^<]*)</td>', html).group(1) == shown
