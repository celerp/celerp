"""The owner's customer-return scenarios, each read through the books: journal balances,
inventory values, where the returned goods came from and which operation took them in."""
from __future__ import annotations

import uuid

import pytest

from test_cost_follows_goods import _invoice, _ship
from test_cost_restatement import _set_cost
from test_credit_and_return_bounds import _cn, _return
from test_invoice_unshipped_books import _lot

pytestmark = pytest.mark.asyncio


async def test_only_a_lot_with_units_back_refuses_a_cost_restatement(client, session, auth):
    """A return of one lot of a SKU leaves the cost of the SKU's other sold lots open to a
    correction; only the lot whose units came back refuses, naming the credit note."""
    sku = f"RRS-{uuid.uuid4().hex[:4]}"
    a, b = await _lot(client, auth, sku, 1, 30.0), await _lot(client, auth, sku, 1, 30.0)
    inv = await _invoice(client, auth, [(a, sku, 1), (b, sku, 1)])
    await _ship(client, auth, inv, a, b)
    cn = await _cn(client, auth, inv, [{"sku": sku, "qty": 1}])
    assert (await _return(client, auth, cn, sku, 1, a)).status_code == 200
    refused = await _set_cost(client, auth, a, 36.0)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["message_key"] == "inventory.err_restate_returned", refused.text
    allowed = await _set_cost(client, auth, b, 36.0)
    assert allowed.status_code == 200, allowed.text
