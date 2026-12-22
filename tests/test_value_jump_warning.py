# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""A change that moves an item's value by 1,000 times is stopped before it is saved.

Typing 12,250,000 for a lot worth 12,250 is far more often a slip than a real change. Each
editor a person uses (the item edit, the price set, the quantity adjust and the cost cell)
stops such a change, says why, and saves it only when the person confirms it. A first cost
on an item with no value yet, and a smaller change, are saved at once.
"""
from __future__ import annotations

import json
import re
import uuid

import pytest
from sqlalchemy import select

from celerp.models.projections import Projection
from celerp.services.lot_origin import recorded_value
from stock_books import assert_settled
from test_cost_restatement import _item, _merge, _set_cost, _state
from test_list_old_rule_total_ui import _browser, _token
from connector_test_support import connector_session  # noqa: F401
from test_posting_roles_ingress import _items_by_sku
from test_posting_roles_race_pg_origin import own_client  # noqa: F401

pytestmark = pytest.mark.asyncio

JUMP = "inventory.confirm_value_jump"


def _stopped(r) -> None:
    """The change was stopped for confirmation, naming the reason."""
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["message_key"] == JUMP, r.text


async def _value_entries(session, auth, lot: str) -> int:
    session.expire_all()
    rows = (await session.execute(select(Projection.entity_id).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry"))).scalars().all()
    return sum(1 for entity_id in rows if f"{lot}:value-changed:" in entity_id)


async def _price(client, auth, lot: str, new_price: float, **extra):
    return await client.post(f"/items/{lot}/price", headers=auth["headers"],
                             json={"price_type": "cost_price", "new_price": new_price, **extra})


async def _counted(client, auth, unit_cost: float = 10.0) -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"VJ-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 1, "sell_by": "piece",
        "status": "available", "cost_price": unit_cost})
    assert r.status_code == 200, r.text
    return r.json()["id"]


@pytest.mark.parametrize("door", ["patch", "price"])
async def test_thousandfold_cost_change_is_stopped_until_confirmed(client, session, auth, door):
    lot = await _item(client, auth, 12_250.0)

    r = await (_set_cost(client, auth, lot, 12_250_000.0) if door == "patch" else _price(client, auth, lot, 12_250_000.0))

    _stopped(r)
    assert float((await _state(session, auth, lot))["cost_total"]) == 12_250.0
    assert await _value_entries(session, auth, lot) == 0


async def test_thousandfold_quantity_change_is_stopped_until_confirmed(client, session, auth):
    """One unit at 10.00 counted as 1,000 units moves the item's value 1,000 times."""
    lot = await _counted(client, auth)

    r = await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": 1000})

    _stopped(r)
    assert float((await _state(session, auth, lot))["quantity"]) == 1.0


async def test_thousandfold_decrease_is_stopped(client, session, auth):
    lot = await _item(client, auth, 12_250_000.0)

    r = await _set_cost(client, auth, lot, 12_250.0)

    _stopped(r)
    assert float((await _state(session, auth, lot))["cost_total"]) == 12_250_000.0


@pytest.mark.parametrize("door", ["patch", "price", "adjust"])
async def test_confirmed_change_saves_and_books_once(client, session, auth, door):
    """Confirmed, the stopped change is saved as typed and books one entry."""
    lot = await (_counted(client, auth) if door == "adjust" else _item(client, auth, 10.0))
    send = {
        "patch": lambda **x: client.patch(f"/items/{lot}", headers=auth["headers"], json={
            "fields_changed": {"cost_total": {"old": None, "new": 10_000.0}}, **x}),
        "price": lambda **x: _price(client, auth, lot, 10_000.0, **x),
        "adjust": lambda **x: client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": 1000, **x}),
    }[door]
    _stopped(await send())

    r = await send(confirm_value_jump=True)

    assert r.status_code == 200, r.text
    state = await _state(session, auth, lot)
    assert float(state["quantity"] if door == "adjust" else state["cost_total"]) == (1000.0 if door == "adjust" else 10_000.0)
    assert await _value_entries(session, auth, lot) == 1
    await assert_settled(client, session, auth)


