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

import pytest
from fastapi import FastAPI
from sqlalchemy import select

from celerp.models.ledger import LedgerEntry
from test_credit_and_return_bounds import _cn
from test_helpers import _bundled_pluggable_names, perm_setup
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
