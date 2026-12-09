# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""INV-013 (option A): an item's Manufacturing tab is shown only where manufacturing applies to
it: a stock item with a recipe (what a production run makes) or a component, and only while the
manufacturing module is on. No item type field is added. A plain stock item offers Add recipe,
which opens the tab to start one; an old link to the hidden tab opens the item instead of an error."""
from __future__ import annotations

from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from test_helpers import register_admin
from ui.i18n import t
from ui.routes.inventory import _manufacturing_applies

TAB = 'id="dv-tab-manufacturing"'


@pytest.mark.parametrize("item, on, shown", [
    ({"inventory_type": "stocked"}, True, False),
    ({}, True, False),
    ({"inventory_type": "stocked", "recipe": {"components": [{"item_id": "item:x", "quantity": 1}]}}, True, True),
    ({"inventory_type": "stocked", "recipe": {"components": [], "labor": [{"name": "Setting"}]}}, True, True),
    ({"inventory_type": "stocked", "recipe": {"output_qty": 1, "components": [], "labor": [], "overhead": []}}, True, False),
    ({"inventory_type": "component"}, True, True),
    ({"inventory_type": "service", "recipe": {"components": [{"item_id": "item:x"}]}}, True, False),
    ({"inventory_type": "non_stocked"}, True, False),
    ({"inventory_type": "stocked", "recipe": {"components": [{"item_id": "item:x", "quantity": 1}]}}, False, False),
    ({"inventory_type": "component"}, False, False),
])
def test_where_manufacturing_applies(item, on, shown):
    assert _manufacturing_applies(item, on) is shown


@pytest_asyncio.fixture
async def ui(client):
    """A UI client over the real API, signed in as a new company's owner, and its API headers."""
    from celerp.main import app as api_app
    from ui.app import app as ui_app

    tok = await register_admin(client)

    def _bridged(token, timeout=10.0):
        return AsyncClient(transport=ASGITransport(app=api_app), base_url="http://test",
                           headers={"Authorization": f"Bearer {token}"}, follow_redirects=True)

    with patch("ui.api_client._client", _bridged):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui",
                               follow_redirects=False, cookies={"celerp_token": tok}) as c:
            yield c, {"Authorization": f"Bearer {tok}"}


async def _item(client, h, **fields) -> str:
    r = await client.post("/items", json={"name": fields.pop("name", "Thing"), "quantity": 1, "sell_by": "piece", **fields},
                          headers=h)
    assert r.status_code == 200, r.text
    return r.json()["id"]


@pytest.mark.asyncio
async def test_the_tab_is_hidden_on_a_plain_item_and_shown_on_one_with_a_recipe(client, ui):
    c, h = ui
    raw = await _item(client, h, sku="RAW-1", inventory_type="component")
    plain = await _item(client, h, sku="PLAIN-1")
    made = await _item(client, h, sku="MADE-1")
    r = await client.put(f"/manufacturing/items/{made}/recipe", headers=h,
                         json={"output_qty": 1, "components": [{"item_id": raw, "quantity": 2}], "labor": [], "overhead": []})
    assert r.status_code == 200, r.text

    plain_page = (await c.get(f"/inventory/{plain}")).text
    assert TAB not in plain_page and 'id="recipe-section"' not in plain_page
    assert f"/inventory/{plain}?tab=manufacturing&amp;recipe=new" in plain_page
    assert t("inventory.add_recipe") in plain_page

    made_page = (await c.get(f"/inventory/{made}")).text
    assert TAB in made_page and 'id="recipe-section"' in made_page
    assert "recipe=new" not in made_page
    assert TAB in (await c.get(f"/inventory/{raw}")).text


@pytest.mark.asyncio
async def test_add_recipe_opens_the_tab_to_start_one(client, ui):
    c, h = ui
    plain = await _item(client, h, sku="PLAIN-2")
    page = await c.get(f"/inventory/{plain}?tab=manufacturing&recipe=new")
    assert page.status_code == 200
    assert TAB in page.text and 'id="recipe-section"' in page.text


@pytest.mark.asyncio
async def test_a_link_to_the_hidden_tab_opens_the_item(client, ui):
    c, h = ui
    plain = await _item(client, h, sku="PLAIN-3")
    r = await c.get(f"/inventory/{plain}?tab=manufacturing")
    assert r.status_code in (302, 303) and r.headers["location"] == f"/inventory/{plain}"
    service = await _item(client, h, sku="SVC-1", inventory_type="service")
    r = await c.get(f"/inventory/{service}?tab=manufacturing&recipe=new")
    assert r.status_code in (302, 303) and r.headers["location"] == f"/inventory/{service}"
    assert "recipe=new" not in (await c.get(f"/inventory/{service}")).text


@pytest.mark.asyncio
async def test_the_tab_and_add_recipe_are_gone_when_the_module_is_off(client, ui):
    c, h = ui
    raw = await _item(client, h, sku="RAW-4", inventory_type="component")
    plain = await _item(client, h, sku="PLAIN-4")
    with patch("ui.routes.inventory.module_active", lambda settings, name: name != "celerp-manufacturing"):
        raw_page = (await c.get(f"/inventory/{raw}")).text
        plain_page = (await c.get(f"/inventory/{plain}")).text
        r = await c.get(f"/inventory/{raw}?tab=manufacturing")
    assert TAB not in raw_page and TAB not in plain_page and "recipe=new" not in plain_page
    assert r.status_code in (302, 303)


@pytest.mark.asyncio
async def test_a_role_that_may_not_edit_items_is_not_offered_add_recipe(client, ui):
    from ui.routes import inventory as inv

    c, h = ui
    plain = await _item(client, h, sku="PLAIN-5")
    with patch.object(inv, "_get_role", lambda request: "viewer"):
        page = (await c.get(f"/inventory/{plain}")).text
    assert "recipe=new" not in page and TAB not in page