async def test_a_confirmed_jump_carries_on_to_the_merge_result(client, session, auth):
    """Confirming a jump on a lot that was merged confirms the same correction carried to the
    merge result, which jumps with it, so the one confirmation saves both."""
    a, b = await _item(client, auth, 10.0), await _item(client, auth, 50.0)
    merged = await _merge(client, auth, [a, b])

    def send(**extra):
        return client.patch(f"/items/{a}", headers=auth["headers"], json={
            "fields_changed": {"cost_total": {"old": None, "new": 100_000.0}}, **extra})

    _stopped(await send())
    r = await send(confirm_value_jump=True)

    assert r.status_code == 200, r.text
    assert float((await _state(session, auth, merged))["cost_total"]) == 100_050.0
    await assert_settled(client, session, auth)


async def test_first_cost_on_valueless_item_is_not_stopped(client, session, auth):
    """An item with no value has nothing to compare with: filling in its cost is saved."""
    lot = await _item(client, auth, None)

    r = await _set_cost(client, auth, lot, 12_250_000.0)

    assert r.status_code == 200, r.text
    assert float((await _state(session, auth, lot))["cost_total"]) == 12_250_000.0


@pytest.mark.parametrize("new_cost", [12_250.0 * 999, 12_250.0 / 999], ids=["up", "down"])
async def test_smaller_change_is_not_stopped(client, session, auth, new_cost):
    lot = await _item(client, auth, 12_250.0)

    r = await _set_cost(client, auth, lot, round(new_cost, 2))

    assert r.status_code == 200, r.text


async def test_cost_cell_shows_warning_with_save_anyway_and_cancel(client, session, auth):
    """The cost cell keeps its editor open with the reason, a Save anyway that resends what was
    typed with the confirmation, and a Cancel; nothing is saved until Save anyway."""
    lot = await _item(client, auth, 12_250.0)

    async with _browser(_token(auth)) as ui:
        r = await ui.patch(f"/api/items/{lot}/field/cost_price_total", data={"value": "12250000"})

        assert r.status_code == 200, r.text[:300]
        assert float((await _state(session, auth, lot))["cost_total"]) == 12_250.0
        assert "cell-error" in r.text and "cell--error" in r.text
        confirm = _confirm_vals(r.text)
        assert confirm, r.text[:600]
        restore = f"/api/items/{lot}/field/cost_price_total/display"
        assert re.search(rf'<button[^>]*data-cancel="1"[^>]*hx-get="{re.escape(restore)}"', r.text) or re.search(
            rf'<button[^>]*hx-get="{re.escape(restore)}"[^>]*data-cancel="1"', r.text), r.text[:600]
        assert (await ui.get(restore)).status_code == 200

        r = await ui.patch(f"/api/items/{lot}/field/cost_price_total", data={"value": "12250000", **confirm[0]})

    assert r.status_code == 200, r.text[:300]
    assert float((await _state(session, auth, lot))["cost_total"]) == 12_250_000.0


async def test_a_jump_with_no_editor_to_reopen_shows_only_the_reason(client, session, auth):
    """When the cell's editor cannot be rebuilt after the refusal, the reason is shown on its
    own: a Save anyway there would have no editor to resend from."""
    from unittest.mock import AsyncMock, patch as mock

    from ui.api_client import APIError

    lot = await _item(client, auth, 12_250.0)

    async with _browser(_token(auth)) as ui:
        with mock("ui.api_client.get_locations", AsyncMock(side_effect=APIError(503, "Locations unavailable"))):
            r = await ui.patch(f"/api/items/{lot}/field/cost_price_total", data={"value": "12250000"})

    assert r.status_code == 200, r.text[:300]
    from html import unescape

    from ui.i18n import t

    assert t(JUMP) in unescape(r.text) and "cell-error" in r.text and not _confirm_vals(r.text), r.text[:600]
    assert float((await _state(session, auth, lot))["cost_total"]) == 12_250.0


