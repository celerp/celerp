"""Receiving a customer return: the physical goods are entered per line, apart from the memo's
credit, and goods of a line already received in full come in again only when the user says they
are more goods (a repeat of the same request is answered once by its key)."""
from __future__ import annotations

import uuid

import pytest

from stock_books import assert_settled
from test_cost_follows_goods import _invoice, _ship
from test_cost_restatement import _state
from test_credit_and_return_bounds import _cn, _no_sale, _return
from test_invoice_unshipped_books import _lot
from test_lot_value_boundary import GAIN, _role
from test_money_stock_and_contact_invariants import _account_net

pytestmark = pytest.mark.asyncio


async def _sold_and_credited(client, auth, qty: float = 2, credited: float = 2) -> tuple[str, str, str]:
    sku = f"RRB-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, qty, 40.0 * qty)
    inv = await _invoice(client, auth, [(lot, sku, qty)])
    await _ship(client, auth, inv, lot)
    return sku, lot, await _cn(client, auth, inv, [{"sku": sku, "qty": credited}])


async def test_goods_of_a_line_received_in_full_come_in_again_only_as_extra_goods(client, session, auth):
    sku, _, cn = await _sold_and_credited(client, auth)
    first = await _return(client, auth, cn, sku, 2)
    assert first.status_code == 200 and first.json()["total_cogs_reversed"] == "80.00", first.text
    gain = await _role(session, auth, GAIN)
    again = await _return(client, auth, cn, sku, 2)
    assert again.status_code == 409, again.text
    await session.rollback()
    detail = again.json()["detail"]
    assert detail["message_key"] == "documents.err_return_already_received", detail
    assert (detail["params"]["sku"], detail["params"]["quantity"]) == (sku, "2"), detail
    session.expire_all()
    assert sum(i["quantity"] for i in (await _state(session, auth, cn))["return_received_items"]) == 2
    assert await _account_net(session, auth["company_id"], gain) == 0.0
    # Said to be more goods: they come in with no sale left to take back (no second COGS reversal).
    r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
        "items": [{"sku": sku, "quantity": 1}], "extra": True, "idempotency_key": f"ret-{uuid.uuid4()}"})
    await _no_sale(session, auth, r, 40.0, sku)
    assert r.json()["total_cogs_reversed"] == "0.00", r.text
    await assert_settled(client, session, auth)


async def test_a_line_received_in_part_takes_the_rest_without_asking(client, session, auth):
    sku, _, cn = await _sold_and_credited(client, auth, 3, 3)
    assert (await _return(client, auth, cn, sku, 1)).status_code == 200
    r = await _return(client, auth, cn, sku, 2)
    assert r.status_code == 200 and r.json()["total_cogs_reversed"] == "80.00", r.text
    await assert_settled(client, session, auth)


async def test_the_receive_box_offers_each_line_at_what_is_left_and_asks_inline(client, auth, monkeypatch):
    from celerp.modules import loader
    from fasthtml.common import to_xml
    from ui.routes import documents
    monkeypatch.setattr(loader, "loaded_modules", lambda: [{"name": "celerp-inventory"}])
    doc = {"entity_id": "doc:CN-1", "doc_type": "credit_note", "status": "final",
           "line_items": [{"sku": "A", "name": "Widget", "quantity": 3}, {"sku": "S", "sell_by": "service", "quantity": 1}],
           "return_received_items": [{"sku": "A", "name": "Widget", "quantity": 1, "no_sale": True}]}
    rows = documents._customer_return_rows(doc)
    assert [(r["sku"], r["quantity"]) for r in rows] == [("A", "2")]
    html = to_xml(documents._render_receive_return_section(doc))
    assert 'name="items[0][quantity]"' in html and 'value="2"' in html
    assert 'name="items[1][sku]"' in html and "/docs/return-product-options" in html  # another product
    assert "hx-confirm=\"Receive" not in html and "Receive more goods" in html
    asked = to_xml(documents._render_receive_return_section(
        doc, [{**rows[0], "quantity": "5"}], value_for=frozenset({"A"}),
        notice={"message": "x", "message_key": "documents.err_return_value_needed", "params": {"sku": "A", "quantity": "5"}}))
    assert 'name="items[0][unit_cost]"' in asked and 'value="5"' in asked and "Enter what each unit is worth" in asked
    extra = to_xml(documents._render_receive_return_section(doc, rows, confirm_extra=True))
    assert 'name="extra"' in extra and "Receive as extra goods" in extra
