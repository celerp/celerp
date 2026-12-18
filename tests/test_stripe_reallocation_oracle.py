# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Oracle for a Stripe payment Stripe moves between invoices and back. Stripe detaches a
successful payment from an invoice and attaches it again (its invoice payments API), so
the $1,000 pi_split goes $600 to in_a and $300 to in_b (A), then $300 to in_b alone (B),
then all of it to the customer's balance (none), then A again. The same holds for a payment
Stripe applies whole to in_a (one share) and moves wholly onto the balance and back, and for a
change the relay learns from an event for an invoice it never adopted (in_b, after A was
delivered through in_a alone), and for a payment imported on its own, while it paid no invoice
(a delivery naming no invoice and carrying no allocation), that Stripe then applies to in_a, to
both invoices, and takes off both. The deliveries replayed are the relay's own, written by its serializer
(tests/fixtures/stripe_reallocated_payment.json, checked byte for byte against the relay by
its tests/test_stripe_app_contract.py). After every step:

O1  the allocation follows Stripe's: a payment once applied is not fixed to its invoices;
O2  an invoice Stripe takes the payment off returns to open, and to paid when it comes back;
O3  the payment is received once: its postings plus what is unmatched are the $1,000;
O4  both invoices reconcile: each one's outstanding is its total less what it holds, its
    status follows, and the books' receivables and deposit account agree;
O5  any order the relay can hand the deliveries over in, with duplicates, a stale delivery
    sent again and a delivery delayed until after the next change, ends in the same state;
O6  rebuilding the ledger gives back exactly the stored records and trial balance;
O7  a dispute Stripe opens while the payment holds no invoice reads that allocation: it is
    held with the payment kept unmatched, never recorded on an invoice the payment left.
O8  a payment imported on its own and applied to invoices afterwards is refunded, disputed
    and released on the invoices holding it, and its first delivery sent again changes nothing
    it received.
The relay sends a payment's deliveries one at a time, the next only once the last is
acknowledged (its tests/test_instance_events.py), so a delivery written under an earlier
allocation never lands after a later one; a delivery still waiting carries the newest.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from migration_support import real_client, real_engine  # noqa: F401
from stripe_connector_support import doc_of, stripe_company, stripe_relay  # noqa: F401  (fixtures)
from test_receipt_lifecycle_oracle import _books, _kept_and_posted, _trial, invariants
from test_split_payment_import import _two_open_invoices

pytestmark = pytest.mark.asyncio

_STAGES = json.loads((Path(__file__).parent / "fixtures" / "stripe_reallocated_payment.json").read_text())
TOTALS = {"in_a": 600.0, "in_b": 300.0}
SCENARIOS = {s["scenario"]: () for s in _STAGES}
for _s in _STAGES:
    SCENARIOS[_s["scenario"]] += (_s["stage"],)
STAGES = SCENARIOS["split"]  # A, B, none (all of it on the balance), A again


def _delivery(co, stage: str) -> dict:
    """The relay's delivery at *stage* (a stage name is unique across scenarios), for this company."""
    payload = next(s["delivery"] for s in _STAGES if s["stage"] == stage)
    return {**payload, "company_id": co.cid}


def _shares(stage: str) -> dict[str, float]:
    payload = next(s["delivery"] for s in _STAGES if s["stage"] == stage)
    return {s["invoice"]: s["amount_minor"] / 100 for s in payload.get("shares", ())}


async def _deliver(co, stage: str) -> None:
    from celerp.services.payments import receive_payment
    assert await receive_payment(_delivery(co, stage)) is True


async def _held(co) -> dict[str, float]:
    """What each invoice holds of pi_split, by Stripe invoice id."""
    posted, _ = await _kept_and_posted(co, co.cid)
    held = dict.fromkeys(TOTALS, 0.0)
    for entity_id, _, amount in posted:
        held[entity_id.rsplit(":", 1)[-1]] = round(held[entity_id.rsplit(":", 1)[-1]] + amount, 2)
    return held


def _balance(trial: dict, code: str) -> float:
    row = next((r for r in trial["lines"] if r["code"] == code), None)
    return round(float(row["total_debit"]) - float(row["total_credit"]), 2) if row else 0.0


