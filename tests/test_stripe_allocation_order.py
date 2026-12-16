# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""One Stripe history gives one set of books, whatever order its deliveries arrive in.

pi_split pays 600.00 on in_a (tests/fixtures/stripe_queued_refund.json, the relay's own deliveries);
something then follows on in_a's share (a 200.00 refund by Stripe's delivery or applied by a person,
a dispute step, an online fee), and after it Stripe moves, shrinks or detaches the share. The books
end where they end when the move arrives first: each invoice owes its total less the share Stripe
applies to it, plus what was refunded on it; no refund sits on more than the share under it; an
applied refund is booked once or waits for a person, never both, never neither. The expectations are
written from Stripe's allocation, never read from the code under test.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import text

from migration_support import maker, real_client, real_engine  # noqa: F401
from stripe_connector_support import doc_of, invoice, ledger_count, stripe_company, stripe_relay, sync  # noqa: F401  (fixtures)
from test_split_payment_import import _apply, _dispute, _dispute_of, _journal, _split, _two_open_invoices, _unmatched

pytestmark = pytest.mark.asyncio
TOTAL = {"in_a": 600.0, "in_b": 300.0}
_DELIVERIES = json.loads(Path(__file__).with_name("fixtures").joinpath("stripe_queued_refund.json").read_text())
# Stripe's allocation after the move, and where the 200.00 refund ends when the move arrives first:
# on in_a while its share still covers it, otherwise waiting for a person.
MOVES = {"split": ([("in_a", 30000), ("in_b", 30000)], "in_a"),
         "off-in_a": ([("in_b", 30000)], None),
         "in_a-100": ([("in_a", 10000), ("in_b", 30000)], None),
         "detached": ([], None)}


def _refunded(doc: dict) -> float:
    return sum(float(p.get("refunded") or 0) for p in doc.get("payments") or [] if p.get("status") != "deleted")


async def _waiting(co, refund_id: str) -> list[dict]:
    return [r for r in (await _unmatched(co))["refunds"]
            if r.get("refund_id") == refund_id and not r.get("applied_document_id")]


async def _kept_refund_notices(co) -> list[tuple[str, str | None]]:
    """Each notice telling the company a refund waits for a person: its body and the invoice it names."""
    async with maker(co.engine)() as s:
        return sorted(tuple(r) for r in (await s.execute(text(
            "SELECT i18n->>'body', i18n->'params'->>'document' FROM notifications"
            " WHERE company_id = :c AND i18n->>'title' = 'notice.refund_unmatched.title'"),
            {"c": str(co.cid)})).all())


async def _books(co) -> tuple[dict, dict]:
    docs = {k: await doc_of(co, k) for k in TOTAL}
    return ({k: float(d["amount_outstanding"]) for k, d in docs.items()}, {k: _refunded(d) for k, d in docs.items()})


