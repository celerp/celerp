# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""List cards, inventory filters and empty states agree with the rows they describe."""
from __future__ import annotations

import re

import pytest
from fasthtml.common import to_xml

from ui.components.table import empty_state_cta
from ui.routes import documents as docs
from ui.routes import inventory as inv


@pytest.mark.parametrize("doc_type", ["bill", "memo", "consignment_in", "credit_note", "debit_note"])
def test_the_all_card_is_the_list_it_opens(doc_type):
    """All counts every issued and void document, so its list asks for exactly those."""
    state = {"type": doc_type}
    assert docs._doc_card_active(state, doc_type) == "all"
    params = docs._doc_api_params(state, "", "", limit=None)
    assert params["exclude_status"] == "draft" and "all_issued" not in params


def test_the_invoice_list_still_opens_on_all_issued():
    assert docs._doc_card_active({"type": "invoice"}, "invoice") == "all_issued"


def test_valid_until_is_edited_as_a_date():
    assert "valid_until" in docs._LIST_DATE_FIELDS


def test_a_selection_adds_up_in_the_company_currency():
    """As the cards: at the document's own rate, and out of the totals when it has none."""
    rows = [{"entity_id": "doc:1", "doc_type": "invoice", "total": "10", "currency": "USD"},
            {"entity_id": "doc:2", "doc_type": "invoice", "total": "10", "currency": "EUR", "conversion_rate": 1.5},
            {"entity_id": "doc:3", "doc_type": "invoice", "total": "10", "currency": "EUR"}]
    html = to_xml(docs._doc_table(rows, doc_type="invoice", currency="USD"))
    assert re.findall(r'data-total="([^"]*)"', html) == ["10.00", "15.00", "0.00"]
    assert html.count("data-unvalued") == 1


def test_the_filter_bar_keeps_several_values_of_one_column():
    p = {"location_id": "l1,l2", "inventory_type": "stocked,component", "category": "gone"}
    html = to_xml(inv._inventory_filters(p, {"Rings": 2}, None, [{"id": "l1", "name": "Shop"}, {"id": "l2", "name": "Store"}]))
    for value, label in (("l1,l2", "Shop, Store"), ("stocked,component", None), ("gone", "gone")):
        assert f'<option value="{value}" selected' in html
        assert label is None or f">{label}<" in html


@pytest.mark.parametrize("key", ["min_price", "max_qty", "category", "location_id", "on_memo_to", "source", "skus"])
def test_no_match_never_reads_as_an_empty_inventory(key):
    html = to_xml(inv._inventory_empty_state({key: "1"}, {}, "owner"))
    assert "No items in inventory" not in html and "Clear" in html and 'href="/inventory"' in html


def test_further_actions_never_take_the_place_of_the_message():
    html = to_xml(empty_state_cta("Nothing here", more=("Import",)))
    assert html.index("Nothing here") < html.index("empty-state-cta-actions")


@pytest.mark.asyncio
@pytest.mark.parametrize("docs_on", [True, False])
async def test_a_production_order_is_offered_only_with_documents_on(monkeypatch, docs_on):
    from ui.routes import manufacturing as mfg

    async def company(_token):
        return {"settings": {}}

    monkeypatch.setattr(mfg, "_get_company", company)
    monkeypatch.setattr(mfg, "_get_role", lambda _r: "owner")
    monkeypatch.setattr(mfg, "can_open", lambda _c, module: docs_on and module == "celerp-docs")
    assert await mfg._can_create_order(None, "t") is docs_on