@pytest.mark.parametrize("jump", [True, False])
async def test_any_cell_offers_save_anyway_only_for_a_value_jump(client, session, auth, jump):
    """Whatever field a cell edits, a refusal as a value jump keeps the editor with Save anyway
    and Cancel; any other refusal keeps the editor with its reason and nothing to confirm."""
    from unittest.mock import AsyncMock, patch as mock

    from celerp.services.lot_origin import value_jump_refusal
    from ui.api_client import APIError

    lot = await _lot_of(client, auth, 1, 10.0)
    detail = value_jump_refusal() if jump else {"message_key": "inventory.not_jump", "message": "Not allowed"}

    async with _browser(_token(auth)) as ui:
        with mock("ui.api_client.patch_item", AsyncMock(side_effect=APIError(409, detail["message"], detail))):
            r = await ui.patch(f"/api/items/{lot}/field/quantity", data={"value": "1000"})

    assert r.status_code == 200 and "cell-error" in r.text, r.text[:300]
    assert bool(_confirm_vals(r.text)) is jump, r.text[-1500:]


def _confirm_vals(html: str) -> list[dict]:
    """The hx-vals of every control in ``html`` that resends the change confirmed."""
    found = re.findall(r"hx-vals='([^']*)'|hx-vals=\"([^\"]*)\"", html)
    vals = [json.loads((single or double).replace("&quot;", '"')) for single, double in found]
    return [v for v in vals if v.get("confirm_value_jump") in (True, "true", "1")]


async def _lot_of(client, auth, qty: float, unit_cost: float) -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"VJ-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": qty, "sell_by": "piece",
        "status": "available", "cost_price": unit_cost})
    assert r.status_code == 200, r.text
    return r.json()["id"]


# Every screen that sends one of the three stopped changes: the screen, the lot it starts
# from (quantity, unit cost) and what the person sends. The quantity cell is not here: it
# keeps the lot's value and spreads it over the new count, so it never moves the value.
_SCREENS = {
    "unit_cost_cell": ("patch", "/api/items/{lot}/field/cost_price", (1, 12_250.0), {"value": "12250000"}),
    "quantity_adjust": ("post", "/api/items/{lot}/adjust", (1, 10.0), {"new_qty": "1000"}),
    "pricing_form": ("post", "/api/items/{lot}/price", (1, 12_250.0), {"cost_price_total": "12250000"}),
    "bring_back_in": ("post", "/api/items/{lot}/bring-back-in", (1, 10.0), {"quantity": "999"}),
    "return_to_vendor": ("post", "/api/items/{lot}/return-to-vendor", (1000, 10.0), {"quantity": "999"}),
}


@pytest.mark.parametrize("screen", list(_SCREENS))
async def test_every_screen_shows_the_warning_and_saves_only_when_confirmed(client, session, auth, screen):
    method, path, (qty, unit_cost), data = _SCREENS[screen]
    lot = await _lot_of(client, auth, qty, unit_cost)
    kept = recorded_value(await _state(session, auth, lot))

    async with _browser(_token(auth)) as ui:
        r = await getattr(ui, method)(path.format(lot=lot), data=data)
        assert r.status_code == 200, r.text[:300]
        assert recorded_value(await _state(session, auth, lot)) == kept
        confirm = _confirm_vals(r.text)
        assert confirm, r.text[:600]

        r = await getattr(ui, method)(path.format(lot=lot), data={**data, **confirm[0]})

    assert r.status_code in (200, 204), r.text[:300]
    assert recorded_value(await _state(session, auth, lot)) != kept


@pytest.mark.parametrize("route", [("patch", "/items/{entity_id}"), ("post", "/items/{entity_id}/price"),
                                   ("post", "/items/{entity_id}/adjust")])
async def test_the_assistant_sees_the_confirmation_on_every_stopped_tool(route):
    """The assistant's tools are read from the API schema: each tool that can be stopped
    offers the confirmation, so the assistant can ask the person and resend."""
    from celerp.main import app

    method, path = route
    schema = app.openapi()
    op = schema["paths"][path][method]
    body = op["requestBody"]["content"]["application/json"]["schema"]
    while "$ref" in body:
        body = schema["components"]["schemas"][body["$ref"].rsplit("/", 1)[-1]]
    assert "confirm_value_jump" in body.get("properties", {}), sorted(body.get("properties", {}))


