# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""INV-005: Sold, Archived and Disposed are the Inventory page under their own menu entries, with
the same layout (cards, filters, table, footer). Each is titled as its menu entry, and its one
card counts that view; no All card counts the view while leading back to the whole inventory."""
from __future__ import annotations

import pytest
from bs4 import BeautifulSoup
from fasthtml.common import to_xml

from ui.i18n import t
from ui.routes.inventory import _STATUS_VIEW_TITLES, _inventory_status_cards


@pytest.mark.parametrize("status", ["sold", "archived", "disposed"])
def test_a_status_view_has_its_one_card_selected(status):
    soup = BeautifulSoup(to_xml(_inventory_status_cards({status: 3}, status)), "html.parser")
    cards = soup.select("a.status-card")
    assert len(cards) == 1
    assert cards[0].select_one(".status-card-count").get_text(strip=True) == "3"
    assert "status-card--active" in cards[0].get("class", [])


def test_the_inventory_keeps_its_all_card():
    soup = BeautifulSoup(to_xml(_inventory_status_cards({"available": 5, "reserved": 1}, "")), "html.parser")
    labels = [c.get_text(strip=True) for c in soup.select("a.status-card .status-card-label")]
    assert t("doc.all") in labels


def test_each_status_view_is_titled_as_its_menu_entry():
    assert _STATUS_VIEW_TITLES == {"sold": "nav.sold_inventory", "archived": "nav.archived_inventory",
                                   "disposed": "nav.disposed_inventory"}


def _total_card(status: str, **kwargs):
    soup = BeautifulSoup(to_xml(_inventory_status_cards({status: 3}, status, currency="USD", **kwargs)), "html.parser")
    (card,) = soup.select("a.status-card")
    value = card.select_one(".status-card-total")
    return (card.select_one(".status-card-label").get_text(strip=True), card.select_one(".status-card-count").get_text(strip=True),
            value.get_text(strip=True) if value else None, soup.select_one(".status-cards").get("style"))


@pytest.mark.parametrize("status", ["sold", "archived", "disposed"])
def test_each_status_view_has_the_same_total_card(status):
    """INV-036: Sold, Archived and Disposed show one Total card alike: its count and, to a role that
    may see costs (the API sends cost_by_status only then), the stock value at cost, the inventory
    cards' own value (GEN-095). Without it the card shows its count alone, on Sold too."""
    assert _total_card(status, cost_by_status={status: "12.50"}) == (t("chip.total"), "3", "$12.50",
                                                                    _total_card("archived", cost_by_status={})[3])
    assert _total_card(status)[:3] == (t("chip.total"), "3", None)


@pytest.mark.parametrize("status", ["sold", "archived", "disposed"])
def test_each_status_view_labels_its_search_alike(status):
    """INV-036: every view's search reads "Search <view> inventory" (inventory.search_<view>);
    a view whose label no catalog has yet reads "Search inventory", never the key."""
    from ui.routes.inventory import _STATUS_SEARCH_LABELS, _search_label
    key = f"inventory.search_{status}"
    assert _STATUS_SEARCH_LABELS[status] == key
    expected = t(key) if t(key) != key else t("inventory.search_any")
    assert _search_label(status) == expected


async def test_a_role_without_costs_sees_only_the_sold_count(client, session):
    """INV-036: /items/valuation?status=sold sends cost_by_status only to a role holding
    view_inventory_costs, so the Sold Total card shows a manager without it the count alone."""
    from test_helpers import grant_permission, perm_setup, sell_item
    ctx = await perm_setup(client, session, currency="USD")
    await grant_permission(client, ctx["admin_h"], "view_inventory_costs", "admin")
    await sell_item(client, ctx["admin_h"], ctx["item_id"])

    def sold(headers):
        return client.get("/items/valuation", params={"status": "sold"}, headers=headers)

    owner, manager = (await sold(ctx["admin_h"])).json(), (await sold(ctx["manager_h"])).json()
    assert owner["count_by_status"].get("sold") == manager["count_by_status"].get("sold") == 1
    assert "sold" in owner["cost_by_status"]
    assert "cost_by_status" not in manager and "cost_total" not in manager
    soup = BeautifulSoup(to_xml(_inventory_status_cards(manager["count_by_status"], "sold", currency="USD",
                                                        cost_by_status=manager.get("cost_by_status"))), "html.parser")
    (card,) = soup.select("a.status-card")
    assert card.select_one(".status-card-count").get_text(strip=True) == "1"
    assert card.select_one(".status-card-total") is None
