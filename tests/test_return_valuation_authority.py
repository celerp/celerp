"""Who may value returned goods (owner audit 12-04 P1, unauthorized inventory valuation).

A customer return valued automatically (from what the sale relieved, or from the product's
stock cost) stays open to anyone who fulfills documents. A value per unit the user types is
a price on stock and goes through the one price gate every item writer applies
(reject_price_change: set_inventory_prices), on every entry point of the route: the API, the
assistant's tool for it and the receive box. A role without view_inventory_costs is shown no
cost of what came back."""
from __future__ import annotations

import json
import uuid
from decimal import Decimal

import pytest
from fastapi import FastAPI
from sqlalchemy import select

from celerp.models.ledger import LedgerEntry
from test_credit_and_return_bounds import _cn
from test_helpers import _bundled_pluggable_names, invite_user, perm_setup
from test_invoice_unshipped_books import _lot
from test_ui import ui_client  # noqa: F401  (ui_client is a fixture)

pytestmark = pytest.mark.asyncio


def _valued(sku: str, unit_cost: float | None = None) -> dict:
    return {"items": [{"sku": sku, "quantity": 2, **({"unit_cost": unit_cost} if unit_cost is not None else {})}],
            "idempotency_key": f"ret-{uuid.uuid4()}"}


async def _created(session) -> int:
    session.expire_all()
    return len((await session.execute(select(LedgerEntry.id).where(LedgerEntry.event_type == "item.created"))).all())


async def test_a_fulfillment_operator_cannot_value_returned_goods_without_price_setting(client, session):
    """Owner test: fulfillment operators attempting discretionary valuation without
    price-setting permission. The typed value is refused naming the permission and nothing
    comes in; the same goods valued by the system come in for the operator, and a manager
    (who sets prices) may type the value."""
    ctx = await perm_setup(client, session, currency="USD")
    admin = {"headers": ctx["admin_h"]}
    sku = f"RVA-{uuid.uuid4().hex[:4]}"
    cn = await _cn(client, admin, None, [{"sku": sku, "qty": 2}])
    before = await _created(session)
    r = await client.post(f"/docs/{cn}/receive-return", headers=ctx["operator_h"], json=_valued(sku, 12.5))
    assert r.status_code == 403, r.text
    detail = r.json()["detail"]
    assert detail["message_key"] == "error.permission_missing", detail
    assert "set_inventory_prices" in json.dumps(detail), detail
    await session.rollback()
    assert await _created(session) == before
    ok = await client.post(f"/docs/{cn}/receive-return", headers=ctx["manager_h"], json=_valued(sku, 12.5))
    assert ok.status_code == 200, ok.text
    # The product has stock now: the system values the next goods from it, open to the operator.
    other = await _cn(client, admin, None, [{"sku": sku, "qty": 2}])
    auto = await client.post(f"/docs/{other}/receive-return", headers=ctx["operator_h"], json=_valued(sku))
    assert auto.status_code == 200, auto.text


async def test_the_assistant_tool_refuses_the_operator_the_same_way(client, session):
    from celerp.ai import tools as ai_tools
    from celerp.main import app
    from celerp.modules.loader import _BUNDLED_MODULES_DIRS, load_all, register_api_routes

    ctx = await perm_setup(client, session, currency="USD")
    admin = {"headers": ctx["admin_h"]}
    sku = f"RVB-{uuid.uuid4().hex[:4]}"
    cn = await _cn(client, admin, None, [{"sku": sku, "qty": 2}])
    loaded = load_all(_BUNDLED_MODULES_DIRS[0], _bundled_pluggable_names())
    register_api_routes(FastAPI(docs_url=None, redoc_url=None), loaded)
    compiled = ai_tools.compile_agent_capabilities(app, {})
    tool = next(cap for cap in compiled.values()
                if cap["method"] == "POST" and cap["path"] == "/docs/{entity_id}/receive-return")
    result = await ai_tools.execute_agent_capability(
        app, ctx["operator_h"]["Authorization"], tool,
        {"path": {"entity_id": cn}, "body": _valued(sku, 12.5)}, "call-return-value")
    assert result["ok"] is False and result["status"] == 403, result
    assert "set_inventory_prices" in json.dumps(result), result


