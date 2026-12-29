# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Transfers, stock counts and write-offs have no customer: their pages show where the goods are
and no sales fields, and the lists page names locations in place of a customer and an amount."""

from __future__ import annotations

import re

import pytest
from fasthtml.common import to_xml

from test_posting_roles_kept_stock import _ok
from test_transfer_line_quantity import _location, _lot, _transfer
from ui import i18n
from ui.routes.documents import _doc_detail, _list_table

STOCK_TYPES = ("transfer", "audit", "writeoff")
_LOCATIONS = [{"id": "loc-1", "name": "Bangkok"}, {"id": "loc-2", "name": "Chiang Mai"}]


def _page(list_type: str, **state) -> str:
    i18n.set_lang("en")
    return to_xml(_doc_detail(
        {"entity_id": "list:L-1", "doc_type": "list", "list_type": list_type, "status": "draft", "goods_locations": ["loc-1"],
         "line_items": [{"item_id": "item:1", "name": "Lot", "quantity": 1}], **state},
        item_meta_map={"item:1": {"location_id": "loc-1"}}, locations=_LOCATIONS, role="owner"))


_SALES_FIELDS = ("contact_id", "contact_tax_id", "shipping_attn", "commission_contact_id", "commission_rate_pct")


@pytest.mark.parametrize("list_type", STOCK_TYPES)
def test_a_stock_list_page_shows_its_location_and_no_sales_fields(list_type):
    html = _page(list_type, location_id="loc-1")
    assert [f for f in _SALES_FIELDS if f"/field/{f}/edit" in html] == []
    assert i18n.t("page.ship_to") not in html and i18n.t("doc.reference") not in html
    assert i18n.t("doc.this_will_not_be_seen_by_your_clients") not in html
    assert "Bangkok" in html and i18n.t("doc.status") in html
    assert "/field/reference/edit" in html


@pytest.mark.parametrize("list_type", STOCK_TYPES)
def test_a_stock_list_page_has_no_empty_totals_box_and_its_places_read_like_the_other_labels(list_type):
    html = _page(list_type, location_id="loc-1")
    assert "doc-section--totals" not in html and "doc-section--totals" in _page("quotation")
    labels = [re.sub(r"<[^>]+>", "", x) for x in re.findall(r'<div class="meta-label">(.*?)</div>', html, re.S)]
    assert labels and all(x.strip().endswith(":") for x in labels), labels


def test_a_quotation_page_keeps_its_customer_and_commissions():
    html = _page("quotation")
    assert [f for f in _SALES_FIELDS if f"/field/{f}/edit" not in html] == []
    assert i18n.t("page.ship_to") in html


def _table(list_type: str, *rows: dict) -> tuple[list[str], str]:
    i18n.set_lang("en")
    html = to_xml(_list_table([{"entity_id": "list:1", "ref_id": "L-1", "item_count": 1, "total": "0", **r} for r in rows],
                              list_type=list_type))
    return [re.sub(r"<[^>]+>", "", h).strip() for h in re.findall(r"<th\b.*?</th>", html, re.S)], html


@pytest.mark.parametrize("list_type,places", [("transfer", ["From", "To"]), ("audit", ["Location"]), ("writeoff", ["Location"])])
def test_a_stock_list_table_names_locations_instead_of_customer_and_amount(list_type, places):
    headers, html = _table(list_type, {"list_type": list_type, "from_location": "Bangkok", "to_location": "Chiang Mai"})
    assert [h for h in headers if h in ("From", "To", "Location")] == places
    assert "Customer" not in headers and "Amount" not in headers
    assert "Bangkok" in html and ("Chiang Mai" in html) == (list_type == "transfer")
    assert len(re.findall(r"<td\b", html)) == len(headers)


def test_the_table_of_every_type_shows_no_amount_for_a_stock_list():
    headers, html = _table("", {"list_type": "transfer"}, {"list_type": "quotation", "total": "12"})
    assert "Customer" in headers and "Amount" in headers
    assert "0.00" not in html and "12.00" in html


@pytest.mark.asyncio
async def test_the_index_names_where_the_goods_leave_and_arrive(session, client, auth):
    here, there = await _location(client, auth, "Here"), await _location(client, auth, "There")
    tr = await _transfer(client, auth, await _lot(client, auth, 4, here), 4, there)

    async def row() -> dict:
        rows = (await _ok(client, auth, "GET", "/lists?list_type=transfer"))["items"]
        return next(r for r in rows if r["id"] == tr)

    assert ((await row())["from_location"], (await row())["to_location"]) == ("Here", "There")
    await _ok(client, auth, "POST", f"/lists/{tr}/move", {})
    assert ((await row())["from_location"], (await row())["to_location"]) == ("Here", "There")


@pytest.mark.asyncio
async def test_the_index_names_the_location_a_count_is_for(session, client, auth):
    here = await _location(client, auth, "Here")
    await _lot(client, auth, 4, here)
    count = (await _ok(client, auth, "POST", "/lists/audit", {"location_id": here}))["id"]
    rows = (await _ok(client, auth, "GET", "/lists?list_type=audit"))["items"]
    assert next(r for r in rows if r["id"] == count)["from_location"] == "Here"


@pytest.mark.parametrize("labels", [False, True])
@pytest.mark.parametrize("list_type,offered", [("transfer", False), ("quotation", True)])
def test_an_issued_transfer_offers_no_way_to_free_its_goods(monkeypatch, list_type, offered, labels):
    """Printing labels brings the line actions to the page; it offers none that act on stock."""
    monkeypatch.setattr("celerp.modules.slots.get",
                        lambda slot: [{"_module": "celerp-labels"}] if labels and slot == "bulk_action" else [])
    html = _page(list_type, status="finalized")
    assert ("li-bulk-select" in html) == (labels or offered)
    for action in ("li-revert", "li-reserve"):
        assert (f'value="{action}"' in html) == offered
    assert "col-item-status" in html


def test_a_transfer_to_issue_again_says_what_to_do():
    said = "The goods on this transfer are not held yet. Check where they are going, then issue it."
    assert said in _page("transfer", issue_again=True)
    assert said not in _page("transfer") and said not in _page("quotation", issue_again=True)


def test_an_adjusted_count_names_the_lots_it_left():
    said = "Not adjusted: A-1, A-2. Their stock changed after this count was started"
    assert said in _page("audit", status="closed", result="stock_adjusted", not_adjusted=["A-1", "A-2"])
    assert "Not adjusted" not in _page("audit", status="closed", result="stock_adjusted", not_adjusted=[])


async def test_where_the_goods_are_does_not_depend_on_the_page_of_lines(session, client, auth):
    """A long transfer shows its lines a page at a time: From names every place the goods leave
    on each page, before and after they are received."""
    places = [await _location(client, auth, name) for name in ("Here", "There", "Away")]
    lots = [await _lot(client, auth, 1, place) for place in places[:2]]
    tr = (await _ok(client, auth, "POST", "/lists", {
        "list_type": "transfer", "to_location_id": places[2],
        "line_items": [{"item_id": lot, "quantity": 1} for lot in lots]}))["id"]

    async def shown() -> list:
        return [(await client.get(f"/lists/{tr}/page", headers=auth["headers"], params={"offset": i, "limit": 1}))
                .json()["goods_locations"] for i in range(2)]
    assert await shown() == [places[:2]] * 2
    await _ok(client, auth, "POST", f"/lists/{tr}/finalize", {})
    await _ok(client, auth, "POST", f"/lists/{tr}/move", {})
    assert await shown() == [places[:2]] * 2