@pytest.mark.parametrize("door", ["stripe", "person"])
@pytest.mark.parametrize("move", list(MOVES))
async def test_a_refunded_share_follows_stripe_when_the_refund_arrived_first(stripe_company, door, move):
    """The refund is booked on in_a first (by Stripe's delivery naming in_a, or by a person applying the
    kept refund there); then Stripe's allocation changes. in_a no longer holds what Stripe took off it,
    in_b holds what Stripe put on it, and the refund stays on in_a only while in_a's share covers it;
    otherwise it goes back to the kept refunds, the company is told, and a person can apply it again."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    (first,), (moved, refund) = _DELIVERIES["None"]
    shares, stays_on = MOVES[move]
    base = {**refund["payload"], "company_id": co.cid, "shares": first["payload"]["shares"],
            "allocation_seq": first["payload"]["allocation_seq"]}   # read from the allocation it is booked under
    assert await receive_payment({**first["payload"], "company_id": co.cid}) is True
    assert await receive_refund({**base, "stripe_invoice": "in_a" if door == "stripe" else None}) is True
    if door == "person":
        await _apply(co, base["refund_id"], "doc:stripe:invoice:in_a")
    assert (await _books(co))[1] == {"in_a": 200.0, "in_b": 0.0}
    notices = await _kept_refund_notices(co)

    new = [{"invoice": i, "amount_minor": a} for i, a in shares]
    assert await receive_payment({**moved["payload"], "company_id": co.cid, "shares": new}) is True
    # The relay sends the refund again with the new allocation (deliver_share rewrites it).
    assert await receive_refund({**base, "shares": new, "allocation_seq": moved["payload"]["allocation_seq"],
                                 "stripe_invoice": "in_a" if door == "stripe" else None}) is True

    out, ref = await _books(co)
    held = {k: a / 100 for k, a in shares}
    assert ref == {"in_a": 200.0 if stays_on else 0.0, "in_b": 0.0}
    assert out == {k: TOTAL[k] - held.get(k, 0.0) + ref[k] for k in TOTAL}
    waiting = await _waiting(co, base["refund_id"])
    assert len(waiting) == (0 if stays_on else 1)
    if stays_on:
        return
    # Told once more that a refund waits, naming the invoice Stripe moved it off, and it can be applied
    # again where the payment still is.
    assert await _kept_refund_notices(co) == sorted([*notices, ("notice.refund_moved.body", "EX-A")])
    if "in_b" in held:
        await _apply(co, base["refund_id"], "doc:stripe:invoice:in_b")
        out, ref = await _books(co)
        assert ref == {"in_a": 0.0, "in_b": 200.0}
        assert out == {"in_a": 600.0 - held.get("in_a", 0.0), "in_b": 200.0}
        assert await _waiting(co, base["refund_id"]) == []


@pytest.mark.parametrize("move", ["off-in_a", "detached"])
async def test_a_reversal_delivered_after_its_share_moved_is_followed_once(stripe_company, move):
    """The refund was booked on in_a by Stripe's delivery, the share moved and the refund went back to
    the kept refunds; Stripe's later reversal of it meets the kept refund and closes its cycle, so
    nothing waits that a person could neither apply nor undo, and it never takes the refund back
    from in_a a second time."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    (first,), (moved, refund) = _DELIVERIES["None"]
    shares, _ = MOVES[move]
    new = [{"invoice": i, "amount_minor": a} for i, a in shares]
    base = {**refund["payload"], "company_id": co.cid, "stripe_invoice": "in_a"}
    assert await receive_payment({**first["payload"], "company_id": co.cid}) is True
    assert await receive_refund({**base, "shares": first["payload"]["shares"]}) is True
    assert await receive_payment({**moved["payload"], "company_id": co.cid, "shares": new}) is True
    assert await receive_refund({**base, "shares": new, "transition": "reversed"}) is True
    out, ref = await _books(co)
    held = {k: a / 100 for k, a in shares}
    assert ref == {"in_a": 0.0, "in_b": 0.0}
    assert out == {k: TOTAL[k] - held.get(k, 0.0) for k in TOTAL}
    assert await _waiting(co, base["refund_id"]) == []


@pytest.mark.parametrize("move", ["off-in_a", "in_a-100", "detached"])
async def test_a_disputed_share_follows_stripe_when_the_dispute_arrived_first(stripe_company, move):
    """pi_split (1000.00 over in_a 600 and in_b 300) is disputed while in_a holds its share, then Stripe
    moves in_a's share. Each invoice owes its total less the share Stripe applies to it, and the dispute
    is recorded on one invoice, the one the move-first order records it on."""
    from celerp.services.payments import receive_dispute, receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    shares = {"off-in_a": [("in_b", 30000)], "in_a-100": [("in_a", 10000), ("in_b", 30000)], "detached": []}[move]
    assert await receive_payment(_split(co)) is True
    assert await receive_dispute(_dispute(co, "funds_withdrawn")) is True
    assert await receive_payment(_split(co, shares=shares)) is True
    docs = {k: await doc_of(co, k) for k in TOTAL}
    held = {k: a / 100 for k, a in shares}
    assert {k: float(d["amount_outstanding"]) for k, d in docs.items()} == {
        k: TOTAL[k] - held.get(k, 0.0) for k in TOTAL}
    recorded = sorted(k for k, d in docs.items() if _dispute_of(d))
    assert recorded == {"off-in_a": ["in_b"], "in_a-100": ["in_a"], "detached": []}[move]
    kept = {p["reference"]: sorted(p["disputes"]) for p in (await _unmatched(co))["items"] if p["disputes"]}
    assert kept == ({"pi_split:balance": ["dp_split"]} if move == "detached" else {})


