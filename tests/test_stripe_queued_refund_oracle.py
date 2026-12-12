# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Oracle for a refund the relay still holds when Stripe moves its payment onto a second
invoice. pi_split $600 pays in_a whole and is recorded; a $200 refund of it waits at the relay
while Stripe applies pi_split as $300 on in_a and $300 on in_b. The installation then takes the
new allocation and the refund, naming in_b when Stripe's credit note for it names in_b, or naming
no invoice when none does. The deliveries replayed are the relay's own, written by its serializer
(tests/fixtures/stripe_queued_refund.json, checked byte for byte against the relay by the relay's
app contract test). The refund comes off the invoice its credit note names, or is kept among the
unmatched refunds for a person to apply; never off in_a, the invoice the earlier allocation chose.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from migration_support import real_client, real_engine  # noqa: F401
from stripe_connector_support import doc_of, stripe_company, stripe_relay  # noqa: F401  (fixtures)
from test_receipt_lifecycle_oracle import invariants
from test_split_payment_import import _two_open_invoices, _unmatched

pytestmark = pytest.mark.asyncio

_DELIVERIES = json.loads((Path(__file__).parent / "fixtures" / "stripe_queued_refund.json").read_text())


@pytest.mark.parametrize("noted, outstanding, unmatched", [
    ("in_b", {"in_a": 300.0, "in_b": 200.0}, []),
    ("None", {"in_a": 300.0, "in_b": 0.0}, ["re_1"]),
], ids=["credit note on in_b", "no credit note"])
async def test_a_refund_queued_while_stripe_moved_its_payment_comes_off_the_invoice_it_names(
        stripe_company, noted, outstanding, unmatched):
    from celerp.services.payments import receive_payment, receive_refund
    receivers = {"invoice.payment": receive_payment, "invoice.refund": receive_refund}
    co = stripe_company
    await _two_open_invoices(co)
    for batch in _DELIVERIES[noted]:
        for delivery in batch:
            assert await receivers[delivery["event_type"]]({**delivery["payload"], "company_id": co.cid}) is True
    assert {i: float((await doc_of(co, i))["amount_outstanding"]) for i in outstanding} == outstanding
    assert [r["refund_id"] for r in (await _unmatched(co))["refunds"]] == unmatched
    await invariants(co, 600.0)  # the payment's postings and kept part still sum to what it received
