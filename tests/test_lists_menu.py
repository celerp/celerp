# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Each list type has its own menu entry, and the page it opens is headed and counted for it."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fasthtml.common import to_xml

from ui.components.shell import module_nav, visible_nav
from ui.i18n import t
from ui.routes.documents import _list_status_cards, _lists_page_heading, _new_list_target

_ENTRIES = {
    "quotation": ("Sales Documents", "lists", "nav.lists_quotations", "page.lists"),
    "shipping_doc": ("Sales Documents", "shipping-docs", "nav.shipping_documents", "nav.shipping_documents"),
    "transfer": ("Inventory", "transfers", "nav.transfers", "nav.transfers"),
    "writeoff": ("Inventory", "write-offs", "nav.write_offs", "nav.write_offs"),
    "audit": ("Inventory", "audits", "nav.audits", "nav.audits"),
}


@pytest.mark.parametrize("list_type", _ENTRIES)
def test_menu_entry_heading_cards_and_new_link_follow_the_type(list_type):
    group, key, label_key, heading_key = _ENTRIES[list_type]
    [entry] = [i for i in module_nav(None) if i.get("href") == f"/lists?type={list_type}"]
    assert (entry["group"], entry["key"], entry["label_key"]) == (group, key, label_key)
    assert _lists_page_heading(list_type) == t(heading_key)
    cards = to_xml(_list_status_cards({}, list_type=list_type))
    # Quotations show the cards of the design standard (GEN-095); no list type has converted cards.
    assert t("status.converted_to_memo") not in cards and t("status.converted_to_invoice") not in cards
    assert (t("enum.doc_status.expired") in cards) == (list_type == "quotation")
    url = _new_list_target(list_type)[0]
    assert url == "/lists/new-audit" if list_type == "audit" else list_type in url


@pytest.mark.parametrize("list_type", ["", "nonsense"])
def test_a_missing_or_unknown_type_is_the_quotations_page(list_type):
    assert _lists_page_heading(list_type) == t("page.lists")
    assert t("status.converted_to_invoice") in to_xml(_list_status_cards({}, list_type=list_type))


def test_a_role_that_hides_an_entry_keeps_the_others():
    settings = {"nav_overrides": {"hidden_entries": ["transfers"]}}
    keys = {i.get("key") for i in visible_nav(settings, "viewer")}
    assert "transfers" not in keys
    assert {"lists", "shipping-docs", "write-offs"} <= keys


@pytest.mark.asyncio
async def test_a_list_saved_without_a_type_counts_as_a_quotation(client, auth):
    h = auth["headers"]
    created = await client.post("/lists", json={}, headers=h)
    assert created.status_code == 200, created.text
    quotations = (await client.get("/lists?list_type=quotation", headers=h)).json()
    transfers = (await client.get("/lists?list_type=transfer", headers=h)).json()
    assert [r["id"] for r in quotations["items"]] == [created.json()["id"]]
    assert transfers["items"] == []
