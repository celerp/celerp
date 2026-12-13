# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-073: a list's column layout (which columns show, their order and widths) is kept on the
server for each user. The server copy carries an ``updated_at`` stamp; a copy a browser migrates
(``if_absent``) never replaces one the server already holds; and a saved layout can never show a
column the user's role may not see."""
from __future__ import annotations

import pytest

from test_helpers import invite_user, register_admin, ui_signed_in

pytestmark = pytest.mark.asyncio


async def _admin(client):
    return {"Authorization": f"Bearer {await register_admin(client)}"}


async def test_a_saved_layout_reads_back_with_a_stamp_that_moves_forward(client):
    h = await _admin(client)
    r = await client.get("/companies/me/column-layouts/inventory", headers=h)
    assert r.status_code == 200 and r.json() == {"layout": None}

    first = await client.put("/companies/me/column-layouts/inventory", headers=h, json={
        "visible": {"barcode": False}, "order": ["name", "sku"], "widths": {"name": "180px"}})
    assert first.status_code == 200, first.text
    saved = first.json()["layout"]
    assert saved["visible"] == {"barcode": False} and saved["order"] == ["name", "sku"]
    assert saved["widths"] == {"name": "180px"} and saved["updated_at"]

    second = (await client.put("/companies/me/column-layouts/inventory", headers=h, json={
        "visible": {"barcode": True}})).json()["layout"]
    assert second["updated_at"] > saved["updated_at"]
    assert (await client.get("/companies/me/column-layouts/inventory", headers=h)).json()["layout"] == second


async def test_a_migrated_copy_never_replaces_the_server_copy(client):
    h = await _admin(client)
    kept = (await client.put("/companies/me/column-layouts/customers", headers=h,
                             json={"visible": {"phone": False}})).json()["layout"]
    r = await client.put("/companies/me/column-layouts/customers", headers=h,
                         json={"visible": {"phone": True}, "if_absent": True})
    assert r.status_code == 200 and r.json()["layout"] == kept

    fresh = (await client.put("/companies/me/column-layouts/vendors", headers=h,
                              json={"visible": {"email": False}, "if_absent": True})).json()["layout"]
    assert fresh["visible"] == {"email": False} and fresh["updated_at"]


async def test_each_user_keeps_a_layout_of_their_own(client, session):
    h = await _admin(client)
    other = {"Authorization": f"Bearer {await invite_user(client, session, h, 'cols@example.com', 'operator')}"}
    await client.put("/companies/me/column-layouts/inventory", headers=h, json={"visible": {"sku": True}})
    await client.put("/companies/me/column-layouts/inventory", headers=other, json={"visible": {"sku": False}})
    mine = (await client.get("/companies/me/column-layouts/inventory", headers=h)).json()["layout"]
    theirs = (await client.get("/companies/me/column-layouts/inventory", headers=other)).json()["layout"]
    assert mine["visible"] == {"sku": True} and theirs["visible"] == {"sku": False}


async def test_a_layout_refuses_what_is_not_a_layout(client):
    h = await _admin(client)
    bad_width = await client.put("/companies/me/column-layouts/inventory", headers=h,
                                 json={"widths": {"name": "1px;color:red"}})
    assert bad_width.status_code == 422
    bad_view = await client.put("/companies/me/column-layouts/Inv%20entory", headers=h, json={})
    assert bad_view.status_code in (404, 422)


async def test_layouts_are_personal_and_stay_out_of_a_company_backup():
    from celerp.services.company_backup import DROPPED_SETTINGS
    assert "column_layouts" in DROPPED_SETTINGS


async def test_a_saved_layout_never_shows_a_column_the_role_may_not_see(client, session):
    h = await _admin(client)
    r = await client.post("/items", headers=h, json={"sku": "GATE-1", "name": "Gate", "quantity": 1,
                                                    "sell_by": "piece", "cost_price": 5.0})
    assert r.status_code == 200, r.text
    tok = await invite_user(client, session, h, "gate@example.com", "operator")
    async with ui_signed_in(tok) as ui:
        # The member's saved layout asks for the cost columns; the role may not see costs.
        put = await ui.api.put("/companies/me/column-layouts/inventory", json={
            "visible": {"cost_price": True, "cost_price_total": True}, "order": ["cost_price", "name"]})
        assert put.status_code == 200, put.text
        page = await ui.get("/inventory?q=GATE-1")
        assert page.status_code == 200, page.text[:300]
        html = page.text
    assert 'data-key="cost_price"' not in html and 'data-key="cost_price_total"' not in html
    assert "GATE-1" in html


async def test_the_company_profile_carries_no_user_layouts(client, session):
    """Layouts are each user's own: the company profile any role (and the assistant) reads
    never lists them, nor the user ids they are kept under."""
    h = await _admin(client)
    other = {"Authorization": f"Bearer {await invite_user(client, session, h, 'peek@example.com', 'operator')}"}
    await client.put("/companies/me/column-layouts/inventory", headers=h, json={"visible": {"sku": False}})
    me = await client.get("/companies/me", headers=other)
    assert me.status_code == 200, me.text
    assert "column_layouts" not in (me.json()["settings"] or {})


# GEN-084: a column key is whatever the list's schema calls the field: category attribute keys
# are free text, so a Thai key or one with % must save like any other. A schema key has no length
# limit, so a layout takes printable text of 1 to 255 characters (long imported headers included);
# an empty key, a longer one or one with a control character is not a key.
_KEPT_KEYS = ["ขนาด", "gold_%-fine", "k" * 120, "k" * 255]
_REFUSED_KEYS = ["k" * 256, "", "bad\x00key", "line\nbreak", "tab\tkey", "del\x7fkey", "para sep"]


def _layout_naming(key: str, field: str) -> dict:
    return {field: {"visible": {key: False}, "order": [key], "widths": {key: "120px"}}[field]}


@pytest.mark.parametrize("key", _KEPT_KEYS, ids=["thai", "percent-and-hyphen", "120-chars", "255-chars"])
async def test_a_layout_keeps_any_printable_column_key_up_to_255_characters(client, key):
    h = await _admin(client)
    r = await client.put("/companies/me/column-layouts/inventory", headers=h, json={
        "visible": {key: False}, "order": [key, "name"], "widths": {key: "120px"}})
    assert r.status_code == 200, r.text
    kept = (await client.get("/companies/me/column-layouts/inventory", headers=h)).json()["layout"]
    assert kept["visible"] == {key: False} and kept["order"] == [key, "name"]
    assert kept["widths"] == {key: "120px"}


@pytest.mark.parametrize("field", ["visible", "order", "widths"])
@pytest.mark.parametrize("key", _REFUSED_KEYS,
                         ids=["256-chars", "empty", "nul", "newline", "tab", "del", "line-separator"])
async def test_a_layout_refuses_an_empty_overlong_or_control_character_key(client, key, field):
    h = await _admin(client)
    r = await client.put("/companies/me/column-layouts/inventory", headers=h, json=_layout_naming(key, field))
    assert r.status_code == 422, r.text
    assert (await client.get("/companies/me/column-layouts/inventory", headers=h)).json() == {"layout": None}