async def test_two_changes_at_once_cannot_slip_a_jump_past_the_check(committed_engine, own_client):
    """Each change is checked against the value it replaces, not a value read before another
    change landed: 100.00 taken down to 0.20 and up to 99,000.00 at once can save one of them,
    never both, since whichever comes second moves the value hundreds of thousands of times."""
    import asyncio

    from company_backup_support import company, owner, token
    from migration_support import auth as bearer, maker
    from test_helpers import provision_company_books

    user = await owner(committed_engine)
    cid = await company(committed_engine, user, "Jump Race", "jump-race", settings={"currency": "USD"})
    async with maker(committed_engine)() as s:
        await provision_company_books(s, cid)
        await s.commit()
    own = {"headers": bearer(await token(committed_engine, user, cid))}
    lot = await _item(own_client, own, 100.0)

    down, up = await asyncio.gather(_set_cost(own_client, own, lot, 0.2),
                                    _set_cost(own_client, own, lot, 99_000.0))

    saved, stopped = sorted([down, up], key=lambda r: r.status_code)
    assert saved.status_code == 200, saved.text
    _stopped(stopped)


def _accounting_sync(connector: str, ctx, product: dict, cost: float, attention=None):
    """One product pull from an accounting service whose single item costs ``cost``."""
    from unittest.mock import AsyncMock, patch as mock

    from celerp.connectors import quickbooks, xero

    if connector == "quickbooks":
        read = mock.object(quickbooks, "_query", AsyncMock(return_value=[{
            "Id": product["id"], "Type": "Inventory", "Name": product["name"], "Sku": product["sku"],
            "UnitPrice": 50, "PurchaseCost": cost}]))
        sync = quickbooks.QuickBooksConnector().sync_products
    else:
        read = mock.object(xero.XeroConnector, "_paginate", AsyncMock(return_value=[{
            "ItemID": product["id"], "Code": product["sku"], "Name": product["name"],
            "SalesDetails": {"UnitPrice": 50}, "PurchaseDetails": {"UnitPrice": cost}}]))
        sync = xero.XeroConnector().sync_products

    async def run():
        with read:
            return await sync(ctx, attention=attention)
    return run()


@pytest.mark.parametrize("connector", ["quickbooks", "xero"])
async def test_a_store_sync_jump_is_held_until_a_person_confirms(connector_session, client, auth, connector):
    """An accounting item whose cost moves its item's value 1,000 times is not saved: it waits
    in the sync's list for a person, in place of what the last sync held for it, beside what the
    last sync held for items it did not read, and once they save the value themselves the next
    sync has nothing left to hold."""
    from celerp.connectors.base import ConnectorContext

    session, cid = connector_session, auth["company_id"]
    ctx = ConnectorContext(company_id=str(cid), access_token="t", store_handle="realm-1")
    product = {"id": str(uuid.uuid4()), "name": "Ring", "sku": f"QJ-{uuid.uuid4().hex[:6]}"}

    assert (await _accounting_sync(connector, ctx, product, 10)).created == 1
    [lot_id] = [row.entity_id for row in await _items_by_sku(session, cid, product["sku"])]
    r = await client.patch(f"/items/{lot_id}", headers=auth["headers"], json={
        "fields_changed": {"quantity": {"old": None, "new": 3}}})
    assert r.status_code == 200, r.text

    kept = recorded_value(await _state(session, auth, lot_id))
    unread = {"id": "item:not-read-this-run", "label": "Other", "kind": "value_jump", "reason": "held"}
    earlier = [{"id": lot_id, "label": "Ring", "kind": "value_jump", "reason": "held last run"}, unread]

    held = await _accounting_sync(connector, ctx, product, 10_000, attention=earlier)

    assert [(a["id"], a["kind"]) for a in held.attention or []] == [
        (lot_id, "value_jump"), (unread["id"], "value_jump")], held
    assert held.attention[0]["reason"] != "held last run" and held.skipped == 1 and not held.errors, held
    assert recorded_value(await _state(session, auth, lot_id)) == kept
    r = await client.patch(f"/items/{lot_id}", headers=auth["headers"], json={
        "fields_changed": {"cost_price": {"old": 10.0, "new": 10_000.0}}, "confirm_value_jump": True})
    assert r.status_code == 200, r.text
    assert not (await _accounting_sync(connector, ctx, product, 10_000)).attention


