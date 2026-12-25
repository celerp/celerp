# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""An expired lot is still stock on the books, so it can be written off as it is, and
undoing the write-off puts it back as Expired, not as Available."""
from __future__ import annotations

import pytest

from celerp.services.lot_origin import in_stock
from test_cost_restatement import _state
from test_posting_roles_kept_stock import _available, _ok, _write_off
from test_writeoff_zero_cost import _writeoff_entries

pytestmark = pytest.mark.asyncio


async def _expired(client, auth, cost: float, qty: float) -> str:
    lot = await _available(client, auth, cost, qty)
    await _ok(client, auth, "POST", f"/items/{lot}/expire")
    return lot


async def test_an_expired_lot_is_written_off_whole_and_undo_returns_it_to_expired(session, client, auth):
    """Red statement: the write-off refused the expired lot as sold, moved or deleted."""
    lot = await _expired(client, auth, 88.0, 40)
    account = (await _state(session, auth, lot))["inventory_account_code"]
    wo = await _write_off(client, auth, lot, 40)
    assert (await _state(session, auth, lot))["status"] == "disposed"
    [je] = await _writeoff_entries(session, auth, wo)
    assert {(e["account"], float(e["debit"] or 0), float(e["credit"] or 0)) for e in je["entries"]} == \
        {("6950", 88.0, 0.0), (account, 0.0, 88.0)}

    await _ok(client, auth, "POST", f"/lists/{wo}/undo-write-off")
    state = await _state(session, auth, lot)
    assert (state["status"], state["quantity"], in_stock(state)) == ("expired", 40, True)


async def test_part_of_an_expired_lot_is_written_off_and_both_parts_stay_expired(session, client, auth):
    lot = await _expired(client, auth, 100.0, 50)
    wo = await _write_off(client, auth, lot, 40)
    kept = await _state(session, auth, lot)
    assert (kept["status"], kept["quantity"]) == ("expired", 10)
    [child] = [l["disposed_entity_id"] for l in (await _state(session, auth, wo))["line_items"]
               if l.get("disposed_entity_id")]
    assert child != lot and (await _state(session, auth, child))["status"] == "disposed"

    await _ok(client, auth, "POST", f"/lists/{wo}/undo-write-off")
    for part in (child, lot):
        state = await _state(session, auth, part)
        assert state["status"] == "expired" and in_stock(state), "an expired part left the books"


async def test_an_available_lot_written_off_and_undone_is_available_again(session, client, auth):
    lot = await _available(client, auth, 10.0, 2)
    wo = await _write_off(client, auth, lot, 2)
    await _ok(client, auth, "POST", f"/lists/{wo}/undo-write-off")
    assert (await _state(session, auth, lot))["status"] == "available"


async def test_an_expired_lot_the_books_do_not_hold_is_not_written_off(session, client, auth):
    """Red statement: a lot expired with no value left on the books was written off, crediting its account."""
    import uuid

    from celerp.events.engine import emit_event

    lot = await _available(client, auth, 30.0, 3)
    # A lot that went to Expired without the books keeping it (as one did before Expire kept it).
    await emit_event(session, company_id=auth["company_id"], entity_id=lot, entity_type="item",
                     event_type="item.status.set", data={"new_status": "expired"}, actor_id=None,
                     location_id=None, source="test", idempotency_key=str(uuid.uuid4()), metadata_={})
    await session.commit()
    assert not in_stock(await _state(session, auth, lot))
    wo = (await _ok(client, auth, "POST", "/lists/writeoff", {"entity_ids": [lot]}))["id"]
    await _ok(client, auth, "POST", f"/lists/{wo}/writeoff-line", {"item_id": lot, "qty_out": 3, "account": "6950"})

    r = await client.post(f"/lists/{wo}/write-off", headers=auth["headers"])
    assert r.status_code == 422, f"a lot the books do not hold was written off: {r.text}"
    assert r.json()["detail"]["message_key"] == "documents.err_writeoff_item_gone"
    await session.rollback()
    assert (await _state(session, auth, lot))["status"] == "expired"
    assert await _writeoff_entries(session, auth, wo) == []