async def _reconciled(co, stage: str) -> None:
    """O1, O2, O3 and O4 at *stage*."""
    shares = _shares(stage)
    held = await _held(co)
    assert held == {i: shares.get(i, 0.0) for i in TOTALS}, ("O1", stage, held)
    for invoice, total in TOTALS.items():
        doc = await doc_of(co, invoice)
        outstanding = float(doc["amount_outstanding"])
        assert outstanding == round(total - held[invoice], 2), ("O4", stage, invoice, outstanding)
        assert (doc["status"] == "paid") == (outstanding == 0), ("O2", stage, invoice, doc["status"])
    await invariants(co, _delivery(co, stage)["amount_minor"] / 100)              # O3
    trial = await _trial(co, co.headers)
    assert _balance(trial, "1120") == round(sum(TOTALS.values()) - sum(held.values()), 2), ("O4 AR", trial)
    assert _balance(trial, "1111") == round(sum(held.values()), 2), ("O4 deposit", trial)


async def test_a_payment_applied_to_an_invoice_moves_with_stripes_allocation(stripe_company):
    """O1: in_a held $600 of the payment; once Stripe takes it off in_a, in_a holds nothing
    of it and in_b keeps its $300."""
    co = stripe_company
    await _two_open_invoices(co)
    await _deliver(co, "A")
    assert await _held(co) == {"in_a": 600.0, "in_b": 300.0}
    await _deliver(co, "B")
    assert await _held(co) == {"in_a": 0.0, "in_b": 300.0}


async def test_a_paid_invoice_returns_to_open_and_to_paid_with_its_payment(stripe_company):
    """O2: in_a is paid, open for its whole $600 once Stripe detaches the payment, and paid
    again once Stripe attaches it."""
    co = stripe_company
    await _two_open_invoices(co)
    seen = []
    for stage in ("A", "B", "A again"):
        await _deliver(co, stage)
        doc = await doc_of(co, "in_a")
        seen.append((doc["status"], float(doc["amount_outstanding"])))
    assert seen[0] == ("paid", 0.0) and seen[2] == ("paid", 0.0), seen
    assert seen[1][0] != "paid" and seen[1][1] == 600.0, seen


async def test_moving_the_payment_never_receives_it_twice(stripe_company):
    """O3: after every step the payment's postings plus what is unmatched are the $1,000
    received, never more."""
    co = stripe_company
    await _two_open_invoices(co)
    for stage in STAGES:
        await _deliver(co, stage)
        await invariants(co, 1000.0)


async def test_both_invoices_and_the_books_reconcile_after_every_step(stripe_company):
    """O4: each invoice's outstanding and status, and the receivables and deposit balances,
    agree with what each invoice holds after every step."""
    co = stripe_company
    await _two_open_invoices(co)
    for stage in STAGES:
        await _deliver(co, stage)
        await _reconciled(co, stage)


# What the installation can receive, in the order it can receive it: a stage's delivery
# again (a lost acknowledgement), B never sent before the next change (delayed: the
# waiting delivery then carries A), the stale B sent twice before A is queued, and the
# deliveries waiting at the end (all A) in any order.
ORDERS = {
    "in_order": STAGES,
    "none_twice": ("A", "B", "none", "none", "A again"),
    "none_delayed_past_the_next_change": ("A", "B", "A again", "A again"),
    "every_delivery_twice": ("A", "A", "B", "B", "A again", "A again"),
    "b_delayed_past_the_next_change": ("A", "A again", "A again"),
    "stale_b_again_then_the_waiting_ones": ("A", "B", "B", "A again", "A again", "A again"),
    "the_first_delivery_again_last": ("A", "B", "A again", "A"),
}


@pytest.mark.parametrize("order", list(ORDERS), ids=list(ORDERS))
async def test_every_order_the_deliveries_can_arrive_in_ends_in_the_same_state(stripe_company, order):
    """O5: every order converges on the state the in-order replay ends in: A, reconciled,
    and the same records and books."""
    co = stripe_company
    await _two_open_invoices(co)
    for stage in ORDERS[order]:
        await _deliver(co, stage)
        await invariants(co, 1000.0)
    await _reconciled(co, "A again")
    held = await _held(co)
    assert held == {"in_a": 600.0, "in_b": 300.0}, held
    posted, kept = await _kept_and_posted(co, co.cid)
    assert [(e, a) for e, _, a in posted] == [("doc:stripe:invoice:in_a", 600.0),
                                             ("doc:stripe:invoice:in_b", 300.0)], posted
    assert kept == [("pi_split:balance", 10000)], kept
    trial = await _trial(co, co.headers)
    assert (_balance(trial, "1120"), _balance(trial, "1111")) == (0.0, 900.0), trial


