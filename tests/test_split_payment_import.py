# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A Stripe payment split over several invoices, and over the customer's balance, is
imported as Stripe applied it: each invoice takes its own share once, the part left on
the customer's balance stays among the unmatched payments as money received, the fee
posts once, and a refund goes to the invoice its Stripe credit note names."""
from __future__ import annotations

import pytest

from migration_support import real_client, real_engine  # noqa: F401
from stripe_connector_support import (  # noqa: F401  (fixtures)
    doc_of, invoice, ledger_count, stripe_company, stripe_relay, sync, turned_on,
)

pytestmark = pytest.mark.asyncio

PAID = "2026-03-05T10:00:00+00:00"
BOOKS = {"deposit_account": "1111", "timezone": "Asia/Bangkok", "base_currency": "USD", "rate": "1"}


async def _two_open_invoices(co, *, second: bool = True) -> None:
    """Invoices in_a (600.00) and, with *second*, in_b (300.00), imported unpaid."""
    await turned_on(co)
    co.relay.add(invoice("in_a", number="EX-A", status="open", amount=60000))
    if second:
        co.relay.add(invoice("in_b", number="EX-B", status="open", amount=30000))
    assert (await sync(co)).ok


def _split(co, amount_minor: int = 100000, shares=(("in_a", 60000), ("in_b", 30000))) -> dict:
    """The relay's delivery of payment pi_split with Stripe's own allocation."""
    return {"company_id": co.cid, "entity_id": "doc:stripe:invoice:in_a", "reference": "pi_split",
            "amount_minor": amount_minor, "currency": "USD", "paid_at": PAID, "managed": True,
            "context": BOOKS, "shares": [{"invoice": i, "amount_minor": a} for i, a in shares]}


async def _unmatched(co) -> dict:
    r = await co.api.get("/payments/unmatched", headers=co.headers)
    assert r.status_code == 200, r.text
    return r.json()


def _held(doc: dict, reference: str = "pi_split") -> list[float]:
    return [float(p["amount"]) for p in doc.get("payments") or []
            if p.get("reference") == reference and p.get("status") != "deleted"]


async def test_a_payment_over_two_invoices_and_the_balance_records_each_share_once(stripe_company):
    from celerp.services.payments import receive_fees, receive_payment
    co = stripe_company
    await _two_open_invoices(co)

    assert await receive_payment(_split(co)) is True

    a, b = await doc_of(co, "in_a"), await doc_of(co, "in_b")
    assert _held(a) == [600.0] and _held(b) == [300.0]
    assert float(a["amount_outstanding"]) == 0 and float(b["amount_outstanding"]) == 0
    [balance] = (await _unmatched(co))["items"]
    assert balance["reference"] == "pi_split:balance"
    # Conservation: the shares and the balance part are the amount received.
    assert sum(_held(a) + _held(b)) + balance["amount"] == 1000.0

    fee = {"company_id": co.cid, "entity_id": "doc:stripe:invoice:in_a", "reference": "pi_split",
           "occurred_at": PAID, "fees": {"version": 1, "currency": "usd", "transaction_id": "txn_split",
                                         "total_minor": 320, "processor_minor": 320, "platform_minor": 0,
                                         "other_minor": 0}}
    assert await receive_fees(fee) is True
    assert await receive_fees(fee) is True
    from migration_support import count
    fees = await count(co.engine, "projections", "company_id = :c AND entity_id LIKE :e",
                       c=co.cid, e="je:auto:%:online-fees:%")
    assert fees == 1


async def test_delivering_it_again_records_nothing_new(stripe_company):
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    received = await ledger_count(co, "doc.payment.received")
    before = await _unmatched(co)

    assert await receive_payment(_split(co)) is True

    assert await ledger_count(co, "doc.payment.received") == received == 2
    assert await _unmatched(co) == before
    assert _held(await doc_of(co, "in_b")) == [300.0]


async def test_an_invoice_imported_later_takes_its_share_when_the_payment_comes_again(stripe_company):
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _two_open_invoices(co, second=False)
    assert await receive_payment(_split(co, 90000)) is True
    assert _held(await doc_of(co, "in_a")) == [600.0]
    assert (await _unmatched(co))["items"] == []  # in_b's share waits for in_b, never a guess

    co.relay.change("invoice.finalized", invoice("in_b", number="EX-B", status="open", amount=30000))
    assert (await sync(co)).ok
    assert await receive_payment({**_split(co, 90000), "entity_id": "doc:stripe:invoice:in_b"}) is True

    assert _held(await doc_of(co, "in_a")) == [600.0] and _held(await doc_of(co, "in_b")) == [300.0]


async def test_a_share_its_invoice_refuses_stays_unmatched_under_its_own_key(stripe_company):
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    # Stripe applied more to in_b than in_b owes in Celerp: in_b refuses it.
    assert await receive_payment(_split(co, 100000, (("in_a", 60000), ("in_b", 40000)))) is True
    assert _held(await doc_of(co, "in_a")) == [600.0] and _held(await doc_of(co, "in_b")) == []
    assert [(p["reference"], p["amount"]) for p in (await _unmatched(co))["items"]] == [
        ("pi_split:in_b", 400.0)]


async def test_a_fee_of_a_share_kept_unmatched_is_told_not_dropped(stripe_company):
    from celerp.services.payments import receive_fees, receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co, 100000, (("in_a", 70000), ("in_b", 30000)))) is True
    fee = {"company_id": co.cid, "entity_id": "doc:stripe:invoice:in_a", "reference": "pi_split",
           "occurred_at": PAID, "fees": {"version": 1, "currency": "usd", "transaction_id": "txn_kept",
                                         "total_minor": 320, "processor_minor": 320, "platform_minor": 0,
                                         "other_minor": 0}}
    # in_a refused its share, so the fee cannot post: it is acknowledged with a notice to
    # record it by hand, never refused as naming no payment.
    assert await receive_fees(fee) is True


def _refund(co, refund_id: str, invoice_id: str | None) -> dict:
    return {"company_id": co.cid, "entity_id": "doc:stripe:invoice:in_a", "reference": "pi_split",
            "refund_id": refund_id, "transition": "applied", "cycle": 1, "amount_minor": 10000,
            "currency": "USD", "occurred_at": "2026-03-06T10:00:00+00:00", "context": BOOKS,
            "shares": _split(co)["shares"], "stripe_invoice": invoice_id}


async def test_a_refund_goes_to_the_invoice_its_credit_note_names_only(stripe_company):
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True

    assert await receive_refund(_refund(co, "re_b", "in_b")) is True

    assert float((await doc_of(co, "in_b"))["amount_outstanding"]) == 100.0
    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 0
    assert (await _unmatched(co))["refunds"] == []


async def test_a_refund_with_no_credit_note_is_kept_for_a_person(stripe_company):
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True

    assert await receive_refund(_refund(co, "re_open", None)) is True

    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 0
    assert float((await doc_of(co, "in_b"))["amount_outstanding"]) == 0
    assert [r["refund_id"] for r in (await _unmatched(co))["refunds"]] == ["re_open"]


async def _apply(co, refund_id: str, entity_id: str | None):
    if entity_id is None:
        return await co.api.post("/payments/unmatched/refunds/unapply", headers=co.headers,
                                 json={"refund_id": refund_id, "cycle": 1})
    return await co.api.post("/payments/unmatched/refunds/apply", headers=co.headers,
                             json={"refund_id": refund_id, "cycle": 1, "entity_id": entity_id})


async def test_a_kept_refund_tells_the_company_once_with_the_way_to_apply_it(stripe_company):
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True

    assert await receive_refund(_refund(co, "re_open", None)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True

    notes = [n for n in (await co.api.get("/notifications", headers=co.headers)).json()["items"]
             if "pi_split" in n["title"] and "Refund" in n["title"]]
    assert len(notes) == 1 and "Applied to" in notes[0]["body"]
    assert notes[0]["action_url"] == "/settings/payments"


async def test_a_person_applies_a_kept_refund_undoes_it_and_applies_it_elsewhere(stripe_company):
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True

    offered = await co.api.get("/payments/unmatched/refunds/invoices", headers=co.headers,
                               params={"refund_id": "re_open", "cycle": 1})
    assert offered.status_code == 200, offered.text
    assert sorted(i["ref"] for i in offered.json()["items"]) == ["EX-A", "EX-B"]

    assert (await _apply(co, "re_open", "doc:stripe:invoice:in_a")).status_code == 200
    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 100.0
    [kept] = (await _unmatched(co))["refunds"]
    assert kept["applied_document_id"] == "doc:stripe:invoice:in_a" and kept["applied_document_ref"] == "EX-A"

    assert (await _apply(co, "re_open", None)).status_code == 200
    a = await doc_of(co, "in_a")
    assert float(a["amount_outstanding"]) == 0
    assert [r["applied_document_id"] for r in (await _unmatched(co))["refunds"]] == [None]

    assert (await _apply(co, "re_open", "doc:stripe:invoice:in_b")).status_code == 200
    assert float((await doc_of(co, "in_b"))["amount_outstanding"]) == 100.0
    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 0

    # A later delivery of the payment does not apply the refund a second time.
    assert await receive_payment(_split(co)) is True
    assert float((await doc_of(co, "in_b"))["amount_outstanding"]) == 100.0
    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 0


async def test_a_kept_refund_is_refused_on_an_invoice_not_holding_its_payment(stripe_company):
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await turned_on(co)
    for i, number, amount in (("in_a", "EX-A", 60000), ("in_b", "EX-B", 30000), ("in_c", "EX-C", 10000)):
        co.relay.add(invoice(i, number=number, status="open", amount=amount))
    assert (await sync(co)).ok
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True

    r = await _apply(co, "re_open", "doc:stripe:invoice:in_c")
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "not_held"
    assert float((await doc_of(co, "in_c"))["amount_outstanding"]) == 100.0
    assert [r["applied_document_id"] for r in (await _unmatched(co))["refunds"]] == [None]


async def test_a_stripe_reversal_of_an_applied_refund_takes_it_back_and_nothing_waits(stripe_company):
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True
    assert (await _apply(co, "re_open", "doc:stripe:invoice:in_a")).status_code == 200

    assert await receive_refund({**_refund(co, "re_open", None), "transition": "reversed",
                                 "occurred_at": "2026-03-07T10:00:00+00:00"}) is True

    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 0
    assert (await _unmatched(co))["refunds"] == []


async def test_a_stripe_reversal_of_a_waiting_refund_cancels_it(stripe_company):
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True

    assert await receive_refund({**_refund(co, "re_open", None), "transition": "reversed"}) is True

    assert (await _unmatched(co))["refunds"] == []
    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 0
