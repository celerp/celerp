# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""INV-026: a transfer, a stock count and a write-off are made out to no customer. Their page
shows no Customer card, no Ship To, no Customer Reference, no Sales commissions and no "Not visible
to the customer"; their lists show where the goods are (From and To on transfers, Location on
counts and write-offs) instead of an always-empty Customer column, and the stock's value at cost,
only to a role that may see costs, instead of an Amount that is always 0.00. Every other list
keeps its customer and amount."""
from __future__ import annotations

import re

import pytest
from bs4 import BeautifulSoup
from fasthtml.common import to_xml

from celerp.services.list_behavior import STOCK_LIST_TYPES, stock_list_places
from ui import i18n
from ui.i18n import t
from ui.routes.documents import _doc_detail, _list_columns, _list_table

_STOCK = ("transfer", "audit", "writeoff")


def test_one_named_set_of_stock_list_types():
    assert STOCK_LIST_TYPES == frozenset(_STOCK)


def _page(list_type: str, status: str = "draft") -> str:
    doc = {"entity_id": "list:S-1", "id": "list:S-1", "doc_type": "list", "list_type": list_type,
           "status": status, "ref_id": "S-1", "line_items": [{"name": "A", "quantity": 1}]}
    return BeautifulSoup(to_xml(_doc_detail(doc)), "html.parser").get_text(" ")


@pytest.mark.parametrize("status", ["draft", "finalized"])
@pytest.mark.parametrize("list_type", _STOCK)
def test_a_stock_list_page_has_no_customer_parts(list_type, status):
    i18n.set_lang("en")
    html = to_xml(_doc_detail({"entity_id": "list:S-1", "id": "list:S-1", "doc_type": "list",
                               "list_type": list_type, "status": status, "ref_id": "S-1",
                               "line_items": [{"name": "A", "quantity": 1}]}))
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ")
    assert soup.select(".doc-card-party") == []
    for gone in (t("th.customer"), t("page.ship_to"), t("doc.reference").rstrip(":"),
                 t("page.sales_commissions"), t("doc.not_visible_to_customer")):
        assert gone not in text, gone
    assert 'field/commission_contact_id' not in html


def test_a_quotation_keeps_its_customer_parts():
    i18n.set_lang("en")
    text = _page("quotation")
    for kept in (t("page.ship_to"), t("page.sales_commissions"), t("doc.not_visible_to_customer")):
        assert kept in text, kept


def test_where_the_goods_of_a_stock_list_are():
    # A count is at its own location, whatever its items say.
    assert stock_list_places({"list_type": "audit", "location_id": "a"}, ["b"]) == (("a",), None)
    # A write-off's goods are where its items are.
    assert stock_list_places({"list_type": "writeoff"}, ["b", "a", "b", None]) == (("a", "b"), None)
    # A transfer not moved yet leaves from where its items are; once moved, from where they were.
    assert stock_list_places({"list_type": "transfer"}, ["a"]) == (("a",), None)
    moved = {"list_type": "transfer", "moved_from_location_ids": ["a"], "moved_to_location_id": "c"}
    assert stock_list_places(moved, ["c"]) == (("a",), "c")
    # Moved before the transfer kept where its goods left from: where they are now is where they
    # went, so no From is shown (QA review).
    assert stock_list_places({"list_type": "transfer", "moved_to_location_id": "c"}, ["c"]) == ((), "c")


def _headers(html: str) -> list[str]:
    return [re.sub(r"<[^>]+>", "", h).strip() for h in re.findall(r"<th\b.*?</th>", html, re.S)]


def _row(list_type: str, **kw) -> dict:
    return {"entity_id": "list:R-1", "ref_id": "R-1", "list_type": list_type, "item_count": 2,
            "total": "0.00", "customer": None, "date": "2026-12-01", "status": "finalized", **kw}


@pytest.mark.parametrize("show_cost", [True, False])
def test_the_transfers_list_shows_from_and_to_and_cost_value(show_cost):
    i18n.set_lang("en")
    html = to_xml(_list_table([_row("transfer", locations=["Front shop"], to_location="Back store",
                                    cost_value="24.00")], list_type="transfer", show_cost=show_cost))
    headers = _headers(html)
    assert t("th.customer") not in headers and t("label.amount") not in headers
    assert headers[2:4] == [t("field.from"), t("field.to")]
    assert (t("dashboard.cost_value") in headers) is show_cost
    soup = BeautifulSoup(html, "html.parser")
    assert soup.select_one('td[data-col="from_location"]').get_text(strip=True) == "Front shop"
    assert soup.select_one('td[data-col="to_location"]').get_text(strip=True) == "Back store"
    cost = soup.select_one('td[data-col="cost_value"]')
    assert (cost is not None) is show_cost
    if show_cost:
        assert "24.00" in cost.get_text()
    assert len(soup.select("tbody tr td")) == len(headers)


@pytest.mark.parametrize("list_type", ["audit", "writeoff"])
def test_counts_and_write_offs_show_their_location(list_type):
    i18n.set_lang("en")
    html = to_xml(_list_table([_row(list_type, locations=["Back store", "Front shop"], cost_value=None)],
                              list_type=list_type, show_cost=True))
    headers = _headers(html)
    assert headers[2] == t("th.location")
    assert t("field.from") not in headers and t("th.customer") not in headers
    soup = BeautifulSoup(html, "html.parser")
    assert soup.select_one('td[data-col="stock_location"]').get_text(strip=True) == "Back store, Front shop"
    # An unknown value reads Not set, never 0.00.
    assert "0.00" not in soup.select_one('td[data-col="cost_value"]').get_text()


@pytest.mark.parametrize("list_type", ["", "quotation", "shipping_doc"])
def test_other_lists_keep_customer_and_amount(list_type):
    keys = [c["key"] for c in _list_columns(False, list_type, show_cost=True)]
    assert keys == ["ref", "doc_type", "customer", "issue_date", "items", "amount", "status"]
