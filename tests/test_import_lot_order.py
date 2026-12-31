# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Lots made in one import share one creation time. First in, first out and last in, first
out then follow the order the import recorded them in, never their ids: the same lot is
reserved and costed, before and after the records are rebuilt."""
from __future__ import annotations

import uuid

import pytest

from celerp.models.projections import Projection
from celerp.projections.engine import ProjectionEngine
from celerp.services.company_lock import lock_company
from celerp.services.fulfill import returned_from
from test_credit_and_return_bounds import _as_the_release_wrote, _no_sale, _return
from test_money_stock_and_contact_invariants import _account_net
from test_return_scenarios import _memo


async def _import(client, auth, lots: list[tuple[str, float]], method: str) -> None:
    r = await client.post("/items/import/batch", headers=auth["headers"], json={"records": [{
        "entity_id": eid, "event_type": "item.created", "source": "import", "idempotency_key": uuid.uuid4().hex,
        "data": {"sku": "TIED", "name": "Tied lot", "quantity": 1, "sell_by": "piece", "status": "available",
                 "cost_total": cost, "allow_splitting": True, "pick_method": method},
    } for eid, cost in lots]})
    assert r.status_code == 200 and r.json()["created"] == len(lots), r.text


async def _invoice(client, auth, quantity: int = 2) -> str:
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "total": 50.0 * quantity,
        "line_items": [{"line_id": str(uuid.uuid4()), "entity_id": "item:m", "sku": "TIED", "name": "Tied lot",
                        "quantity": quantity, "unit_price": 50.0, "sell_by": "piece"}]})
    assert r.status_code == 200, r.text
    return r.json()["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("rebuilt", [False, True])
@pytest.mark.parametrize("method,taken,cost", [("fifo", "item:z", 15.0), ("lifo", "item:a", 35.0)])
async def test_lots_of_one_import_are_drawn_in_the_order_they_were_recorded(
        session, client, auth, method, taken, cost, rebuilt):
    company_id = auth["company_id"]
    await _import(client, auth, [("item:m", 5.0)], method)
    await _import(client, auth, [("item:z", 10.0), ("item:b", 20.0), ("item:a", 30.0)], method)
    if rebuilt:
        await lock_company(session, company_id)
        await ProjectionEngine.rebuild(session, company_id)
        await session.commit()

    async def row(eid: str) -> Projection:
        return await session.get(Projection, {"company_id": company_id, "entity_id": eid}, populate_existing=True)

    assert len({(await row(eid)).created_at for eid in ("item:z", "item:b", "item:a")}) == 1

    before = await _account_net(session, company_id, "5100")
    doc = await _invoice(client, auth)
    r = await client.post(f"/docs/{doc}/finalize", headers=auth["headers"])
    assert r.status_code == 200, r.text
    assert await _account_net(session, company_id, "5100") - before == cost

    line = (await client.get(f"/docs/{doc}", headers=auth["headers"])).json()["line_items"][0]["line_id"]
    r = await client.post(f"/docs/{doc}/reserve-lines", headers=auth["headers"], json={
        "line_ids": [line], "new_status": "reserved"})
    assert r.status_code == 200, r.text
    reserved = {eid for eid in ("item:z", "item:b", "item:a") if (await row(eid)).state["status"] == "reserved"}
    assert reserved == {taken}


@pytest.mark.asyncio
async def test_a_return_with_no_sale_takes_the_cost_of_the_last_recorded_lot(session, client, auth):
    """Two lots of one import are equally old: goods that come back with no sale to take back
    cost what the lot recorded last cost, whatever the lots' ids."""
    await _import(client, auth, [("item:z", 10.0), ("item:a", 30.0)], "fifo")
    memo = await _memo(client, auth, None, [("TIED", 1, 40.0)])
    await _no_sale(session, auth, await _return(client, auth, memo, "TIED", 1), 30.0, "TIED")


@pytest.mark.asyncio
async def test_a_credit_note_offers_the_last_recorded_lot_first(session, client, auth):
    """An invoice shipped two equally old lots: its credit note offers back the lot recorded
    last, the one a return that names no lot takes."""
    await _import(client, auth, [("item:m", 10.0), ("item:a", 30.0)], "fifo")
    invoice = await _invoice(client, auth)
    assert (await client.post(f"/docs/{invoice}/finalize", headers=auth["headers"])).status_code == 200
    line = (await client.get(f"/docs/{invoice}", headers=auth["headers"])).json()["line_items"][0]["line_id"]
    shipped = await client.post(f"/docs/{invoice}/fulfill-lines", headers=auth["headers"], json={"line_ids": [line]})
    assert shipped.status_code == 200, shipped.text
    memo = await _memo(client, auth, invoice, [("TIED", 1, 40.0)])
    offer = (await client.get(f"/docs/{memo}", headers=auth["headers"])).json()["return_offer"]
    assert [row["item_id"] for row in offer] == ["item:a"]
    back = await _return(client, auth, memo, "TIED", 1)
    assert back.status_code == 200 and back.json()["total_cogs_reversed"] == "30.00", back.text


@pytest.mark.asyncio
async def test_units_past_what_a_lot_sold_count_against_the_last_recorded_lot(session, client, auth):
    """A release valued a return of two units from one of three equally old sold lots: the unit
    past what that lot sold counts against the lot recorded last of the other two."""
    await _import(client, auth, [("item:z", 40.0), ("item:m", 30.0), ("item:a", 10.0)], "fifo")
    invoice = await _invoice(client, auth, 3)
    assert (await client.post(f"/docs/{invoice}/finalize", headers=auth["headers"])).status_code == 200
    line = (await client.get(f"/docs/{invoice}", headers=auth["headers"])).json()["line_items"][0]["line_id"]
    shipped = await client.post(f"/docs/{invoice}/fulfill-lines", headers=auth["headers"], json={"line_ids": [line]})
    assert shipped.status_code == 200, shipped.text
    back = await _return(client, auth, await _memo(client, auth, None, [("TIED", 2, 40.0)]), "TIED", 2)
    assert back.status_code == 200, back.text
    await _as_the_release_wrote(session, auth, [b["item_id"] for b in back.json()["received_items"]], "item:a", 10.0)
    session.expire_all()
    took = await returned_from(session, uuid.UUID(str(auth["company_id"])), ["item:z", "item:m", "item:a"])
    assert {lot: units for lot, (units, _) in took.items()} == {"item:a": 1, "item:m": 1}