async def _rebuilds_as_stored(co) -> None:
    """O6."""
    stored, trial = await _books(co, co.cid), await _trial(co, co.headers)
    r = await co.api.post("/ledger/rebuild", headers=co.headers)
    assert r.status_code == 200, r.text
    assert await _books(co, co.cid) == stored
    assert await _trial(co, co.headers) == trial


@pytest.mark.parametrize("scenario", list(SCENARIOS), ids=list(SCENARIOS))
async def test_every_stage_reconciles_and_the_ledger_rebuilds_as_stored(stripe_company, scenario):
    """O1 to O4 and O6 after every stage of each scenario: the split payment moved between the
    invoices and the balance, the whole payment moved onto the balance and back (in_a open for
    its $600 while the $600 is kept unmatched), and the change learnt through in_b, never
    adopted (in_a alone keeps $600 and in_b returns to open), and the payment imported on its
    own (kept unmatched whole, then on in_a, on both, and unmatched whole again: one payment of
    $1,000 throughout)."""
    co = stripe_company
    await _two_open_invoices(co)
    for stage in SCENARIOS[scenario]:
        await _deliver(co, stage)
        await _reconciled(co, stage)
        await _rebuilds_as_stored(co)


async def test_a_dispute_while_the_payment_holds_no_invoice_is_kept_with_the_payment(stripe_company):
    """O7: Stripe moves pi_split onto the customer's balance and the relay sends the dispute
    with that allocation (shares []). The payment keeps it and no invoice records it; once
    Stripe attaches the payment again the dispute is recorded once, on the share delivered,
    and delivered again it changes nothing."""
    from celerp.services.payments import receive_dispute
    from test_split_payment_import import _dispute, _dispute_of
    co = stripe_company
    await _two_open_invoices(co)
    for stage in ("A", "none"):
        await _deliver(co, stage)
    assert await receive_dispute(_dispute(co, "funds_withdrawn", shares=())) is True
    for invoice in TOTALS:
        assert _dispute_of(await doc_of(co, invoice)) is None, invoice
    await _reconciled(co, "none")
    await _rebuilds_as_stored(co)
    await _deliver(co, "A again")
    for _ in range(2):  # recorded with the payment, then delivered again: no change
        recorded = [i for i in TOTALS if _dispute_of(await doc_of(co, i))]
        assert len(recorded) == 1, recorded
        assert await receive_dispute(_dispute(co, "funds_withdrawn")) is True
    await invariants(co, 1000.0)
    await _rebuilds_as_stored(co)


async def test_a_payment_imported_on_its_own_is_refunded_disputed_and_released_where_it_is_held(stripe_company):
    """O8: pi_split is imported while it pays no invoice and kept unmatched whole; Stripe then
    applies it to in_a and in_b. A refund Stripe's credit note puts on in_a is given back from
    in_a's share, the dispute is recorded once on an invoice holding a share, the release marks
    both shares, and the first delivery (no invoice, no allocation) sent again leaves the
    payment the $1,000 received, on the same invoices."""
    from celerp.services.payments import receive_dispute, receive_refund, receive_release
    from test_split_payment_import import _dispute, _dispute_of, _refund
    co = stripe_company
    await _two_open_invoices(co)
    for stage in ("on its own", "then on both"):
        await _deliver(co, stage)
        await _reconciled(co, stage)
    on_its_own = {"entity_id": None}                # the relay names no invoice for this payment
    read_from = {"allocation_seq": _delivery(co, "then on both")["allocation_seq"]}
    assert await receive_refund({**_refund(co, "re_a", "in_a"), **on_its_own, **read_from}) is True
    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 100.0
    assert float((await doc_of(co, "in_b"))["amount_outstanding"]) == 0
    assert await receive_dispute({**_dispute(co, "funds_withdrawn"), **on_its_own}) is True
    assert len([i for i in TOTALS if _dispute_of(await doc_of(co, i))]) == 1
    released = {**_delivery(co, "then on both"), "released_at": "2026-03-07T10:00:00+00:00"}
    assert await receive_release(released) is True
    marks = {p.get("allocation"): p.get("stripe_released_at")
             for i in TOTALS for p in (await doc_of(co, i))["payments"] if p.get("reference") == "pi_split"}
    assert set(marks) == {"pi_split:in_a", "pi_split:in_b"} and all(marks.values()), marks
    await _deliver(co, "on its own")
    assert await _held(co) == {"in_a": 600.0, "in_b": 300.0}
    await invariants(co, 1000.0)
    await _rebuilds_as_stored(co)


