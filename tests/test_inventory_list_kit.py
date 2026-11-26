# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""GEN-048: the inventory list sits on the shared list kit. The header keeps the toolbar (it is
still swapped out of band by #inventory-toolbar-actions); the live search moves into one filters panel
with its help button and the label naming the status view; tabs, cards, bulk actions, column
manager and the table stay in #inventory-content exactly as before."""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, patch

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import pytest
from fasthtml.common import Div, Input, to_xml
from httpx import ASGITransport, AsyncClient

from list_kit_support import list_kit, search_field
from test_helpers import make_test_token
from ui.components.list_page import filter_field

_SCHEMA = [
    {"key": "name", "label": "Name", "type": "text", "editable": True},
    {"key": "status", "label": "Status", "type": "status", "editable": True, "options": ["available", "sold"]},
    {"key": "total_cost", "label": "Cost", "type": "money", "editable": False},
]
_ITEM = {"entity_id": "gc:123", "name": "Ruby", "status": "available", "total_cost": "1500.00"}
_COMPANY = {"name": "Test Corp", "currency": "THB", "timezone": "Asia/Bangkok", "fiscal_year_start": "01-01",
            "current_role": "owner", "settings": {}}
_VALUATION = {"item_count": 1, "active_item_count": 1, "total_cost": 1500.0, "total_retail": 0.0,
              "total_wholesale": 0.0, "cost_total": 1500.0, "retail_total": 0.0, "wholesale_total": 0.0}


async def _inventory(params: dict | None = None):
    from ui.app import app as ui_app
    list_items = AsyncMock(return_value={"items": [_ITEM], "total": 1})
    with (
        patch("ui.api_client.get_item_schema", new=AsyncMock(return_value=_SCHEMA)),
        patch("ui.api_client.get_all_category_schemas", new=AsyncMock(return_value={})),
        patch("ui.api_client.get_company_category_schemas", new=AsyncMock(return_value={})),
        patch("ui.api_client.get_column_prefs", new=AsyncMock(return_value={})),
        patch("ui.api_client.get_company", new=AsyncMock(return_value=_COMPANY)),
        patch("ui.api_client.list_items", new=list_items),
        patch("ui.api_client.get_locations", new=AsyncMock(return_value={"items": [], "total": 0})),
        patch("ui.api_client.get_valuation", new=AsyncMock(return_value=_VALUATION)),
        patch("ui.api_client.get_units", new=AsyncMock(return_value=[])),
        patch("ui.api_client.get_category_display_names", new=AsyncMock(return_value={})),
    ):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as client:
            client.cookies.update({"celerp_token": make_test_token(role="owner")})
            r = await client.get("/inventory", params=params or {})
    assert r.status_code == 200, r.text[:300]
    return r, list_items


@pytest.mark.asyncio
async def test_inventory_list_is_on_the_list_kit():
    r, _ = await _inventory({"q": "ruby"})
    soup, page, panel = list_kit(r.text)
    assert panel["action"] == "/inventory"
    search = search_field(panel)
    assert search["value"] == "ruby" and search["hx-target"] == "#inventory-content"
    assert search["hx-get"] == "/inventory/content"
    assert len(soup.select("#search-input")) == 1
    # The help button sits with the search and never submits the panel.
    help_button = panel.select_one(".global-search-help")
    assert help_button is not None and help_button["type"] == "button"
    label = panel.select_one("label[for=search-input]")
    assert label.get_text() == "Search available inventory"
    header = page.select_one(".page-header")
    assert header.select_one("#inventory-toolbar-actions") is not None
    assert header.select_one("input[name=q]") is None and header.select_one(".search-scope") is None
    content = page.select_one("#inventory-content")
    assert content is not None and panel in content.find_all_previous("form")
    assert panel.select_one("a.filter-reset")["href"] == "/inventory"


@pytest.mark.asyncio
async def test_inventory_search_and_reset_keep_the_status_view():
    r, _ = await _inventory({"status": "sold", "category": "Gems"})
    _, _, panel = list_kit(r.text)
    search = search_field(panel)
    assert search["hx-get"] == "/inventory/content?status=sold&category=Gems"
    assert panel.select_one("label[for=search-input]").get_text() == "Search sold inventory"
    # A menu entry fixes the status view (Sold, Archived...); Reset clears the rest of the filters only.
    assert panel.select_one("a.filter-reset")["href"] == "/inventory?status=sold"


@pytest.mark.asyncio
async def test_inventory_search_still_reaches_the_items_api():
    r, list_items = await _inventory({"q": "ruby", "status": "sold"})
    params = list_items.await_args.args[1]
    assert params.get("q") == "ruby"
    assert "Ruby" in r.text


def test_filter_field_does_not_repeat_an_id_its_control_already_holds():
    wrapped = Div(Input(name="q", id="search-input"), cls="page-search-wrap")
    xml = to_xml(filter_field("Search", wrapped, field_id="search-input"))
    assert xml.count('id="search-input"') == 1
    bare = to_xml(filter_field("Search", Input(name="q"), field_id="f-q"))
    assert 'id="f-q"' in bare and 'for="f-q"' in bare