@pytest.mark.parametrize("settled", ["recorded by a person", "given back by Stripe"])
@pytest.mark.parametrize("order", ["dispute-first", "move-first"])
async def test_a_dispute_on_a_payment_stripe_detached_is_recorded_once_wherever_it_lands(stripe_company, order,
                                                                                           settled):
    """pi_split pays 600.00 on in_a; the customer disputes it (funds withdrawn) and Stripe detaches it from
    every invoice, in either order. While it is unmatched no invoice holds the dispute and the payment
    keeps each later step; then a person records it on in_a, or Stripe gives it back to in_a, with the
    dispute closed lost. Whichever order, the dispute is on in_a's payment once, each step is posted once, and the
    accounts are the same."""
    from celerp.services.payments import receive_dispute, receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    on_a, off = [("in_a", 60000)], []

    def step(state, shares, outcome=None):
        return _dispute(co, state, outcome=outcome, amount_minor=60000, received=60000, shares=shares)

    assert await receive_payment(_split(co, 60000, shares=on_a)) is True
    if order == "dispute-first":
        assert await receive_dispute(step("funds_withdrawn", on_a)) is True
        assert await receive_payment(_split(co, 60000, shares=off)) is True
        steps = []
    else:
        assert await receive_payment(_split(co, 60000, shares=off)) is True
        assert await receive_dispute(step("funds_withdrawn", off)) is True  # kept on the payment
        steps = [step("funds_withdrawn", off)]
    assert await receive_dispute(step("closed", off, "lost")) is True
    steps.append(step("closed", off, "lost"))
    docs = {k: await doc_of(co, k) for k in TOTAL}
    assert [k for k, d in docs.items() if _dispute_of(d)] == []
    assert {k: float(d["amount_outstanding"]) for k, d in docs.items()} == TOTAL
    kept = {p["reference"]: sorted(p["disputes"]) for p in (await _unmatched(co))["items"]}
    assert kept == {"pi_split:balance": ["dp_split"]}
    if settled == "recorded by a person":
        r = await co.api.post("/payments/unmatched/record", headers=co.headers,
                              json={"reference": "pi_split:balance", "entity_id": "doc:stripe:invoice:in_a"})
        assert r.status_code == 200, r.text
    else:
        assert await receive_payment(_split(co, 60000, shares=on_a)) is True
    for _ in range(2):  # the relay delivers each step again: nothing new
        for payload in steps:
            assert await receive_dispute(payload) is True
    assert (await _unmatched(co))["items"] == []
    async with maker(co.engine)() as s:  # no dispute left on the payment for a downgrade to refuse over (j3f5a7c9d1e4)
        assert await s.scalar(text("SELECT count(*) FROM receipt_allocations WHERE disputes IS NOT NULL")) == 0
    docs = {k: await doc_of(co, k) for k in TOTAL}
    assert {k: _dispute_of(d)["steps"] for k, d in docs.items() if _dispute_of(d)} == {
        "in_a": ["funds_withdrawn", "closed"]}
    assert {k: float(d["amount_outstanding"]) for k, d in docs.items()} == {"in_a": 0.0, "in_b": 300.0}
    assert await ledger_count(co, "doc.payment.disputed") == 2
    assert len(await _journal(co, "doc:stripe:invoice:in_a", "dispute")) == 2
    # The bank got 600.00 and gave it up to the dispute, which was lost (Payment dispute losses).
    assert await _nets(co) == {"1120": 300.0, "4100": -900.0, "6945": 600.0}


