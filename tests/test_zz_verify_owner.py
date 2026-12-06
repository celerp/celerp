# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Owner re-review 2026-12-06 (sections 4.2-4.4, F3, F4): end-to-end probes through the
canonical routes and the persisted journal entries."""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select

from celerp.models.projections import Projection
from celerp.services.account_roles import set_role
from stock_books import assert_settled
from test_cost_follows_goods import COGS, _invoice, _ship
from test_posting_roles_lots import _new_inventory_account
from test_set_aside_goods_follow_the_lot import _per_doc, _split

pytestmark = pytest.mark.asyncio


async def _lot(client, auth, sku: str, qty: float, cost_total: float) -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": sku, "name": "Lot", "quantity": qty, "sell_by": "piece", "status": "available",
        "cost_total": cost_total})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _claims_by_account(session, cid, doc: str) -> dict[str, float]:
    from celerp.services.auto_je import unshipped_claims
    session.expire_all()
    out: dict[str, float] = {}
    for c in await unshipped_claims(session, cid):
        if c.doc_id == doc:
            code = c.key.split("|")[0] if c.key else None
            out[code] = round(out.get(code, 0) + c.amount, 2)
    return out


async def _two_account_lots(client, session, auth, sku: str) -> tuple[str, str]:
    """P (4 at 10.00) on opening inventory, Q (4 at 10.00) on a second inventory account."""
    p = await _lot(client, auth, sku, 4, 40.0)
    code = await _new_inventory_account(client, auth, "1131")
    await set_role(session, auth["company_id"], "inventory_opening", code)
    await session.commit()
    q = await _lot(client, auth, sku, 4, 40.0)
    return p, q


# 4.2 ---------------------------------------------------------------------------------------

async def test_42_transfer_from_split_descendant_reduces_the_original_allocation(client, session, auth):
    """Invoice A sets aside P (4, account 1130-OB) and Q (4, account 1131) on one line. A part of
    1 is split off P and invoice B ships it: 10.00 of A's 1130-OB cost moves to B. A then holds
    3 units of P (30.00 on 1130-OB) and 4 of Q (40.00 on 1131)."""
    sku = f"V42-{uuid.uuid4().hex[:6]}"
    p, q = await _two_account_lots(client, session, auth, sku)
    a = await _invoice(client, auth, [(p, sku, 8)])
    cid = auth["company_id"]
    assert await _claims_by_account(session, cid, a) == {"1130-OB": 40.0, "1131": 40.0}
    part = await _split(client, auth, p, 1)
    b = await _invoice(client, auth, [(part, sku, 1)])
    await _ship(client, auth, b, part)
    assert await _per_doc(session, auth) == {a: 70.0, b: 10.0}
    assert await _claims_by_account(session, cid, a) == {"1130-OB": 30.0, "1131": 40.0}
    await assert_settled(client, session, auth)


async def test_42_transfer_from_parent_lot_reference(client, session, auth):
    """The same transfer taken straight from P (no split): the reference the split case must match."""
    sku = f"V42R-{uuid.uuid4().hex[:6]}"
    p, q = await _two_account_lots(client, session, auth, sku)
    a = await _invoice(client, auth, [(p, sku, 8)])
    cid = auth["company_id"]
    b = await _invoice(client, auth, [(p, sku, 1)])
    await _ship(client, auth, b, p)
    assert await _claims_by_account(session, cid, a) == {"1130-OB": 30.0, "1131": 40.0}
    await assert_settled(client, session, auth)


async def test_42_split_descendant_transfer_keeps_the_books_settled(client, session, auth):
    """The same history as the split case, read by the books check: what A still sets aside is
    carried on the account its goods are on."""
    sku = f"V42S-{uuid.uuid4().hex[:6]}"
    p, q = await _two_account_lots(client, session, auth, sku)
    a = await _invoice(client, auth, [(p, sku, 8)])
    part = await _split(client, auth, p, 1)
    b = await _invoice(client, auth, [(part, sku, 1)])
    await _ship(client, auth, b, part)
    await assert_settled(client, session, auth)


# 4.3 ---------------------------------------------------------------------------------------

async def _receive_back(client, auth, cn: str, sku: str, lots: list[str]):
    r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
        "items": [{"sku": sku, "quantity": 1, "item_id": lot} for lot in lots],
        "idempotency_key": f"ret-{uuid.uuid4()}"})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("snapshot", [True, False])
async def test_43_full_return_of_a_sale_booked_before_rounding_reverses_what_it_booked(client, session, auth, snapshot):
    """Three lots of one SKU at 3.334 / 3.333 / 3.333 sold on one line: the sale booked 10.00
    of cost of goods sold (this release rounds each lot). All three come back. Cost of goods sold for the sale nets to 0.00 and
    the stock and books agree, with or without the finalize allocation snapshot (an invoice
    finalized before snapshots existed)."""
    from test_credit_and_return_bounds import _cn
    from test_money_stock_and_contact_invariants import _account_net
    from test_set_aside_older_paths import _strip_snapshot
    sku = f"V43-{uuid.uuid4().hex[:6]}"
    lots = [await _lot(client, auth, sku, 1, c) for c in (3.334, 3.333, 3.333)]
    inv = await _invoice(client, auth, [(lots[0], sku, 3)])
    await _ship(client, auth, inv, lots[0])
    cid = auth["company_id"]
    booked = round(await _account_net(session, cid, COGS), 2)
    if not snapshot:
        await _strip_snapshot(session, auth, inv)
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": lots[0], "qty": 3}])
    body = await _receive_back(client, auth, cn, sku, lots)
    assert (body["total_cogs_reversed"], round(await _account_net(session, cid, COGS), 2)) == (f"{booked:.2f}", 0.0)
    await assert_settled(client, session, auth)


@pytest.mark.parametrize("order", [(0, 1, 2), (2, 1, 0), (1, 2, 0)])
async def test_43_lot_by_lot_returns_without_snapshot_conserve_in_any_order(client, session, auth, order):
    """The same snapshot-less sale returned one lot at a time in different orders: each receipt
    reverses no more than the sale booked for that lot and the whole nets to 0.00."""
    from test_credit_and_return_bounds import _cn
    from test_money_stock_and_contact_invariants import _account_net
    from test_set_aside_older_paths import _strip_snapshot
    sku = f"V43O-{uuid.uuid4().hex[:6]}"
    lots = [await _lot(client, auth, sku, 1, c) for c in (3.334, 3.333, 3.333)]
    inv = await _invoice(client, auth, [(lots[0], sku, 3)])
    await _ship(client, auth, inv, lots[0])
    await _strip_snapshot(session, auth, inv)
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": lots[0], "qty": 3}])
    for i in order:
        await _receive_back(client, auth, cn, sku, [lots[i]])
    assert round(await _account_net(session, auth["company_id"], COGS), 2) == 0.0
    await assert_settled(client, session, auth)


# F4 ----------------------------------------------------------------------------------------

async def _stock_of(session, cid, sku: str) -> list[dict]:
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == cid, Projection.entity_type == "item",
        Projection.state["sku"].as_string() == sku))).scalars().all()
    return [r.state for r in rows if (r.state or {}).get("status") == "available"]


@pytest.mark.parametrize("kind", ["service", "freight"])
async def test_f4_a_return_never_makes_stock_of_a_nonphysical_product(client, session, auth, kind):
    """A service (or freight) product sold on an invoice and named on a credit note: receiving
    it back must not create an available, stocked lot (and books no stock gain)."""
    from test_credit_and_return_bounds import _cn
    sku = f"V4F-{uuid.uuid4().hex[:6]}"
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": sku, "name": "Fitting", "quantity": 1, "sell_by": "piece", "status": "available",
        "inventory_type": kind, "cost_total": 5.0})
    assert r.status_code == 200, r.text
    svc = r.json()["id"]
    inv = await _invoice(client, auth, [(svc, sku, 1)])
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": svc, "qty": 1}])
    cid = auth["company_id"]
    before = [s.get("inventory_type") for s in await _stock_of(session, cid, sku)]
    r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
        "items": [{"sku": sku, "quantity": 1, "unit_cost": 5.0}], "idempotency_key": f"ret-{uuid.uuid4()}"})
    after = [s.get("inventory_type") for s in await _stock_of(session, cid, sku)]
    made = after[len(before):] if r.status_code == 200 else []
    assert [t for t in made if (t or "stocked") in ("stocked", "component")] == [], (r.status_code, before, after)


async def test_f4_a_physical_product_never_stocked_stays_returnable(client, session, auth):
    """A physical product with no stock history comes back on a credit note raised on no invoice."""
    from test_credit_and_return_bounds import _cn
    sku = f"V4P-{uuid.uuid4().hex[:6]}"
    cn = await _cn(client, auth, None, [{"sku": sku, "qty": 1}])
    r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
        "items": [{"sku": sku, "quantity": 1, "unit_cost": 5.0}], "idempotency_key": f"ret-{uuid.uuid4()}"})
    assert r.status_code == 200, r.text
    assert len(await _stock_of(session, auth["company_id"], sku)) == 1
    await assert_settled(client, session, auth)