async def test_a_share_stripe_attaches_again_for_another_amount_is_posted_at_the_new_amount(stripe_company):
    """Stripe moves $100 of pi_split's share on in_a onto the customer's balance: the $600 share
    is taken off in_a and posted again at $500 on the invoice as the detaching left it, the $100
    kept unmatched, and the ledger rebuilds as stored."""
    co = stripe_company
    await _two_open_invoices(co)
    await _deliver(co, "A")
    from celerp.services.payments import receive_payment
    less = {**_delivery(co, "A"), "shares": [{"invoice": "in_a", "amount_minor": 50000},
                                             {"invoice": "in_b", "amount_minor": 30000}]}
    assert await receive_payment(less) is True
    assert await _held(co) == {"in_a": 500.0, "in_b": 300.0}
    doc = await doc_of(co, "in_a")
    assert (float(doc["amount_outstanding"]), doc["status"]) == (100.0, "partial")
    await invariants(co, 1000.0)
    await _rebuilds_as_stored(co)


async def test_a_share_refunded_before_stripe_detached_it_is_taken_off(stripe_company):
    """A refund booked on in_a's share is what once made taking the share off refuse: Stripe then
    detaches it, so in_a owes its total again, the refund waits with the kept refunds, and the
    rest of the payment is allocated by Stripe's allocation."""
    from celerp.services.payments import receive_refund
    from test_split_payment_import import _unmatched
    co = stripe_company
    await _two_open_invoices(co)
    await _deliver(co, "A")
    refund = {**_delivery(co, "A"), "refund_id": "re_held", "cycle": 1, "transition": "applied",
              "amount_minor": 20000, "currency": "usd", "occurred_at": "2026-03-06T10:00:00+00:00",
              "stripe_invoice": "in_a"}
    assert await receive_refund(refund) is True
    await _deliver(co, "B")
    assert await _held(co) == {"in_a": 0.0, "in_b": 300.0}
    assert [float((await doc_of(co, i))["amount_outstanding"]) for i in ("in_a", "in_b")] == [600.0, 0.0]
    assert [r["refund_id"] for r in (await _unmatched(co))["refunds"] if not r.get("applied_document_id")] == ["re_held"]
    await _rebuilds_as_stored(co)


async def test_a_failure_taking_a_share_off_is_raised(stripe_company, monkeypatch):
    """A failure taking off the share Stripe detached that is not a refusal (5xx) is raised so the
    delivery is sent again, with nothing written."""
    import celerp_docs.routes_payments as routes_payments
    from fastapi import HTTPException

    from celerp.services.payments import receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    await _deliver(co, "A")

    async def fail(*args, **kwargs):
        raise HTTPException(503, "unavailable")
    monkeypatch.setattr(routes_payments, "record_stripe_detach", fail)
    with pytest.raises(HTTPException):
        await receive_payment(_delivery(co, "B"))
    assert await _held(co) == {"in_a": 600.0, "in_b": 300.0}
    await invariants(co, 1000.0)
    await _rebuilds_as_stored(co)


def _stripe_invoice(invoice: str, applied: int) -> dict:
    """Stripe's invoice *invoice* as an event carries it, with *applied* of pi_split on it."""
    total = {"in_a": 60000, "in_b": 30000}[invoice]
    return {"id": invoice, "object": "invoice", "status": "paid" if applied >= total else "open",
            "amount_paid": applied, "total": total, "currency": "usd",
            "payments": {"object": "list", "has_more": False, "data": [
                {"status": "paid", "amount_paid": applied,
                 "payment": {"type": "payment_intent", "payment_intent": "pi_split"}}] if applied else []}}


