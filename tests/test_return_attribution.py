"""What of a sold lot a customer return took back, as every reader reads it (fulfill.returned_from).

A return a release recorded past what its named lot sold counts the rest only against lots the
return could have taken back: on a credit note raised on an invoice, the lots that invoice
shipped; on a note raised on no invoice, lots of its SKU sold before the return was received.
Another invoice's goods keep their whole allowance, and a later sale is never read as returned."""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from celerp.services.fulfill import outstanding_physical_lines, returned_from
from test_cost_follows_goods import _invoice, _ship
from test_credit_and_return_bounds import _as_the_release_wrote, _cn, _return
from test_invoice_unshipped_books import _lot

pytestmark = pytest.mark.asyncio


async def _back(session, auth, lots):
    session.expire_all()
    return await returned_from(session, uuid.UUID(str(auth["company_id"])), lots)


async def test_a_linked_return_spanning_lots_stays_within_its_invoice(client, session, auth):
    """Invoice A shipped two lots of a SKU, a later invoice B a more recent lot of it. A release
    took 2 units back on a note on A valued from A's first lot: the unit past it counts against
    A's other lot, and B's lot keeps its whole allowance (B's own note still takes it back)."""
    from celerp.models.projections import Projection
    sku = f"RAL-{uuid.uuid4().hex[:4]}"
    a = [await _lot(client, auth, sku, 1, cost) for cost in (30.0, 10.0)]
    inv_a = await _invoice(client, auth, [(lot, sku, 1) for lot in a])
    for lot in a:
        await _ship(client, auth, inv_a, lot)
    b = await _lot(client, auth, sku, 1, 50.0)
    inv_b = await _invoice(client, auth, [(b, sku, 1)])
    await _ship(client, auth, inv_b, b)
    r = await _return(client, auth, await _cn(client, auth, inv_a, [{"sku": sku, "qty": 2}]), sku, 2)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [x["item_id"] for x in r.json()["received_items"]], a[0], 10.0)
    assert await _back(session, auth, [*a, b]) == {a[0]: (Decimal(1), Decimal(20)), a[1]: (Decimal(1), Decimal(10))}
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": inv_b})
    assert [(ln.fulfilled, ln.outstanding) for ln in (await outstanding_physical_lines(session, auth["company_id"], [row]))[inv_b]] == [(1.0, 0.0)]
    r = await _return(client, auth, await _cn(client, auth, inv_b, [{"sku": sku, "qty": 1}]), sku, 1)
    assert r.status_code == 200, r.text
    assert r.json()["total_cogs_reversed"] == "50.00", r.text


async def test_an_unlinked_return_is_never_read_against_a_later_sale(client, session, auth):
    """Two lots sold, a release took 2 back on a note on no invoice valued from the first; a
    third lot (created before the return, the most recent of the SKU) sells only afterwards.
    The unit past the first lot counts against the second, never against the later sale."""
    sku = f"RUL-{uuid.uuid4().hex[:4]}"
    early = [await _lot(client, auth, sku, 1, cost) for cost in (30.0, 10.0)]
    for lot in early:
        await _ship(client, auth, await _invoice(client, auth, [(lot, sku, 1)]), lot)
    late = await _lot(client, auth, sku, 1, 70.0)
    r = await _return(client, auth, await _cn(client, auth, None, [{"sku": sku, "qty": 2}]), sku, 2)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [x["item_id"] for x in r.json()["received_items"]], early[0], 15.0)
    await _ship(client, auth, await _invoice(client, auth, [(late, sku, 1)]), late)
    want = {early[0]: (Decimal(1), Decimal(30)), early[1]: (Decimal(1), Decimal(10))}
    assert await _back(session, auth, [*early, late]) == want
    # Deterministic whichever lots are asked about.
    assert await _back(session, auth, [late]) == {}
    assert await _back(session, auth, [early[1], late]) == {early[1]: want[early[1]]}
