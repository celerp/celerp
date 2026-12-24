# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""INV-031: a bulk action a selected lot cannot take is disabled in the inventory list's bulk menu
with the reason, by the very rule the action's own check applies, instead of failing after the
confirmation. Make Available takes the statuses MAKE_AVAILABLE_FROM names; Expire takes the lots
``expirable`` admits (stock on the books, held by no document, not expired already)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fasthtml.common import to_xml

from celerp.services.lot_origin import MAKE_AVAILABLE_FROM, expirable
from test_helpers import perm_setup
from ui.i18n import item_status_label, t

_STATES = [
    {"status": "available"},
    {"status": "draft"},
    {"status": "deleted"},
    {"status": "sold"},
    {"status": "disposed"},
    {"status": "merged"},
    {"status": "reserved"},
    {"status": "memo_out"},
    {"status": "available", "status_doc_id": "doc:X"},
    {"status": "archived", "inventory_on_books": True},
    {"status": "archived"},
    {"status": "expired", "inventory_on_books": True},
    {"status": "expired"},
    {"status": "returned"},
]


def _lock_returning(monkeypatch, state: dict):
    import celerp_inventory.routes as routes

    async def lock_item(_session, _company_id, entity_id):
        return SimpleNamespace(state={**state, "sku": "LOT-1"}, entity_type="item", entity_id=entity_id)
    monkeypatch.setattr(routes, "lock_item", lock_item)
    return routes


async def _passes(check, *args) -> bool:
    try:
        await check(*args)
    except HTTPException:
        return False
    return True


@pytest.mark.parametrize("state", _STATES, ids=lambda s: "-".join(f"{k}={v}" for k, v in s.items()))
async def test_the_menu_rule_is_the_rule_the_actions_check(monkeypatch, state):
    routes = _lock_returning(monkeypatch, state)
    assert await _passes(routes.assert_expirable, None, "c", "item:1") is expirable(state)
    assert await _passes(routes.assert_make_available_allowed, None, "c", "item:1") is (
        state["status"] in MAKE_AVAILABLE_FROM)


def test_an_expired_lot_is_not_expired_again():
    assert not expirable({"status": "expired", "inventory_on_books": True})
    assert expirable({"status": "archived", "inventory_on_books": True})
    assert expirable({"status": "available"})


def _checkbox(row: dict, entity_type: str = "inventory"):
    from bs4 import BeautifulSoup
    from ui.components.table import data_row
    html = to_xml(data_row({"id": "item:1", "sku": "LOT-1", "name": "Lot", **row}, [{"key": "sku", "label": "SKU"}],
                           entity_type=entity_type))
    return BeautifulSoup(html, "html.parser").select_one("input.row-select")


def test_only_an_inventory_row_carries_bulk_refusals():
    """A contacts list ticks its rows too, but the inventory bulk actions are not its own."""
    contact = _checkbox({"status": "draft"}, entity_type="customers")
    assert contact is not None
    assert not [a for a in contact.attrs if a.startswith("data-refuse-")], contact.attrs
    assert _checkbox({"status": "draft"}).has_attr("data-refuse-expire")


def test_each_row_says_which_bulk_actions_it_refuses_and_why():
    expired = _checkbox({"status": "expired", "inventory_on_books": True})
    label = item_status_label("expired")
    assert expired["data-refuse-expire"] == t("inventory.err_expire_not_on_hand", status=label)
    assert expired["data-refuse-make-available"] == t("inventory.err_make_available_not_draft", status=label)
    available = _checkbox({"status": "available"})
    assert not available.has_attr("data-refuse-expire")
    assert not available.has_attr("data-refuse-make-available")
    draft = _checkbox({"status": "draft"})
    assert draft.has_attr("data-refuse-expire") and not draft.has_attr("data-refuse-make-available")


async def test_expiring_an_expired_lot_is_refused_with_the_reason_the_menu_shows(client, session):
    ctx = await perm_setup(client, session)
    h = ctx["admin_h"]
    r = await client.post("/items", json={"sku": "EXP-AGAIN", "name": "Lot", "quantity": 2, "sell_by": "piece",
                                          "location_id": ctx["location_id"], "status": "available"}, headers=h)
    assert r.status_code == 200, r.text
    item_id = r.json()["id"]
    if (await client.get(f"/items/{item_id}", headers=h)).json().get("status") == "draft":
        assert (await client.post("/items/bulk/make-available", json={"entity_ids": [item_id]}, headers=h)).status_code == 200
    assert (await client.post("/items/bulk/expire", json={"entity_ids": [item_id]}, headers=h)).status_code == 200
    again = await client.post("/items/bulk/expire", json={"entity_ids": [item_id]}, headers=h)
    assert again.status_code == 409, again.text
    single = await client.post(f"/items/{item_id}/expire", headers=h)
    assert single.status_code == 409, single.text