async def test_the_invoice_stripe_takes_the_payment_off_is_asked_about_until_the_change_arrives(stripe_company):
    """Stripe detaches pi_split from in_a and sends an event for in_a alone: in_a, open with
    nothing paid, is asked about (the relay delivers B through it), and once B arrives it
    holds nothing of the payment and is not asked about again. An invoice holding what
    Stripe applies to it is not asked about."""
    from celerp_docs.doc_service import stripe_invoice_adoption
    co = stripe_company
    await _two_open_invoices(co)
    await _deliver(co, "A")
    assert await stripe_invoice_adoption(co.cid, _stripe_invoice("in_a", 60000)) is None
    asked = await stripe_invoice_adoption(co.cid, _stripe_invoice("in_a", 0))
    assert asked is not None and asked[0] == "doc:stripe:invoice:in_a", asked
    assert await stripe_invoice_adoption(co.cid, _stripe_invoice("in_a", 40000)) is not None
    first_page = _stripe_invoice("in_a", 0)
    first_page["payments"]["has_more"] = True                 # the rest is never inferred
    assert await stripe_invoice_adoption(co.cid, first_page) is not None
    await _deliver(co, "B")
    assert await stripe_invoice_adoption(co.cid, _stripe_invoice("in_a", 0)) is None
    assert await stripe_invoice_adoption(co.cid, _stripe_invoice("in_b", 30000)) is None


@pytest.mark.parametrize("scenario,off", [("split", "none"), ("whole", "whole on the balance")])
async def test_a_payment_stripe_applies_again_is_asked_about_past_its_deleted_entry(stripe_company, scenario, off):
    """Stripe applies pi_split to in_a, takes it off and applies it again (A to unallocated
    to A): the entry in_a kept of the first application is deleted, so it never satisfies the
    current one; in_a is asked about until the payment is on it again, then no longer."""
    from celerp_docs.doc_service import stripe_invoice_adoption
    co = stripe_company
    await _two_open_invoices(co)
    first, again = SCENARIOS[scenario][0], SCENARIOS[scenario][-1]
    await _deliver(co, first)
    await _deliver(co, off)
    assert await _held(co) == {"in_a": 0.0, "in_b": 0.0}
    asked = await stripe_invoice_adoption(co.cid, _stripe_invoice("in_a", 60000))
    assert asked is not None and asked[0] == "doc:stripe:invoice:in_a", asked
    await _deliver(co, again)
    assert await stripe_invoice_adoption(co.cid, _stripe_invoice("in_a", 60000)) is None


async def test_a_payment_held_whole_at_an_earlier_amount_is_asked_about(stripe_company):
    """pi_split paid in_a whole (60000); Stripe now applies 40000 of it to in_a: the entry
    holding 600.00 is an earlier allocation, not the current one."""
    from celerp_docs.doc_service import stripe_invoice_adoption
    co = stripe_company
    await _two_open_invoices(co)
    await _deliver(co, "whole")
    assert await stripe_invoice_adoption(co.cid, _stripe_invoice("in_a", 60000)) is None
    assert await stripe_invoice_adoption(co.cid, _stripe_invoice("in_a", 40000)) is not None


async def test_a_manual_payments_free_text_reference_never_holds_a_stripe_payment(stripe_company):
    """A cash payment whose reference reads pi_split pays in_a; Stripe applies pi_split to
    in_a: the free text is not the receipt, so in_a is asked about and the Stripe payment is
    recorded beside it."""
    from celerp_docs.doc_service import stripe_invoice_adoption
    co = stripe_company
    await _two_open_invoices(co)
    resp = await co.api.post("/docs/doc:stripe:invoice:in_a/payment", headers=co.headers, json={
        "amount": 100.0, "method": "cash", "payment_date": "2026-01-05", "bank_account": "1111",
        "reference": "pi_split"})
    assert resp.status_code == 200, resp.text
    asked = await stripe_invoice_adoption(co.cid, _stripe_invoice("in_a", 60000))
    assert asked is not None and asked[0] == "doc:stripe:invoice:in_a", asked