async def test_only_a_value_jump_is_held_and_every_other_failure_is_reported():
    """A store product or accounting item refused for a value jump waits on a person; any other
    failure is not mistaken for one: a store product's lands in the run's errors, an accounting
    item's is raised to the run."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch as mock

    from fastapi import HTTPException

    from celerp.connectors import upsert
    from celerp.connectors.base import SyncEntity, SyncResult
    from celerp.connectors.shopify import ShopifyConnector
    from celerp.services.lot_origin import value_jump_refusal

    jump = HTTPException(status_code=409, detail=value_jump_refusal())
    ctx, connector = SimpleNamespace(company_id=str(uuid.uuid4())), ShopifyConnector()

    async def store(exc):
        result, pending, errors = SyncResult(entity=SyncEntity.PRODUCTS), {}, []
        with mock("celerp_inventory.services.upsert_external_product", AsyncMock(side_effect=exc)):
            landed = await upsert.import_store_product(
                ctx, connector, key="10", label="Ring", result=result, pending=pending, errors=errors,
                sku="SJ-1", name="Ring")
        return landed, result.skipped, pending, errors

    landed, skipped, pending, errors = await store(jump)
    assert (landed, skipped, [(k, v["kind"]) for k, v in pending.items()], errors) == (
        None, 1, [("10", "value_jump")], [])
    assert await store(ValueError("store down")) == (None, 0, {}, ["SKU SJ-1: store down"])

    item = SimpleNamespace(idempotency_key="qb:1", name="Ring")
    result, pending = SyncResult(entity=SyncEntity.PRODUCTS), {}
    with mock.object(upsert, "upsert_item", AsyncMock(side_effect=ValueError("books down"))):
        with pytest.raises(ValueError, match="books down"):
            await upsert.import_accounting_item(ctx, connector, item, result=result, pending=pending,
                                                processed=set())
    assert (pending, result.skipped) == ({}, 0)


async def test_an_import_row_that_jumps_waits_for_its_own_confirmation(client, session, auth):
    """The import's review marks the row with the reason; the import goes ahead only with the
    row confirmed."""
    from test_cost_write_back import _exported_row

    lot = await _item(client, auth, 12_250.0)
    row = {**await _exported_row(client, auth, lot, "sku,name,quantity,sell_by,cost_price_total"),
           "cost_price_total": "12250000"}

    def body(**decisions):
        return {"rows": [row], "upsert": True, "idempotency_key": f"vj-{uuid.uuid4().hex[:6]}",
                "decisions": decisions}

    r = await client.post("/items/import/rows/preview", headers=auth["headers"], json=body())
    assert r.status_code == 200, r.text[:300]
    assert [e["row"] for e in r.json()["errors"] if e.get("code") == "confirm_value_jump"] == [1], r.text[:600]
    r = await client.post("/items/import/rows", headers=auth["headers"], json=body())
    assert r.status_code != 200 and float((await _state(session, auth, lot))["cost_total"]) == 12_250.0, r.text[:300]

    r = await client.post("/items/import/rows", headers=auth["headers"], json=body(confirm_value_jump=[1]))

    assert r.status_code == 200, r.text[:300]
    assert float((await _state(session, auth, lot))["cost_total"]) == 12_250_000.0


async def test_the_import_review_offers_and_keeps_the_row_confirmation():
    """The review screen offers a box for a row that waits on its confirmation, and keeps the
    box (ticked) once confirmed, so the person can take the confirmation back."""
    from fasthtml.common import to_xml

    from ui.routes.csv_import import _review_decisions

    waiting = to_xml(_review_decisions({"errors": [{"row": 2, "code": "confirm_value_jump", "message": "m"}],
                                        "decisions": {}}))
    assert 'name="confirm_value_jump"' in waiting and 'value="2"' in waiting and "checked" not in waiting
    confirmed = to_xml(_review_decisions({"errors": [], "decisions": {"confirm_value_jump": [2]}}))
    assert 'value="2"' in confirmed and "checked" in confirmed
    assert _review_decisions({"errors": [{"row": 2, "code": "cost_not_number", "message": "m"}],
                              "decisions": {}}) == ""