async def test_the_receive_box_keeps_the_entry_and_says_why_a_typed_value_is_refused(ui_client):  # noqa: F811
    """The unit value field stays; on submit the API's refusal is shown in words and the box
    is not replaced, so what the user typed is still there."""
    from unittest.mock import AsyncMock, patch

    from celerp.services.permissions import missing_permission_refusal
    from test_ui import _authed
    from ui.api_client import APIError

    form = {"items[0][sku]": "RING-1", "items[0][quantity]": "2", "items[0][unit_cost]": "12.5"}
    refusal = missing_permission_refusal("set_inventory_prices")
    call = AsyncMock(side_effect=APIError(403, refusal["message"], refusal))
    with patch("ui.api_client.receive_return", new=call):
        ui_client.cookies.update(_authed())
        r = await ui_client.post("/docs/doc:CN-1/receive-return", data=form)
    assert r.status_code == 200, r.text
    assert r.headers.get("HX-Reswap") == "none"
    toast = json.loads(r.headers["HX-Trigger"])["celerpToast"]
    assert toast["type"] == "error" and "price" in toast["message"].lower(), toast
    assert call.await_args.args[2] == [{"sku": "RING-1", "quantity": 2, "unit_cost": 12.5}]


async def test_a_role_without_cost_visibility_is_shown_no_cost_of_returned_goods(client, session):
    """The receipt's answer and the memo the operator reads carry what came back, never its cost."""
    ctx = await perm_setup(client, session, currency="USD")
    admin = {"headers": ctx["admin_h"]}
    sku = f"RVC-{uuid.uuid4().hex[:4]}"
    await _lot(client, admin, sku, 1, 30.0)
    cn = await _cn(client, admin, None, [{"sku": sku, "qty": 2}])
    r = await client.post(f"/docs/{cn}/receive-return", headers=ctx["operator_h"], json=_valued(sku))
    assert r.status_code == 200, r.text
    body = r.json()
    assert "total_cogs_reversed" not in body and all("cost_total" not in x for x in body["received_items"]), body
    seen = (await client.get(f"/docs/{cn}", headers=ctx["operator_h"])).json()
    assert seen["return_received_items"] and all("cost_total" not in x for x in seen["return_received_items"]), seen
    assert all("value" not in x for x in seen.get("return_excess") or []), seen
    full = (await client.get(f"/docs/{cn}", headers=ctx["manager_h"])).json()
    assert all("cost_total" in x for x in full["return_received_items"]), full


async def test_the_receive_box_names_excess_units_without_a_value_it_was_not_given(monkeypatch):
    from celerp.modules import loader
    from fasthtml.common import to_xml
    from ui.routes import documents
    monkeypatch.setattr(loader, "loaded_modules", lambda: [{"name": "celerp-inventory"}])
    doc = {"entity_id": "doc:CN-1", "doc_type": "credit_note", "status": "final", "line_items": [],
           "return_received_items": [{"sku": "A", "name": "Widget", "quantity": 2}],
           "return_excess": [{"sku": "A", "units": "2"}]}
    html = to_xml(documents._render_receive_return_section(doc))
    assert "2 of A came back beyond what was sold" in html and "above the cost" not in html


async def test_multiple_sub_cent_returned_parcels_reconcile_inventory_and_gl_exactly(client, session, auth):
    """Owner test: two parcels no sale sent out, each worth 0.005, carry 0.01 each on their
    account (booked_value); the journal moves 0.02 onto it and off stock gains, never the
    rounded sum 0.01 of the raw values. The books still equal the lots after a rebuild, and
    the shared per-account aggregation (lots_by_account) rounds each lot before it sums."""
    from celerp.services import auto_je
    from celerp.services.lot_origin import booked_value
    from celerp.models.projections import Projection
    from stock_books import assert_settled
    from test_list_carried_totals import _rebuild
    from test_lot_value_boundary import GAIN, _role
    from test_money_stock_and_contact_invariants import _account_net

    sku = f"RVS-{uuid.uuid4().hex[:4]}"
    cn = await _cn(client, auth, None, [{"sku": sku, "qty": 2}])
    r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
        "items": [{"sku": sku, "quantity": 1, "unit_cost": 0.005}, {"sku": sku, "quantity": 1, "unit_cost": 0.005}],
        "idempotency_key": f"ret-{uuid.uuid4()}"})
    assert r.status_code == 200, r.text
    lots = [x["item_id"] for x in r.json()["received_items"]]
    assert len(lots) == 2
    session.expire_all()
    rows = [await session.get(Projection, (auth["company_id"], lot)) for lot in lots]
    assert [booked_value(row, "USD") for row in rows] == [Decimal("0.01")] * 2
    gain = await _role(session, auth, GAIN)
    assert await _account_net(session, auth["company_id"], gain) == -0.02
    await assert_settled(client, session, auth)
    await _rebuild(session, auth["company_id"])
    await assert_settled(client, session, auth)
    by_account = await auto_je.lots_by_account(session, auth["company_id"], {lot: Decimal("0.005") for lot in lots})
    assert list(by_account.values()) == [Decimal("0.02")], by_account


