# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""List filters and item cards: a chosen contact outlives a contacts read that fails, the Status
filter names the cards' choice, the eye link has a name and a picture is not an empty field."""
from __future__ import annotations

from bs4 import BeautifulSoup
from fasthtml.common import Img, Td, to_xml

from ui.components.table import searchable_select, shows_empty, status_cards
from ui.routes.documents import _doc_filters, _list_filters


def _soup(node):
    return BeautifulSoup(to_xml(node), "html.parser")


def test_a_chosen_contact_stays_when_contacts_cannot_be_read():
    state = {"type": "invoice", "contact_id": "contact:1"}
    for panel in (_doc_filters(state, "", "", "all", "en", parties=None),
                  _list_filters({**state, "type": "quotation"}, "", "", "all", "en", parties=None)):
        kept = _soup(panel).select("input[name=contact_id]")
        assert [(i["type"], i["value"]) for i in kept] == [("hidden", "contact:1")]


def test_the_status_filter_says_draft_on_the_drafts_view():
    panel = _soup(_doc_filters({"type": "purchase_order", "view": "drafts"}, "", "", "all", "en"))
    assert [o["value"] for o in panel.select("select[name=status] option[selected]")] == ["draft"]


def test_the_link_beside_a_picker_has_a_name():
    link = _soup(searchable_select("item_id", [("item:1", "One")], value="item:1")).select_one(".combobox-record-link")
    assert link["aria-label"] == link["data-tip"]


def test_a_picture_is_not_an_empty_field():
    assert shows_empty(Td("--")) and not shows_empty(Td(Img(src="/x.png")))


def test_counts_stay_level_when_only_some_cards_have_a_total():
    cards = [{"label": "Open", "count": 2, "total": 5.0, "status": "open"}]
    row = _soup(status_cards(cards, "/x"))
    assert [len(c.select(".status-card-total")) for c in row.select(".status-card")] == [1, 1]
    assert not _soup(status_cards([{"label": "A", "count": 1, "status": "a"}], "/x")).select(".status-card-total")
