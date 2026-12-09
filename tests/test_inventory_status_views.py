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