async def test_removing_sub_cent_lots_takes_off_what_their_account_carries(client, session, auth):
    """The opening-stock removal (lot_origin.remove_opening_lots) takes each lot off at its
    booked value before it sums by account: two lots worth 0.005 each, carried at 0.01
    each, leave their account at 0 once removed, never at the 0.01 a sum of raw values
    rounds to."""
    from celerp.models.projections import Projection
    from celerp.services.lot_origin import LOT_ACCOUNT_FIELD, remove_opening_lots
    from test_money_stock_and_contact_invariants import _account_net

    sku = f"RVR-{uuid.uuid4().hex[:4]}"
    cn = await _cn(client, auth, None, [{"sku": sku, "qty": 2}])
    r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
        "items": [{"sku": sku, "quantity": 1, "unit_cost": 0.005}, {"sku": sku, "quantity": 1, "unit_cost": 0.005}],
        "idempotency_key": f"ret-{uuid.uuid4()}"})
    assert r.status_code == 200, r.text
    lots = [x["item_id"] for x in r.json()["received_items"]]
    session.expire_all()
    code = (await session.get(Projection, (auth["company_id"], lots[0]))).state[LOT_ACCOUNT_FIELD]
    before = await _account_net(session, auth["company_id"], code)
    await remove_opening_lots(session, auth["company_id"], lots, None, f"rm-{uuid.uuid4()}")
    await session.commit()
    assert round(before - await _account_net(session, auth["company_id"], code), 2) == 0.02


@pytest.mark.parametrize("raw", ['"abc"', "NaN", "1e300", "-1", '""'])
async def test_a_malformed_value_per_unit_is_refused_for_every_role(client, session, raw):
    """The price gate comes first, so a role without price setting is refused whatever it
    typed; one with price setting still meets the value's own checks (a number, finite,
    storable, not below zero). Nothing comes in either way."""
    ctx = await perm_setup(client, session, currency="USD")
    sku = f"RVM-{uuid.uuid4().hex[:4]}"
    cn = await _cn(client, {"headers": ctx["admin_h"]}, None, [{"sku": sku, "qty": 2}])
    before = await _created(session)
    body = '{"items": [{"sku": "%s", "quantity": 2, "unit_cost": %s}], "idempotency_key": "%s"}'
    for who in ("operator_h", "manager_h"):
        r = await client.post(f"/docs/{cn}/receive-return", content=body % (sku, raw, uuid.uuid4()),
                              headers={**ctx[who], "Content-Type": "application/json"})
        assert r.status_code in (403, 422), (who, raw, r.text)
        await session.rollback()
        assert await _created(session) == before, (who, raw)


def _costs_in(body) -> list[str]:
    """Every return-cost key ``body`` carries at any depth: total_cogs_reversed, a cost key of
    what came back, or an excess value."""
    from celerp.services.activity_redaction import is_cost_key
    found = []
    if isinstance(body, dict):
        for k, v in body.items():
            if k == "total_cogs_reversed":
                found.append(k)
            if k in ("received_items", "return_received_items") and isinstance(v, list):
                found += [f"{k}.{c}" for x in v if isinstance(x, dict) for c in x if is_cost_key(c)]
            if k == "return_excess" and isinstance(v, list):
                found += ["return_excess.value" for x in v if isinstance(x, dict) and "value" in x]
            found += _costs_in(v)
    elif isinstance(body, list):
        for v in body:
            found += _costs_in(v)
    return found