async def test_a_manual_payments_free_text_reference_is_no_part_of_the_receipt(stripe_company):
    """A cash payment of 100.00 whose reference reads pi_split pays a third invoice, in_c;
    Stripe then moves pi_split through every stage. Receipt conservation counts only the
    payment's own entries: every delivery is recorded, the Stripe entries hold Stripe's
    allocation and the cash payment stays as it was."""
    from stripe_connector_support import invoice
    co = stripe_company
    co.relay.add(invoice("in_c", number="EX-C", status="open", amount=20000))
    await _two_open_invoices(co)
    resp = await co.api.post("/docs/doc:stripe:invoice:in_c/payment", headers=co.headers, json={
        "amount": 100.0, "method": "cash", "payment_date": "2026-01-05", "bank_account": "1111",
        "reference": "pi_split"})
    assert resp.status_code == 200, resp.text
    for stage in STAGES:
        await _deliver(co, stage)
        stripe_held = dict.fromkeys(TOTALS, 0.0)
        cash = []
        for inv in (*TOTALS, "in_c"):
            for p in (await doc_of(co, inv)).get("payments") or []:
                if p.get("status") == "deleted":
                    continue
                if p.get("method") == "stripe":
                    stripe_held[inv] = round(stripe_held.get(inv, 0.0) + float(p["amount"]), 2)
                else:
                    cash.append((inv, float(p["amount"])))
        assert stripe_held == {i: _shares(stage).get(i, 0.0) for i in TOTALS}, (stage, stripe_held)
        assert cash == [("in_c", 100.0)], (stage, cash)
        _, kept = await _kept_and_posted(co, co.cid)
        received = _delivery(co, stage)["amount_minor"] / 100
        assert round(sum(stripe_held.values()) + sum(a for _, a in kept) / 100, 2) == received, (stage, kept)


async def test_a_part_a_person_recorded_elsewhere_never_holds_another_invoices_share(stripe_company):
    """pi_split pays in_a 600.00 and in_b 300.00 and keeps 100.00 unmatched; a person records
    that 100.00 on in_c. Stripe takes the payment off both invoices, then applies 600.00 of it
    to in_a again: the person's part was never in_a's share, so in_a is asked about until the
    payment is on it again, and the person's part stays on in_c."""
    from celerp_docs.doc_service import stripe_invoice_adoption
    from stripe_connector_support import invoice
    from test_receipt_lifecycle_oracle import _record
    co = stripe_company
    co.relay.add(invoice("in_c", number="EX-C", status="open", amount=20000))
    await _two_open_invoices(co)
    await _deliver(co, "A")
    await _record(co, co.headers, "pi_split:balance", "doc:stripe:invoice:in_c")
    await _deliver(co, "none")
    asked = await stripe_invoice_adoption(co.cid, _stripe_invoice("in_a", 60000))
    assert asked is not None and asked[0] == "doc:stripe:invoice:in_a", asked
    await _deliver(co, "A again")
    assert await stripe_invoice_adoption(co.cid, _stripe_invoice("in_a", 60000)) is None
    assert [float(p["amount"]) for p in (await doc_of(co, "in_c")).get("payments") or []
            if p.get("status") != "deleted"] == [100.0]


async def test_a_manual_payments_free_text_reference_is_no_allocation_of_a_stripe_payment():
    """allocation_of names a Stripe payment's part only for a Stripe entry: a cash payment
    whose reference reads pi_x is no part of pi_x, so deleting it puts nothing back with
    the unmatched payments and no unmatched payment counts it as recorded."""
    from celerp.services.payments import STRIPE, allocation_of
    assert allocation_of({"method": "cash", "reference": "pi_x", "status": "active"}) is None
    assert allocation_of({"method": "cash", "allocation": "pi_x:in_a", "reference": "pi_x"}) is None
    assert allocation_of({"method": STRIPE, "reference": "pi_x"}) == "pi_x"
    assert allocation_of({"method": STRIPE, "allocation": "pi_x:in_a", "reference": "pi_x"}) == "pi_x:in_a"
