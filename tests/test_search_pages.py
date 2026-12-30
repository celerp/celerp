# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Global search offers the menu's pages: only those the reader's sidebar links to."""

from __future__ import annotations

import pytest

from test_search_ui_degradation import _search, ui_client  # noqa: F401
from ui.components.shell import menu_pages
from ui.i18n import t


def _hrefs(settings, role, lang="en"):
    return {href for _, href in menu_pages(settings, role, lang)}


def test_menu_pages_cover_entries_settings_pages_and_bottom_links():
    hrefs = _hrefs({}, "owner")
    assert {"/dashboard", "/inventory", "/accounting", "/ai", "/settings/inventory",
            "/finance/company-details", "/settings/general", "/modules", "/doctor", "/settings/cloud"} <= hrefs


def test_a_page_the_role_or_the_menu_hides_is_not_offered():
    assert "/modules" not in _hrefs({}, "viewer")
    assert "/accounting" not in _hrefs({"nav_overrides": {"hidden_entries": ["accounting"]}}, "owner")


@pytest.mark.asyncio
async def test_search_lists_matching_pages_with_records(ui_client, monkeypatch):  # noqa: F811
    async def _company(token):
        return {"settings": {}}

    monkeypatch.setattr("ui.api_client.get_company", _company)
    answer = {"results": {"celerp-inventory": {"items": [{"id": "item:1", "name": "Inventory rack"}]}}}
    r, _ = await _search(ui_client, monkeypatch, answer, q="inventory")
    assert t("search.pages") in r.text
    assert 'href="/inventory"' in r.text and 'href="/inventory/item:1"' in r.text


@pytest.mark.asyncio
async def test_pages_are_matched_in_the_reader_language(ui_client, monkeypatch):  # noqa: F811
    async def _company(token):
        return {"settings": {}}

    monkeypatch.setattr("ui.api_client.get_company", _company)
    ui_client.cookies.set("celerp_lang", "de")
    r, _ = await _search(ui_client, monkeypatch, {"results": {}}, q=t("nav.company_details", "de").upper())
    assert 'href="/finance/company-details"' in r.text
    assert t("msg.no_results", "de") not in r.text
