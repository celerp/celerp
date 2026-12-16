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
from stripe_connector_support import doc_of, invoice, stripe_company, stripe_relay, sync  # noqa: F401  (fixtures)
from test_receipt_lifecycle_oracle import invariants
from test_split_payment_import import _two_open_invoices, _unmatched

pytestmark = pytest.mark.asyncio

_DELIVERIES = json.loads((Path(__file__).parent / "fixtures" / "stripe_queued_refund.json").read_text())
# The relay stores the first payment delivery without allocation_seq and sends it with its place
# in the payment's deliveries (push_delivery), 0 for the first.
FIRST_SEQ = 0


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


def _refunded(doc: dict) -> float:
    return sum(float(p.get("refunded") or 0) for p in doc.get("payments") or [] if p.get("status") != "deleted")


@pytest.mark.parametrize("names, second", [
    (None, True), ("in_b", True), ("in_b", False),
], ids=["names no invoice", "names in_b", "names in_b not yet imported"])
async def test_a_refund_booked_then_delivered_again_after_its_payment_moved_is_booked_once(
        stripe_company, names, second):
    """The relay sent re_1 naming in_a and it was booked there, but the acknowledgement was lost, so
    the relay still holds it; Stripe then moves pi_split onto in_a and in_b, and the relay's retry
    (or a replay after a restore) sends the same change under the new allocation, naming no invoice
    or in_b. Stripe's move takes it back off in_a's leaving share, kept there for the delivery
    under the new allocation: naming in_b it is booked on in_b, now or once in_b is imported;
    naming none, nothing attributes it to either invoice, so it is kept for a person to apply,
    as when it arrived after the move. Never booked twice."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co, second=second)
    (first,), (moved, refund) = _DELIVERIES["None"]
    assert await receive_payment({**first["payload"], "company_id": co.cid, "allocation_seq": FIRST_SEQ}) is True
    sent = {**refund["payload"], "company_id": co.cid, "shares": first["payload"]["shares"], "stripe_invoice": "in_a",
            "allocation_seq": FIRST_SEQ}
    assert await receive_refund(sent) is True
    assert _refunded(await doc_of(co, "in_a")) == 200.0
    assert await receive_payment({**moved["payload"], "company_id": co.cid}) is True
    assert await receive_refund({**refund["payload"], "company_id": co.cid, "stripe_invoice": names}) is True
    if not second:
        co.relay.change("invoice.finalized", invoice("in_b", number="EX-B", status="open", amount=30000))
        assert (await sync(co)).ok
        assert await receive_payment({**moved["payload"], "company_id": co.cid,
                                      "entity_id": "doc:stripe:invoice:in_b"}) is True
    assert [r["refund_id"] for r in (await _unmatched(co))["refunds"]] == ([] if names else ["re_1"])
    on = (0.0, 200.0) if names else (0.0, 0.0)
    assert (_refunded(await doc_of(co, "in_a")), _refunded(await doc_of(co, "in_b"))) == on
    # Each invoice holds the share Stripe now applies to it (300.00 each) less the refund booked on it.
    assert [float((await doc_of(co, i))["amount_outstanding"]) for i in ("in_a", "in_b")] == [300.0 + on[0], on[1]]
    await invariants(co, 600.0)


async def test_a_dispute_and_release_delivered_again_after_the_payment_moved_are_recorded_once(stripe_company):
    """The relay rewrites a dispute step and a release it still holds to the payment's new
    allocation, as it does a refund: each, recorded under the first allocation and delivered again
    under the moved one (naming in_b), is recorded once, where it was first recorded; the release
    also reaches the share the move put on in_b, once."""
    from celerp.services.payments import receive_dispute, receive_payment, receive_release
    from stripe_connector_support import ledger_count
    from test_split_payment_import import _journal
    co = stripe_company
    await _two_open_invoices(co)
    (first,), (moved, _) = _DELIVERIES["None"]
    step = {"dispute_id": "dp_1", "state": "funds_withdrawn", "outcome": None, "amount_minor": 20000,
            "currency": "usd", "occurred_at": "2026-03-10T10:00:00+00:00", "amount_received": 60000}
    release = {"released_at": "2026-03-06T10:00:00+00:00"}
    for delivery, entity in ((first, "in_a"), (moved, "in_b")):
        payload = {**delivery["payload"], "company_id": co.cid}
        assert await receive_payment(payload) is True
        named = {**payload, "entity_id": f"doc:stripe:invoice:{entity}"}
        assert await receive_dispute({**named, **step}) is True
        assert await receive_release({**named, **release}) is True
    assert await ledger_count(co, "doc.payment.disputed") == 1
    assert [len(await _journal(co, f"doc:stripe:invoice:{i}", "dispute")) for i in ("in_a", "in_b")] == [1, 0]
    # The release reaches each share of the moved allocation once, as when the move came before it.
    assert [[bool(p.get("stripe_released_at")) for p in (await doc_of(co, i))["payments"] if p["status"] == "active"]
            for i in ("in_a", "in_b")] == [[True], [True]]
    await invariants(co, 600.0)


@pytest.mark.parametrize("again", ["applied-none", "applied-in_a", "applied-in_b", "reversed-in_b"])
@pytest.mark.parametrize("door", ["stripe", "person", "waiting"])
async def test_a_refund_change_is_booked_once_whichever_door_booked_it_first(stripe_company, door, again):
    """re_1 ($200 of pi_split, now $300 on in_a and $300 on in_b) is booked on in_a by Stripe's
    delivery naming in_a, or by a person applying the kept refund to in_a, or is kept and still
    waits. The relay then delivers the same change again, or its reversal, naming no invoice or
    an invoice. A booked change is a quiet repeat, except that Stripe's booking moves to in_b when
    a delivery read from the payment's current allocation names in_b (naming none, it stays); a
    reversal takes it back where it was booked; a kept refund nobody booked is booked on the
    invoice the delivery names.
    A refund a person applied stays listed, applied, so the person can still undo it."""
    from celerp.services.payments import receive_payment, receive_refund
    from test_split_payment_import import _apply
    co = stripe_company
    await _two_open_invoices(co)
    (first,), (moved, refund) = _DELIVERIES["None"]
    for p in (first, moved):
        assert await receive_payment({**p["payload"], "company_id": co.cid}) is True
    base = {**refund["payload"], "company_id": co.cid}
    assert await receive_refund({**base, "stripe_invoice": "in_a" if door == "stripe" else None}) is True
    if door == "person":
        r = await _apply(co, "re_1", "doc:stripe:invoice:in_a")
        assert r.status_code < 300, r.text
    booked = (0.0, 0.0) if door == "waiting" else (200.0, 0.0)
    assert (_refunded(await doc_of(co, "in_a")), _refunded(await doc_of(co, "in_b"))) == booked
    transition, names = again.split("-")
    assert await receive_refund({**base, "transition": transition,
                                 "stripe_invoice": None if names == "none" else names}) is True
    got = (_refunded(await doc_of(co, "in_a")), _refunded(await doc_of(co, "in_b")))
    kept = [r["refund_id"] for r in (await _unmatched(co))["refunds"]]
    if door == "waiting" and transition == "applied":
        expected = {"none": (0.0, 0.0), "in_a": (200.0, 0.0), "in_b": (0.0, 200.0)}[names]
        assert (got, kept) == (expected, ["re_1"] if names == "none" else []), f"{door}/{again}: {got} {kept}"
    elif door == "waiting":
        assert got == (0.0, 0.0), f"{door}/{again}: a reversal of a refund nobody booked booked something: {got}"
    elif transition == "applied":
        expected = (0.0, 200.0) if (door, names) == ("stripe", "in_b") else (200.0, 0.0)
        assert (got, kept) == (expected, ["re_1"] if door == "person" else []), f"{door}/{again}: {got} {kept}"
    else:
        assert got == (0.0, 0.0), f"{door}/{again}: the reversal is not taken back where it was booked: {got}"
    await invariants(co, 600.0)