async def test_a_kept_dispute_given_back_with_part_of_the_payment_leaves_the_part_still_unmatched(stripe_company):
    """pi_split (1,000.00) pays 600.00 on in_a and the rest stays unmatched; the dispute is recorded
    on in_a's share, then Stripe detaches the payment, so the unmatched payment keeps the dispute.
    Stripe then gives 600.00 back to in_a: the dispute goes on in_a once, and the 400.00 still
    unmatched no longer shows it."""
    from celerp.services.payments import receive_dispute, receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    on_a = [("in_a", 60000)]
    assert await receive_payment(_split(co, shares=on_a)) is True
    assert await receive_dispute(_dispute(co, "funds_withdrawn", shares=on_a)) is True
    assert await receive_payment(_split(co, shares=[])) is True
    kept = {p["reference"]: sorted(p["disputes"]) for p in (await _unmatched(co))["items"]}
    assert kept == {"pi_split:balance": ["dp_split"]}
    assert await receive_payment(_split(co, shares=on_a)) is True
    kept = {p["reference"]: sorted(p["disputes"]) for p in (await _unmatched(co))["items"]}
    assert kept == {"pi_split:balance": []}
    docs = {k: await doc_of(co, k) for k in TOTAL}
    assert {k: _dispute_of(d)["steps"] for k, d in docs.items() if _dispute_of(d)} == {"in_a": ["funds_withdrawn"]}


@pytest.mark.parametrize("outcome", ["won", "lost"])
async def test_a_dispute_step_after_the_move_goes_on_where_the_dispute_went(stripe_company, outcome):
    """Funds withdrawn while in_a holds its share, then Stripe moves in_a's share to in_b, then the
    dispute closes: every step is on one payment entry (in_b's, where the move-first order records
    it), each once, and no invoice's balance moves for it."""
    from celerp.services.payments import receive_dispute, receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    moved = [("in_b", 30000)]
    assert await receive_payment(_split(co)) is True
    assert await receive_dispute(_dispute(co, "funds_withdrawn")) is True
    assert await receive_payment(_split(co, shares=moved)) is True
    steps = [("funds_reinstated", None)] if outcome == "won" else []
    for _ in range(2):  # delivered again: nothing new
        for state, decided in [*steps, ("closed", outcome)]:
            assert await receive_dispute(_dispute(co, state, outcome=decided, shares=moved)) is True
    docs = {k: await doc_of(co, k) for k in TOTAL}
    recorded = {k: _dispute_of(d) for k, d in docs.items() if _dispute_of(d)}
    assert list(recorded) == ["in_b"]
    assert recorded["in_b"]["steps"] == ["funds_withdrawn", *[s for s, _ in steps], "closed"]
    assert (recorded["in_b"]["state"], recorded["in_b"]["outcome"]) == ("closed", outcome)
    assert {k: float(d["amount_outstanding"]) for k, d in docs.items()} == {"in_a": 600.0, "in_b": 0.0}
    assert await ledger_count(co, "doc.payment.disputed") == 2 + len(steps)
    posted = [je for k in TOTAL for je in await _journal(co, f"doc:stripe:invoice:{k}", "dispute")]
    assert len(posted) == 2  # withdrawn, then reinstated or lost, each once


async def test_a_share_with_an_online_fee_follows_stripe(stripe_company):
    """An online fee posted for pi_split on in_a, then Stripe moves in_a's share off: in_a owes its
    total again and in_b is paid, and the fee stays posted once, where it was."""
    from celerp.services.payments import receive_fees, receive_payment
    from migration_support import count
    from test_split_payment_import import PAID
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    fee = {"company_id": co.cid, "entity_id": "doc:stripe:invoice:in_a", "reference": "pi_split",
           "occurred_at": PAID, "fees": {"version": 1, "currency": "usd", "transaction_id": "txn_split",
                                         "total_minor": 320, "processor_minor": 320, "platform_minor": 0,
                                         "other_minor": 0}}
    assert await receive_fees(fee) is True
    assert await receive_payment(_split(co, shares=[("in_b", 30000)])) is True
    out, _ = await _books(co)
    assert out == {"in_a": 600.0, "in_b": 0.0}
    assert await count(co.engine, "projections", "company_id = :c AND entity_id LIKE :e",
                       c=co.cid, e="je:auto:%:online-fees:%") == 1



