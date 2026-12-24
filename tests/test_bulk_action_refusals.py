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

from celerp.services.lot_origin import expirable
from test_helpers import perm_setup
from ui.i18n import item_status_label, refusal_text, t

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
    {"status": "reserved", "status_doc_id": "doc:INV-7", "status_doc_number": "INV-7"},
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


async def _refused(check, *args) -> str | None:
    """The reason a server check gives, in the user's words, or None when it lets the lot through."""
    try:
        await check(*args)
    except HTTPException as e:
        return refusal_text(e.detail)
    return None


@pytest.mark.parametrize("state", _STATES, ids=lambda s: "-".join(f"{k}={v}" for k, v in s.items()))
async def test_the_menu_gives_the_reason_the_actions_check_gives(monkeypatch, state):
    """The bulk menu refuses a lot exactly when the action's own check does, with its message.
    The one difference: Expire skips a lot already expired (nothing to do, no error), and the
    menu disables it there."""
    routes = _lock_returning(monkeypatch, state)
    box = _checkbox(state)
    expire = await _refused(routes.assert_expirable, None, "c", "item:1")
    if state["status"] == "expired" and expire is None:
        assert box.get("data-refuse-expire")
    else:
        assert box.get("data-refuse-expire") == expire
    assert box.get("data-refuse-make-available") == await _refused(
        routes.assert_make_available_allowed, None, "c", "item:1")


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


def test_each_row_says_which_bulk_actions_it_refuses_and_why():
    expired = _checkbox({"status": "expired", "inventory_on_books": True})
    assert expired["data-refuse-expire"] == t("inventory.err_expire_not_on_hand", status="expired")
    assert expired["data-refuse-make-available"] == t("inventory.err_make_available_not_draft",
                                                      status=item_status_label("expired"))
    available = _checkbox({"status": "available"})
    assert not available.has_attr("data-refuse-expire")
    assert not available.has_attr("data-refuse-make-available")
    draft = _checkbox({"status": "draft"})
    assert draft.has_attr("data-refuse-expire") and not draft.has_attr("data-refuse-make-available")


def test_only_an_inventory_row_carries_bulk_refusals():
    """A contacts list ticks its rows too, but the inventory bulk actions are not its own."""
    contact = _checkbox({"status": "draft"}, entity_type="customers")
    assert contact is not None
    assert not [a for a in contact.attrs if a.startswith("data-refuse-")], contact.attrs
    assert _checkbox({"status": "draft"}).has_attr("data-refuse-expire")


async def test_expiring_an_expired_lot_again_succeeds_and_records_nothing(client, session):
    """Expire is idempotent like Make Available: a retried or mixed bulk expire succeeds, and a lot
    already expired is skipped with no second item.expired event."""
    from sqlalchemy import func, select
    from celerp.models.ledger import LedgerEntry
    ctx = await perm_setup(client, session)
    h = ctx["admin_h"]
    item_id = []
    for sku in ("EXP-AGAIN", "EXP-FRESH"):
        r = await client.post("/items", json={"sku": sku, "name": "Lot", "quantity": 2, "sell_by": "piece",
                                              "location_id": ctx["location_id"], "status": "available"}, headers=h)
        assert r.status_code == 200, r.text
        item_id.append(r.json()["id"])
    for eid in item_id:
        if (await client.get(f"/items/{eid}", headers=h)).json().get("status") == "draft":
            assert (await client.post("/items/bulk/make-available", json={"entity_ids": [eid]}, headers=h)).status_code == 200
    expired, fresh = item_id
    assert (await client.post("/items/bulk/expire", json={"entity_ids": [expired]}, headers=h)).status_code == 200
    again = await client.post("/items/bulk/expire", json={"entity_ids": [expired, fresh]}, headers=h)
    assert again.status_code == 200, again.text
    assert again.json()["expired"] == 1
    single = await client.post(f"/items/{expired}/expire", headers=h)
    assert single.status_code == 200, single.text

    async def events(eid):
        return (await session.execute(select(func.count()).select_from(LedgerEntry).where(
            LedgerEntry.entity_id == eid, LedgerEntry.event_type == "item.expired"))).scalar_one()
    assert await events(expired) == 1
    assert await events(fresh) == 1
    assert (await client.get(f"/items/{fresh}", headers=h)).json()["status"] == "expired"