async def test_every_document_read_shows_returned_goods_cost_only_to_roles_that_see_costs(client, session):
    """The list, a read, the global search, the CSV export and the assistant's document tools
    all answer through the one document serializer, and the event log and the activity feed
    through the one event serializer: a role without view_inventory_costs gets no cost of what
    came back on any of them, a role with it sees it on the read and in the event log."""
    from celerp.ai import tools as ai_tools
    from celerp.main import app
    from celerp.modules.loader import _BUNDLED_MODULES_DIRS, load_all, register_api_routes

    ctx = await perm_setup(client, session, currency="USD")
    admin = {"headers": ctx["admin_h"]}
    sku = f"RVL-{uuid.uuid4().hex[:4]}"
    await _lot(client, admin, sku, 1, 30.0)
    cn = await _cn(client, admin, None, [{"sku": sku, "qty": 2}])
    assert (await client.post(f"/docs/{cn}/receive-return", **admin, json=_valued(sku))).status_code == 200
    got = (await client.get(f"/docs/{cn}", **admin)).json()
    number = got.get("doc_number") or got["ref_id"]
    loaded = load_all(_BUNDLED_MODULES_DIRS[0], _bundled_pluggable_names())
    register_api_routes(FastAPI(docs_url=None, redoc_url=None), loaded)
    compiled = ai_tools.compile_agent_capabilities(app, {})

    async def _tool(headers, method, path, args):
        tool = next(cap for cap in compiled.values() if cap["method"] == method and cap["path"] == path)
        result = await ai_tools.execute_agent_capability(app, headers["Authorization"], tool, args, f"call-{uuid.uuid4()}")
        assert result["ok"] is True, result
        return result

    async def _surfaces(headers):
        listed = (await client.get("/docs", headers=headers, params={"doc_type": "credit_note"})).json()
        assert any(d["id"] == cn for d in listed["items"]), listed
        found = (await client.get("/search", headers=headers, params={"q": number})).json()
        assert cn in json.dumps(found), found
        exported = await client.get("/docs/export/csv", headers=headers,
                                    params={"doc_type": "credit_note", "cols": "doc_number,return_received_items,total_cogs_reversed"})
        return {
            "list": listed,
            "detail": (await client.get(f"/docs/{cn}", headers=headers)).json(),
            "search": found,
            "export": exported,
            "ai list": await _tool(headers, "GET", "/docs", {"query": {"doc_type": "credit_note"}}),
            "ai read": await _tool(headers, "GET", "/docs/{entity_id}", {"path": {"entity_id": cn}}),
            "ledger": (await client.get("/ledger", headers=headers, params={"entity_id": cn})).json(),
            "activity": (await client.get("/dashboard/activity", headers=headers, params={"limit": 100})).json(),
            "activity search": (await client.get("/dashboard/activity/search", headers=headers,
                                                 params={"q": "return"})).json(),
        }

    def _no_costs(answers):
        for surface, body in answers.items():
            if surface == "export":  # a CSV without the cost columns, or a refusal naming the ones asked for
                assert body.status_code in (403, 422) or ("cost_" not in body.text and "cogs" not in body.text), body.text
            else:
                assert _costs_in(body) == [], (surface, _costs_in(body))

    _no_costs(await _surfaces(ctx["operator_h"]))
    # An admin is held to the same rule once the company takes view_inventory_costs from admins.
    other_admin = {"Authorization": "Bearer " + await invite_user(client, session, ctx["admin_h"], "adm@perm.example", "admin")}
    assert _costs_in((await client.get(f"/docs/{cn}", headers=other_admin)).json())
    r = await client.patch("/companies/me/role-permissions", headers=ctx["admin_h"],
                           json={"perm_key": "view_inventory_costs", "role_key": "admin", "granted": False})
    assert r.status_code == 200, r.text
    _no_costs(await _surfaces(other_admin))
    shown = await _surfaces(ctx["manager_h"])
    assert _costs_in(shown["detail"]) and _costs_in(shown["list"]) and _costs_in(shown["ai read"]), shown["detail"]
    assert _costs_in(shown["ledger"]) and _costs_in(shown["activity"]), shown["ledger"]


async def test_an_invoice_entry_in_the_event_log_keeps_its_per_lot_cost_snapshot_from_roles_that_cannot_see_costs():
    """The cost of goods sold snapshot an invoice's journal entry records per line and lot is a
    lot cost: the event log answers it to a role that sees costs and drops it, amount and all,
    for one that does not, keeping the entry's other details."""
    from types import SimpleNamespace

    from celerp.services.activity_redaction import serialize_event

    snapshot = {"0": {"lots": [{"lot_entity_id": "item:lot-1", "qty": 2, "unit_cost": 0.005, "account": "1300"}],
                      "provisional_qty": 0, "amount": 0.01}}
    entry = SimpleNamespace(id=1, entity_id="je:auto:doc:inv-1:fin", entity_type="journal_entry",
                            event_type="acc.journal_entry.created", ts=None, data={"memo": "Invoice"},
                            metadata_={"trigger": "doc.finalized", "cogs_allocations": snapshot})
    hidden = serialize_event(entry, {}, "operator")["metadata"]
    assert "cogs_allocations" not in hidden and hidden["trigger"] == "doc.finalized", hidden
    assert serialize_event(entry, {}, "manager")["metadata"]["cogs_allocations"] == snapshot
