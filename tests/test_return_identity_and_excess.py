"""What a customer return receives: the product a lot id names, and goods no sale sent out.

A lot id names one product: a lot that is not in stock records, or a lot of another SKU than
the line, is refused by name and nothing is received. Goods with no eligible sale to take back
(more than shipped, a lot never sold, goods sold before the books began) still come back: at
the cost of the product's stock, or the value the user gives when there is none, as a stock
gain and never as cost of sales taken back. An undo takes both back."""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select

from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from stock_books import assert_settled
from test_cost_follows_goods import _invoice, _ship
from test_cost_restatement import _state
from test_credit_and_return_bounds import _cn, _no_sale, _refused, _return
from test_invoice_unshipped_books import _lot
from test_lot_value_boundary import GAIN, _role
from test_money_stock_and_contact_invariants import _account_net

pytestmark = pytest.mark.asyncio


async def _created(session, auth) -> int:
    session.expire_all()
    return len((await session.execute(select(LedgerEntry.id).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.event_type == "item.created"))).all())


async def test_a_lot_id_that_is_no_lot_is_refused_by_name(client, session, auth):
    sku = f"RIU-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 1, 30.0)
    inv = await _invoice(client, auth, [(lot, sku, 1)])
    await _ship(client, auth, inv, lot)
    cn = await _cn(client, auth, inv, [{"sku": sku, "qty": 1}])
    before = await _created(session, auth)
    params = await _refused(session, await _return(client, auth, cn, sku, 1, "item:no-such-lot"),
                            "documents.err_return_lot_unknown")
    assert (params["sku"], params["lot"]) == (sku, "item:no-such-lot"), params
    assert await _created(session, auth) == before


async def test_a_lot_of_another_product_is_refused_naming_both(client, session, auth):
    """The line says one SKU and the lot is another: the goods are never received as one
    product at another's cost, and the refusal names both so the user can choose."""
    sku, other = f"RIA-{uuid.uuid4().hex[:4]}", f"RIB-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 1, 30.0)
    wrong = await _lot(client, auth, other, 1, 90.0)
    inv = await _invoice(client, auth, [(lot, sku, 1)])
    await _ship(client, auth, inv, lot)
    cn = await _cn(client, auth, inv, [{"sku": sku, "qty": 1}])
    before = await _created(session, auth)
    params = await _refused(session, await _return(client, auth, cn, sku, 1, wrong),
                            "documents.err_return_lot_other_product")
    assert (params["sku"], params["lot"], params["lot_sku"]) == (sku, wrong, other), params
    assert await _created(session, auth) == before
    # The lot's own product is received as that product, at its cost, with no sale to take back.
    back = await _no_sale(session, auth, await _return(client, auth, cn, other, 1, wrong), 90.0, other)
    assert (await _state(session, auth, back["item_id"]))["sku"] == other
    await assert_settled(client, session, auth)


async def test_a_memo_for_eight_receives_all_ten_that_came_back(client, session, auth):
    """Ten shipped, the memo credits eight: all ten come back at what the sale relieved and
    the memo's credit is unchanged."""
    sku = f"RTE-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 10, 150.0)
    inv = await _invoice(client, auth, [(lot, sku, 10)])
    await _ship(client, auth, inv, lot)
    cn = await _cn(client, auth, inv, [{"sku": sku, "qty": 8}])
    total = (await _state(session, auth, cn))["total"]
    r = await _return(client, auth, cn, sku, 10)
    assert r.status_code == 200, r.text
    assert r.json()["total_cogs_reversed"] == "150.00", r.text
    assert sum(b["quantity"] for b in r.json()["received_items"]) == 10.0
    session.expire_all()
    assert (await _state(session, auth, cn))["total"] == total == 320.0
    await assert_settled(client, session, auth)


async def test_goods_sold_before_the_books_began_come_back_at_the_value_given(client, session, auth):
    """No lot of the SKU was ever recorded: Celerp asks what each unit is worth instead of
    refusing or assuming zero, and books that value as a stock gain on the purchased
    inventory account. An undo takes it back off both."""
    sku = f"RPM-{uuid.uuid4().hex[:4]}"
    cn = await _cn(client, auth, None, [{"sku": sku, "qty": 2}])
    params = await _refused(session, await _return(client, auth, cn, sku, 2), "documents.err_return_value_needed")
    assert (params["sku"], params["quantity"]) == (sku, "2"), params
    r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
        "items": [{"sku": sku, "quantity": 2, "unit_cost": 12.5}], "idempotency_key": f"ret-{uuid.uuid4()}"})
    back = await _no_sale(session, auth, r, 25.0, sku)
    assert (await _state(session, auth, back["item_id"]))["name"] == "Lot"
    await assert_settled(client, session, auth)
    gain = await _role(session, auth, GAIN)
    assert await _account_net(session, auth["company_id"], gain) == -25.0
    u = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert u.status_code == 200, u.text
    assert await _account_net(session, auth["company_id"], gain) == 0.0
    await assert_settled(client, session, auth)


async def test_an_undo_takes_back_the_sale_cost_and_the_stock_gain_apart(client, session, auth):
    """One return takes back the unit the invoice shipped (its cost off cost of sales) and a
    second unit no sale sent out (a stock gain). The undo puts each back where it came from."""
    from test_lot_value_boundary import _role as role
    sku = f"RUM-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 1, 30.0)
    inv = await _invoice(client, auth, [(lot, sku, 1)])
    await _ship(client, auth, inv, lot)
    cn = await _cn(client, auth, inv, [{"sku": sku, "qty": 1}])
    cogs, gain = await role(session, auth, "cogs"), await role(session, auth, GAIN)
    cogs_before = await _account_net(session, auth["company_id"], cogs)
    r = await _return(client, auth, cn, sku, 2)
    assert r.status_code == 200, r.text
    items = r.json()["received_items"]
    assert [(b["quantity"], b["cost_total"], bool(b.get("no_sale"))) for b in items] == [(1.0, 30.0, False), (1.0, 30.0, True)]
    assert r.json()["total_cogs_reversed"] == "30.00"
    assert await _account_net(session, auth["company_id"], cogs) == cogs_before - 30.0
    assert await _account_net(session, auth["company_id"], gain) == -30.0
    await assert_settled(client, session, auth)
    u = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert u.status_code == 200, u.text
    assert await _account_net(session, auth["company_id"], cogs) == cogs_before
    assert await _account_net(session, auth["company_id"], gain) == 0.0
    session.expire_all()
    assert {(await _state(session, auth, b["item_id"]))["status"] for b in items} == {"archived"}
    await assert_settled(client, session, auth)
    assert Decimal(str((await _state(session, auth, lot))["quantity"])) == 1