async def _nets(co) -> dict:
    r = await co.api.get("/accounting/trial-balance", headers=co.headers)
    assert r.status_code == 200, r.text
    return {line["code"]: float(line["net"]) for line in r.json()["lines"] if float(line["net"])}


@pytest.mark.parametrize("back", [False, True], ids=["moved", "moved back"])
@pytest.mark.parametrize("order", ["refund-first", "move-first"])
@pytest.mark.parametrize("move", list(MOVES))
async def test_the_books_are_the_same_whichever_order_the_refund_and_the_move_arrive_in(
        stripe_company, move, order, back):
    """Stripe's delivery books re_1 (200.00) on in_a, and Stripe moves in_a's share; the relay sends the
    new allocation twice, and in some histories Stripe then moves the payment back to all 600.00 on in_a.
    Whichever arrives first, the books are the same: each invoice owes its total less its share plus
    what is refunded on it, the bank holds the shares less the refunds booked, the refund is booked on
    in_a while in_a's share covers it and otherwise waits under in_a for a person."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    (first,), (moved, refund) = _DELIVERIES["None"]
    shares, stays_on = MOVES[move]
    new = [{"invoice": i, "amount_minor": a} for i, a in shares]
    move_it = [(receive_payment, {**moved["payload"], "company_id": co.cid, "shares": new})] * 2
    if back:  # a later allocation of Stripe's, so a newer version than the move's
        move_it.append((receive_payment, {**first["payload"], "company_id": co.cid,
                                          "allocation_seq": moved["payload"]["allocation_seq"] + 1}))
        shares, stays_on = [("in_a", 60000)], "in_a"
    assert await receive_payment({**first["payload"], "company_id": co.cid}) is True

    def book(payment: dict) -> tuple:
        """The refund as the relay sends it while *payment* carries the newest allocation."""
        return (receive_refund, {**refund["payload"], "company_id": co.cid, "stripe_invoice": "in_a",
                                 "shares": payment["shares"], "allocation_seq": payment["allocation_seq"]})
    # Sent first, the refund is sent again with each newer allocation (deliver_share rewrites it).
    last = book(move_it[-1][1])
    for receive, payload in [book(first["payload"]), *move_it, last] if order == "refund-first" else [*move_it, last]:
        assert await receive(payload) is True
    held = {k: a / 100 for k, a in shares}
    refunded = {"in_a": 200.0 if stays_on else 0.0, "in_b": 0.0}
    owed = {k: TOTAL[k] - held.get(k, 0.0) + refunded[k] for k in TOTAL}
    assert await _books(co) == (owed, refunded)
    assert [(r["transition"], r["document_id"]) for r in await _waiting(co, "re_1")] == (
        [] if stays_on else [("applied", "doc:stripe:invoice:in_a")])
    bank = sum(held.values()) - sum(refunded.values())
    assert await _nets(co) == {k: v for k, v in {"1111": bank, "1120": sum(owed.values()), "4100": -900.0}.items() if v}


async def test_an_invoice_whose_period_is_locked_keeps_the_share_until_the_move_comes_again(stripe_company):
    """A period lock over the day is the refusal a person can clear: Stripe moves in_a's share to in_b,
    in_a refuses to let it go, so nothing changes, the company is told which invoice and why, and the
    delivery is answered False so the relay sends it again. Once the lock is lifted the move lands."""
    from celerp.services.payments import receive_payment
    from test_split_payment_import import _period_lock
    co = stripe_company
    await _two_open_invoices(co)
    (first,), (moved, _refund) = _DELIVERIES["None"]
    move = {**moved["payload"], "company_id": co.cid, "shares": [{"invoice": "in_b", "amount_minor": 30000}]}
    assert await receive_payment({**first["payload"], "company_id": co.cid}) is True
    await _period_lock(co, "2099-12-31")
    assert await receive_payment(move) is False
    assert (await _books(co))[0] == {"in_a": 0.0, "in_b": 300.0}
    async with maker(co.engine)() as s:
        told = (await s.execute(text(
            "SELECT i18n->'params'->>'document', i18n->'params'->'reason'->>'message_key' FROM notifications"
            " WHERE company_id = :c AND i18n->>'title' = 'notice.payment_share_not_moved.title'"),
            {"c": str(co.cid)})).all()
    assert [tuple(r) for r in told] == [("EX-A", "error.period_locked")], told
    await _period_lock(co, None)
    assert await receive_payment(move) is True
    assert (await _books(co))[0] == {"in_a": 600.0, "in_b": 0.0}


@pytest.mark.parametrize("move", ["unchanged", "off-in_a", "in_a-100", "detached"])
@pytest.mark.parametrize("order", ["dispute-first", "move-first"])
async def test_a_dispute_of_a_split_payment_is_counted_once_whatever_the_order(stripe_company, order, move):
    """pi_split (1000.00 over in_a 600 and in_b 300) is disputed and Stripe changes its allocation, in either
    order. The dispute is counted exactly once: on one invoice or kept with the payment (also when it arrives
    after Stripe detached the payment), never twice and never nowhere, so money Stripe took always reaches
    the books."""
    from celerp.services.payments import receive_dispute, receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    shares = {"unchanged": [("in_a", 60000), ("in_b", 30000)], "off-in_a": [("in_b", 30000)],
              "in_a-100": [("in_a", 10000), ("in_b", 30000)], "detached": []}[move]
    assert await receive_payment(_split(co)) is True
    if order == "dispute-first":
        assert await receive_dispute(_dispute(co, "funds_withdrawn")) is True
        assert await receive_payment(_split(co, shares=shares)) is True
    else:
        assert await receive_payment(_split(co, shares=shares)) is True
        assert await receive_dispute(_dispute(co, "funds_withdrawn", shares=shares)) is True
    docs = {k: await doc_of(co, k) for k in TOTAL}
    on_invoices = [k for k, d in docs.items() if _dispute_of(d)]
    kept = [p["reference"] for p in (await _unmatched(co))["items"] if "dp_split" in (p.get("disputes") or {})]
    assert len(on_invoices) + len(kept) == 1, (on_invoices, kept)


async def test_a_refusal_without_a_catalog_key_reaches_the_company_in_its_own_words(stripe_company, monkeypatch):
    """Stripe moves in_a's share to in_b and in_a refuses with a reason that names no catalog key: nothing
    changes, the delivery is answered False so the relay sends it again, and the company is told that
    reason as it was given."""
    import celerp_docs.routes_payments as routes_payments
    from fastapi import HTTPException
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    (first,), (moved, _refund) = _DELIVERIES["None"]
    assert await receive_payment({**first["payload"], "company_id": co.cid}) is True

    async def refuse(*_a, **_k):
        raise HTTPException(status_code=409, detail="The invoice is being edited")

    monkeypatch.setattr(routes_payments, "record_stripe_detach", refuse)
    move = {**moved["payload"], "company_id": co.cid, "shares": [{"invoice": "in_b", "amount_minor": 30000}]}
    assert await receive_payment(move) is False
    assert (await _books(co))[0] == {"in_a": 0.0, "in_b": 300.0}
    async with maker(co.engine)() as s:
        told = (await s.execute(text(
            "SELECT i18n->'params'->>'document', i18n->'params'->>'reason' FROM notifications"
            " WHERE company_id = :c AND i18n->>'title' = 'notice.payment_share_not_moved.title'"),
            {"c": str(co.cid)})).all()
    assert [tuple(r) for r in told] == [("EX-A", "The invoice is being edited")], told


async def test_a_share_its_invoice_still_holds_a_dispute_on_is_never_booked_twice(stripe_company, monkeypatch):
    """pi_split's share on in_a holds a dispute and Stripe moves the share to in_b. Should the dispute
    not come off in_a first, in_a cannot let the share go, so the delivery fails with nothing written
    rather than book the share on in_b while in_a still holds it."""
    import celerp.services.payments as payments
    from celerp.services.payments import receive_dispute, receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    on_a = [("in_a", 60000)]
    assert await receive_payment(_split(co, 60000, shares=on_a)) is True
    assert await receive_dispute(_dispute(co, "funds_withdrawn", amount_minor=60000, received=60000,
                                          shares=on_a)) is True

    async def keeps_it(*_a, **_k):
        return []

    monkeypatch.setattr(payments, "_take_off_disputes", keeps_it)
    with pytest.raises(RuntimeError, match="still holds what followed on share"):
        await receive_payment(_split(co, 60000, shares=[("in_b", 60000)]))
    docs = {k: await doc_of(co, k) for k in TOTAL}
    assert {k: float(d["amount_outstanding"]) for k, d in docs.items()} == {"in_a": 0.0, "in_b": 300.0}
    assert [k for k, d in docs.items() if _dispute_of(d)] == ["in_a"]


async def test_disputes_with_no_holder_are_kept_on_the_payment(stripe_company):
    """Disputes moved off a share when neither an invoice nor a part kept unmatched holds the
    payment are never dropped: the payment keeps them until a part of it is held."""
    import uuid

    from celerp.models.payment_closure import ReceiptAllocation
    from celerp.services.payments import _put_disputes

    co = stripe_company
    async with maker(co.engine)() as s:
        await _put_disputes(s, uuid.UUID(co.cid), "pi_nowhere", None, "in_a", [],
                            [("dp_1", {"status": "needs_response"})])
        await s.commit()
        kept = await s.get(ReceiptAllocation, "pi_nowhere")
        assert kept.disputes == {"dp_1": {"status": "needs_response"}}


@pytest.mark.parametrize("history,newest", [
    ([(1, "off"), (0, "split")], "off"),                       # the older one's lease ran out: it lands last
    ([(0, "split"), (1, "off"), (0, "split")], "off"),         # the older one retried
    ([(0, "split"), (1, "off"), (2, "split")], "split"),       # Stripe returned to the first allocation
    ([(0, "split"), (1, "off"), (2, "split"), (1, "off")], "split"),
    ([(0, "split"), (1, "off"), (1, "off")], "off"),           # the newest retried
], ids=["stale-late", "lease-retry", "return", "stale-after-return", "newest-retried"])
async def test_an_older_allocation_delivered_late_never_overwrites_a_newer_one(stripe_company, history, newest):
    """The relay numbers each allocation of pi_split in the order it read them from Stripe
    (allocation_seq). One delivered after a newer one changes nothing; the same one again
    changes nothing; a return to an earlier allocation is a newer number and applies. What
    is posted plus what is kept unmatched stays the 1000.00 received."""
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    shares = {"split": (("in_a", 60000), ("in_b", 30000)), "off": (("in_b", 30000),)}
    for seq, allocation in history:
        assert await receive_payment({**_split(co, shares=shares[allocation]), "allocation_seq": seq}) is True
    held = dict(shares[newest])
    for invoice_id, total in (("in_a", 600.0), ("in_b", 300.0)):
        assert float((await doc_of(co, invoice_id))["amount_outstanding"]) == total - held.get(invoice_id, 0) / 100
    kept = sum(float(p["amount"]) for p in (await _unmatched(co))["items"] if p["reference"].startswith("pi_split"))
    assert kept == 1000.0 - sum(held.values()) / 100
