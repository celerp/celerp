# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""GEN-075: an empty Inventory list reads through the one shared empty-state card, whatever
emptied it: one sentence, the primary action the toolbar offers (Add item), a secondary Import,
each only for a role that may use it."""

from __future__ import annotations

import pytest
from fasthtml.common import to_xml

from ui.i18n import t
from ui.routes.inventory import COST_REVIEW_FILTER, DEMO_ITEMS_FILTER, _inventory_empty_state


def _html(p: dict | None = None, role: str = "owner") -> str:
    return to_xml(_inventory_empty_state(p or {}, {}, role))


def test_unfiltered_empty_inventory_offers_add_item_first_and_import_second():
    html = _html()
    assert html.count('class="empty-state-cta"') == 1 and 'id="data-table"' in html
    assert t("msg.no_items_inventory") in html
    assert html.index("/inventory/create-blank") < html.index("/inventory/import")
    assert t("btn.add_item") in html and t("inventory.import_from_csv") in html


def test_a_role_that_may_not_edit_or_import_sees_the_sentence_and_no_action():
    html = _html(role="viewer")
    assert "empty-state-cta" in html and t("msg.no_items_inventory") in html
    assert "create-blank" not in html and "/inventory/import" not in html


@pytest.mark.parametrize("p", [{"status": "archived"}, {"q": "zzz"}, {"filter": DEMO_ITEMS_FILTER}, {"filter": COST_REVIEW_FILTER}])
def test_a_filtered_empty_list_is_the_same_card_with_its_own_sentence_and_no_action(p):
    html = _html(p)
    assert html.count('class="empty-state-cta"') == 1 and 'id="data-table"' in html
    assert "create-blank" not in html and "/inventory/import" not in html
    assert 'class="empty-state"' not in html
