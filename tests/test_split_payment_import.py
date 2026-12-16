# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A Stripe payment split over several invoices, and over the customer's balance, is
imported as Stripe applied it: each invoice takes its own share once, the part left on
the customer's balance stays among the unmatched payments as money received, the fee
posts once, and a refund goes to the invoice its Stripe credit note names."""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from company_backup_support import _data_dir  # noqa: F401  (fixture)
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


def _held(doc: dict, part: str = "pi_split:in_") -> list[float]:
    """The payment pi_split's postings on *doc* whose part (allocation_of) starts with *part*:
    by default the invoice shares, each posted under the payment's own reference."""
    from celerp.services.payments import allocation_of
    return [float(p["amount"]) for p in doc.get("payments") or []
            if p.get("reference") == "pi_split" and (allocation_of(p) or "").startswith(part)
            and p.get("status") != "deleted"]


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
    assert sum(_held(a) + _held(b)) + float(balance["amount"]) == 1000.0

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
    # in_b's share is kept until in_b exists, never only acknowledged and never a guess
    assert [(p["reference"], float(p["amount"])) for p in (await _unmatched(co))["items"]] == [("pi_split:in_b", 300.0)]

    co.relay.change("invoice.finalized", invoice("in_b", number="EX-B", status="open", amount=30000))
    assert (await sync(co)).ok
    assert await receive_payment({**_split(co, 90000), "entity_id": "doc:stripe:invoice:in_b"}) is True

    assert _held(await doc_of(co, "in_a")) == [600.0] and _held(await doc_of(co, "in_b")) == [300.0]
    assert (await _unmatched(co))["items"] == []


async def test_a_share_its_invoice_refuses_stays_unmatched_under_its_own_key(stripe_company):
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    # Stripe applied more to in_b than in_b owes in Celerp: in_b refuses it.
    assert await receive_payment(_split(co, 100000, (("in_a", 60000), ("in_b", 40000)))) is True
    assert _held(await doc_of(co, "in_a")) == [600.0] and _held(await doc_of(co, "in_b")) == []
    assert [(p["reference"], float(p["amount"])) for p in (await _unmatched(co))["items"]] == [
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


async def test_a_kept_refund_made_after_its_payment_was_released_is_refused_as_released(stripe_company):
    """A refund kept for a person, made after Stripe released its payment, cannot be applied to
    an invoice the payment pays: the person reads the released reason, and nothing is booked."""
    from celerp.services.payments import receive_payment, receive_refund, receive_release
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_release({**_split(co), "released_at": "2026-03-05T11:00:00+00:00"}) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True

    r = await _apply(co, "re_open", "doc:stripe:invoice:in_a")
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["reason"] == "released", r.text
    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 0
    assert [x["refund_id"] for x in (await _unmatched(co))["refunds"]] == ["re_open"]


@pytest.mark.parametrize("cycle", [0, 2**31, -1])
@pytest.mark.parametrize("method,path", [
    ("get", "/payments/unmatched/refunds/invoices"), ("post", "/payments/unmatched/refunds/apply"),
    ("post", "/payments/unmatched/refunds/unapply")])
async def test_a_kept_refund_cycle_no_refund_can_have_is_refused_naming_it(stripe_company, method, path, cycle):
    co = stripe_company
    named = {"refund_id": "re_open", "cycle": cycle, "entity_id": "doc:stripe:invoice:in_a"}
    r = await (co.api.get(path, headers=co.headers, params=named) if method == "get"
               else co.api.post(path, headers=co.headers, json=named))
    assert r.status_code == 422, r.text
    assert "cycle" in r.text


@pytest.mark.parametrize("field,value", [("cycle", 2**31), ("amount_minor", 2**63)])
async def test_a_delivered_refund_number_no_refund_can_have_names_no_refund(stripe_company, field, value):
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True

    assert await receive_refund({**_refund(co, "re_open", None), field: value}) is False
    assert (await _unmatched(co))["refunds"] == []


async def test_undoing_a_kept_refund_naming_an_invoice_is_refused_naming_it(stripe_company):
    """Undo takes the refund back from the invoice it was applied to: a body naming an invoice
    is refused by name, never read as undoing it there."""
    co = stripe_company
    r = await co.api.post("/payments/unmatched/refunds/unapply", headers=co.headers,
                          json={"refund_id": "re_open", "cycle": 1, "entity_id": "doc:stripe:invoice:in_b"})
    assert r.status_code == 422, r.text
    assert "entity_id" in r.text


async def test_the_largest_kept_refund_cycle_is_looked_up_not_refused_as_input(stripe_company):
    co = stripe_company
    r = await co.api.post("/payments/unmatched/refunds/unapply", headers=co.headers,
                          json={"refund_id": "re_open", "cycle": 2**31 - 1})
    assert r.status_code == 409, r.text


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


async def test_a_person_applies_a_kept_refund_from_settings_payments_and_undoes_it_there(stripe_company):
    """The applied-to cell applies the kept refund to the invoice chosen and the row's undo
    takes it back, each answering with the row as it now stands."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True

    r = await co.ui.patch("/settings/payments/unmatched-refunds/re_open/1/invoice",
                          data={"value": "doc:stripe:invoice:in_a"})
    assert r.status_code == 200 and "EX-A" in r.text, r.text
    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 100.0

    r = await co.ui.post("/settings/payments/unmatched-refunds/re_open/1/undo")
    assert r.status_code == 200 and "cell-error" not in r.text, r.text
    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 0
    assert [k["applied_document_id"] for k in (await _unmatched(co))["refunds"]] == [None]


async def test_a_refund_applied_to_an_invoice_that_cannot_take_it_keeps_the_editor_open_with_the_reason(
        stripe_company):
    """Refused, the applied-to cell stays the editor with the invoices still offered, the
    choice refused and the reason beside it, and nothing is applied."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True

    r = await co.ui.patch("/settings/payments/unmatched-refunds/re_open/1/invoice",
                          data={"value": "doc:stripe:invoice:in_none"})
    assert r.status_code == 200, r.text
    assert '<p class="cell-error">This invoice no longer exists.</p>' in r.text, r.text
    assert "EX-A" in r.text and "EX-B" in r.text, r.text
    assert "/settings/payments/unmatched-refunds/re_open/1/invoice" in r.text, r.text
    assert [k["applied_document_id"] for k in (await _unmatched(co))["refunds"]] == [None]


async def test_a_person_sets_the_day_an_unmatched_payment_was_paid_from_settings_payments_and_clears_it(
        stripe_company):
    """The paid-on cell saves the day a person enters for a payment kept with no time it was
    paid, and saving it empty clears it, each answering with the row as it now stands."""
    from celerp.services.payments import receive_payment
    co = stripe_company
    await turned_on(co)
    assert await receive_payment({"company_id": co.cid, "entity_id": "doc:deleted", "reference": "pi_undated",
                                  "amount_minor": 50000, "currency": "USD", "paid_at": None, "managed": True,
                                  "context": BOOKS}) is True

    r = await co.ui.patch("/settings/payments/unmatched/pi_undated/paid-on", data={"value": "2026-03-04"})
    assert r.status_code == 200 and "2026-03-04" in r.text and "cell-error" not in r.text, r.text
    (item,) = (await _unmatched(co))["items"]
    assert (item["paid_on"], item["paid_on_set_by_person"]) == ("2026-03-04", True)

    r = await co.ui.patch("/settings/payments/unmatched/pi_undated/paid-on", data={"value": ""})
    assert r.status_code == 200 and "cell-error" not in r.text, r.text
    (item,) = (await _unmatched(co))["items"]
    assert (item["paid_on"], item["action"]) == (None, "set_paid_date")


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


@pytest.mark.parametrize("amount, given", [(60000, (300.0, 300.0)), (40000, (300.0, 100.0))],
                         ids=["whole 600", "400 of 600"])
async def test_a_refund_larger_than_each_invoice_share_is_applied_across_the_invoices_holding_it(
        stripe_company, amount, given):
    """Stripe refunds a payment split 300/300 over in_a and in_b by more than either share, with no
    credit note: the invoice the person applies it to gives back its share first and the other
    invoice holding the payment the rest, never past what each was paid; the undo and Stripe's
    reversal take back every piece, and the payment's shares still sum to the receipt."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    shares = (("in_a", 30000), ("in_b", 30000))
    assert await receive_payment(_split(co, 60000, shares)) is True
    kept = {**_refund(co, "re_full", None), "amount_minor": amount, "shares": _split(co, 60000, shares)["shares"]}
    assert await receive_refund(kept) is True

    async def refunded() -> tuple[float, float]:
        b, a = await doc_of(co, "in_b"), await doc_of(co, "in_a")
        assert sum(_held(a)) + sum(_held(b)) == 600.0
        return sum(_refunded(b).values()), sum(_refunded(a).values())

    applied = await _apply(co, "re_full", "doc:stripe:invoice:in_b")
    assert applied.status_code == 200, applied.text
    assert await refunded() == given
    [row] = (await _unmatched(co))["refunds"]
    assert row["applied_document_id"] == "doc:stripe:invoice:in_b"

    assert (await _apply(co, "re_full", None)).status_code == 200
    assert await refunded() == (0, 0)

    assert (await _apply(co, "re_full", "doc:stripe:invoice:in_a")).status_code == 200
    assert await refunded() == given[::-1]
    assert await receive_payment(_split(co, 60000, shares)) is True  # delivered again: booked once
    assert await refunded() == given[::-1]

    assert await receive_refund({**kept, "transition": "reversed", "occurred_at": "2026-03-07T10:00:00+00:00"}) is True
    assert await refunded() == (0, 0)
    assert (await _unmatched(co))["refunds"] == []


async def test_a_refund_larger_than_the_invoices_holding_its_payment_names_the_way_to_book_the_rest(stripe_company):
    """Stripe refunds 400 of a payment of 600 that put 300 on in_a and left 300 on the customer's
    balance: no invoice can take it all, so the person is told to record the rest of the payment
    on an invoice first, and nothing is booked."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    shares = (("in_a", 30000),)
    assert await receive_payment(_split(co, 60000, shares)) is True
    assert await receive_refund({**_refund(co, "re_over", None), "amount_minor": 40000,
                                 "shares": _split(co, 60000, shares)["shares"]}) is True

    refused = await _apply(co, "re_over", "doc:stripe:invoice:in_a")
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["message_key"] == "pay.unmatched_refund_short"
    assert sum(_refunded(await doc_of(co, "in_a")).values()) == 0
    assert [(r["refund_id"], r["applied_document_id"]) for r in (await _unmatched(co))["refunds"]] == [("re_over", None)]


async def test_stripe_moving_off_a_share_an_application_gave_back_from_undoes_the_whole_application(stripe_company):
    """A refund of 400 a person applied to in_b gave 100 back from in_a's share too. Stripe then
    moves in_a's share to the customer's balance: the whole application is taken back, from
    both invoices, before the share leaves, and the refund waits for a person again."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    shares = (("in_a", 30000), ("in_b", 30000))
    assert await receive_payment(_split(co, 60000, shares)) is True
    kept = {**_refund(co, "re_part", None), "amount_minor": 40000, "shares": _split(co, 60000, shares)["shares"]}
    assert await receive_refund(kept) is True
    assert (await _apply(co, "re_part", "doc:stripe:invoice:in_b")).status_code == 200
    assert sum(_refunded(await doc_of(co, "in_a")).values()) == 100.0

    assert await receive_payment(_split(co, 60000, (("in_b", 30000),))) is True

    a, b = await doc_of(co, "in_a"), await doc_of(co, "in_b")
    assert sum(_held(a)) == 0 and sum(_refunded(a).values()) == 0
    assert sum(_held(b)) == 300.0 and sum(_refunded(b).values()) == 0
    assert [(r["refund_id"], r["applied_document_id"]) for r in (await _unmatched(co))["refunds"]] == [("re_part", None)]


async def test_a_stripe_reversal_of_a_waiting_refund_cancels_it(stripe_company):
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True

    assert await receive_refund({**_refund(co, "re_open", None), "transition": "reversed"}) is True

    assert (await _unmatched(co))["refunds"] == []
    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 0


def _reversal(co, refund_id: str = "re_open") -> dict:
    return {**_refund(co, refund_id, None), "transition": "reversed", "occurred_at": "2026-03-07T10:00:00+00:00"}


@pytest.mark.parametrize("applied_first", [True, False])
async def test_a_refund_stripe_reversed_stays_reversed_when_its_refund_comes_again(stripe_company, applied_first):
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True
    if applied_first:
        assert (await _apply(co, "re_open", "doc:stripe:invoice:in_a")).status_code == 200
    assert await receive_refund(_reversal(co)) is True

    # Cloud delivers the refund again after its reversal (an acknowledgement was lost).
    assert await receive_refund(_refund(co, "re_open", None)) is True
    assert (await _unmatched(co))["refunds"] == []
    assert await receive_refund(_reversal(co)) is True

    assert (await _unmatched(co))["refunds"] == []
    r = await _apply(co, "re_open", "doc:stripe:invoice:in_a")
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "gone"
    assert [float((await doc_of(co, i))["amount_outstanding"]) for i in ("in_a", "in_b")] == [0, 0]


async def _period_lock(co, day: str | None) -> None:
    r = await co.api.post("/accounting/period-lock", headers=co.headers, json={"lock_date": day})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("then", ["delivered_again", "person_unapplies", "person_applies_elsewhere"])
async def test_a_reversal_the_invoice_refuses_waits_unacknowledged_and_blocks_giving_it_back_again(stripe_company, then):
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True
    assert (await _apply(co, "re_open", "doc:stripe:invoice:in_a")).status_code == 200

    # A period lock over the reversal day refuses the take-back: Cloud must deliver it again.
    await _period_lock(co, "2099-12-31")
    assert await receive_refund(_reversal(co)) is False
    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 100.0
    assert sorted(r["transition"] for r in (await _unmatched(co))["refunds"]) == ["applied", "reversed"]
    await _period_lock(co, None)

    if then == "delivered_again":
        assert await receive_refund(_reversal(co)) is True
    elif then == "person_unapplies":
        assert (await _apply(co, "re_open", None)).status_code == 200
        assert await receive_refund(_reversal(co)) is True  # already followed
    else:
        r = await _apply(co, "re_open", "doc:stripe:invoice:in_b")
        assert r.status_code == 409 and r.json()["detail"]["reason"] == "reversed", r.text
        assert (await _apply(co, "re_open", None)).status_code == 200

    # Stripe's net for the refund is nil: nothing given back anywhere, the cycle closed for good.
    assert [float((await doc_of(co, i))["amount_outstanding"]) for i in ("in_a", "in_b")] == [0, 0]
    assert (await _unmatched(co))["refunds"] == []
    r = await _apply(co, "re_open", "doc:stripe:invoice:in_b")
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "gone", r.text


async def _released_with_kept_refund_on_in_a(co) -> None:
    """Payment pi_split split over in_a and in_b, its kept refund re_open applied by a person
    to in_a, then released from Stripe: no later Stripe change is recorded on it."""
    from celerp.services.payments import receive_payment, receive_refund, receive_release
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True
    assert (await _apply(co, "re_open", "doc:stripe:invoice:in_a")).status_code == 200
    assert await receive_release({**_split(co), "released_at": "2026-03-06T10:00:00+00:00"}) is True


async def _pay_in_a_by_hand(co, amount: float) -> None:
    r = await co.api.post("/docs/doc:stripe:invoice:in_a/payment", headers=co.headers, json={
        "amount": amount, "payment_date": "2026-03-08", "bank_account": "1111"})
    assert r.status_code == 200, r.text


async def test_a_reversal_after_the_payment_was_released_names_recording_it_by_hand_and_clears(stripe_company):
    from celerp.services.payments import receive_refund
    co = stripe_company
    await _released_with_kept_refund_on_in_a(co)

    # Stripe's reversal came after the release, so in_a can never take the refund back: acknowledged,
    # nothing waits, and the company is told the step that works.
    assert await receive_refund(_reversal(co)) is True
    assert (await _unmatched(co))["refunds"] == []
    # Delivered again (an acknowledgement was lost): acknowledged, told once, nothing changes twice.
    assert await receive_refund(_reversal(co)) is True
    notes = [n for n in (await co.api.get("/notifications", headers=co.headers)).json()["items"]
             if "pi_split" in n["title"] and "EX-A" in n["title"]]
    assert len(notes) == 1 and "record a payment on the invoice" in notes[0]["body"], notes
    assert notes[0]["action_url"] == "/docs/doc:stripe:invoice:in_a"
    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 100.0

    # The named step: the customer kept the money, so the person records it on the invoice.
    await _pay_in_a_by_hand(co, 100)
    assert [float((await doc_of(co, i))["amount_outstanding"]) for i in ("in_a", "in_b")] == [0, 0]
    assert (await _unmatched(co))["refunds"] == []


async def test_undoing_a_kept_refund_after_the_payment_was_released_names_recording_it_by_hand(stripe_company):
    co = stripe_company
    await _released_with_kept_refund_on_in_a(co)

    r = await _apply(co, "re_open", None)
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "released", r.text
    assert "record a payment on it" in r.json()["detail"]["message"]
    r = await _apply(co, "re_open", "doc:stripe:invoice:in_b")
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "released", r.text

    # The named step works: the invoice takes a payment recorded by hand.
    await _pay_in_a_by_hand(co, 100)
    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 0


@pytest.mark.parametrize("locked", [True, False])
async def test_a_reversal_of_a_delivered_refund_the_invoice_refuses_is_delivered_again(stripe_company, locked):
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_b", "in_b")) is True
    reversal = {**_refund(co, "re_b", "in_b"), "transition": "reversed", "occurred_at": "2026-03-07T10:00:00+00:00"}

    if locked:
        await _period_lock(co, "2099-12-31")
        assert await receive_refund(reversal) is False
        assert float((await doc_of(co, "in_b"))["amount_outstanding"]) == 100.0
        assert [(r["refund_id"], r["transition"]) for r in (await _unmatched(co))["refunds"]] == [("re_b", "reversed")]
        await _period_lock(co, None)
    assert await receive_refund(reversal) is True

    assert float((await doc_of(co, "in_b"))["amount_outstanding"]) == 0
    assert (await _unmatched(co))["refunds"] == []


async def test_a_reversal_that_arrives_before_its_refund_cancels_it_when_it_comes(stripe_company):
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True

    assert await receive_refund(_reversal(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True

    assert (await _unmatched(co))["refunds"] == []
    notes = [n for n in (await co.api.get("/notifications", headers=co.headers)).json()["items"]
             if "pi_split" in n["title"] and "Refund" in n["title"]]
    assert notes == []
    assert [float((await doc_of(co, i))["amount_outstanding"]) for i in ("in_a", "in_b")] == [0, 0]


async def test_a_reversal_kept_before_its_refund_cancels_the_refund_delivered_naming_an_invoice(stripe_company):
    """Stripe's reversal arrives naming no invoice before its refund, which then arrives naming
    in_a: the two meet, so nothing is given back on in_a and nothing waits."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True

    assert await receive_refund(_reversal(co)) is True
    assert await receive_refund(_refund(co, "re_open", "in_a")) is True

    assert (await _unmatched(co))["refunds"] == []
    assert [float((await doc_of(co, i))["amount_outstanding"]) for i in ("in_a", "in_b")] == [0, 0]
    assert await _kept_refund_rows(co) == [("applied", None, True), ("reversed", None, True)]


@pytest.mark.parametrize("person", [True, False])
async def test_a_refund_cycle_stripe_reversed_is_not_booked_by_its_refund_delivered_again_naming_an_invoice(
        stripe_company, person):
    """The kept refund (applied by a person to in_a, or still waiting) and Stripe's reversal of it
    met, which settles the cycle. Its refund delivered again naming in_a books nothing."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True
    if person:
        assert (await _apply(co, "re_open", "doc:stripe:invoice:in_a")).status_code == 200
    assert await receive_refund(_reversal(co)) is True

    assert await receive_refund(_refund(co, "re_open", "in_a")) is True

    assert [float((await doc_of(co, i))["amount_outstanding"]) for i in ("in_a", "in_b")] == [0, 0]
    assert await _kept_refund_rows(co) == [("applied", None, True), ("reversed", None, True)]


async def test_applying_a_kept_refund_again_after_an_undo_is_a_new_entry_every_time(stripe_company):
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True
    for target, outstanding in (("in_a", [100, 0]), (None, [0, 0]), ("in_a", [100, 0]), (None, [0, 0]),
                                ("in_b", [0, 100])):
        assert (await _apply(co, "re_open", target and f"doc:stripe:invoice:{target}")).status_code == 200
        assert [float((await doc_of(co, i))["amount_outstanding"]) for i in ("in_a", "in_b")] == outstanding


def _dispute(co, state: str, *, outcome: str | None = None, amount_minor: int = 100000,
             received: int = 100000, shares=(("in_a", 60000), ("in_b", 30000))) -> dict:
    """A step of dispute dp_split of pi_split as the relay delivers it: Stripe disputes the
    whole payment, so it carries the amount received and Stripe's allocation."""
    return {"company_id": co.cid, "entity_id": "doc:stripe:invoice:in_a", "reference": "pi_split",
            "dispute_id": "dp_split", "state": state, "outcome": outcome, "amount_minor": amount_minor,
            "currency": "usd", "occurred_at": "2026-03-10T10:00:00+00:00", "context": BOOKS,
            "amount_received": received, "shares": [{"invoice": i, "amount_minor": a} for i, a in shares]}


async def _journal(co, doc: str, kind: str, cid=None) -> list[dict]:
    """The posted automatic journal entries of *kind* of the invoice *doc* in the company *cid*
    (the Stripe company when None), each as its lines."""
    from sqlalchemy import text
    from migration_support import maker
    async with maker(co.engine)() as s:
        rows = (await s.execute(text("SELECT state FROM projections WHERE company_id = :c AND entity_id LIKE :j"),
                                {"c": cid or co.cid, "j": f"je:auto:{doc}:{kind}%"})).scalars().all()
    return [je["entries"] for je in rows if je.get("status") == "posted"]


def _dispute_of(doc: dict) -> dict | None:
    return next((p["disputes"]["dp_split"] for p in doc.get("payments") or []
                 if (p.get("disputes") or {}).get("dp_split")), None)


@pytest.mark.parametrize("outcome", ["won", "lost"])
async def test_a_dispute_of_a_split_payment_is_recorded_once_on_the_delivered_share(stripe_company, outcome):
    """Stripe disputes the whole payment: each step is recorded once on the invoice holding the
    delivered share, checked against the whole amount received (more than that share), moving
    money only between the deposit account and Disputed payments; no invoice's balance changes."""
    from celerp.services.payments import receive_dispute, receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    steps = [("created", None), ("funds_withdrawn", None)]
    steps += [("funds_reinstated", None)] if outcome == "won" else []
    steps += [("closed", outcome)]
    for _ in range(2):  # delivered again: nothing new
        for state, decided in steps:
            assert await receive_dispute(_dispute(co, state, outcome=decided)) is True

    a, b = await doc_of(co, "in_a"), await doc_of(co, "in_b")
    assert (_dispute_of(a)["state"], _dispute_of(a)["outcome"]) == ("closed", outcome)
    assert _dispute_of(b) is None
    assert float(a["amount_outstanding"]) == 0 and float(b["amount_outstanding"]) == 0
    assert await ledger_count(co, "doc.payment.disputed") == len(steps)
    posted = await _journal(co, "doc:stripe:invoice:in_a", "dispute")
    assert len(posted) == 2  # withdrawn, then reinstated or lost
    assert all(sum(float(line.get("debit") or 0) for line in je) == 1000.0 for je in posted)


async def test_a_dispute_goes_to_the_first_invoice_holding_a_share_when_the_delivered_one_is_kept(stripe_company):
    from celerp.services.payments import receive_dispute, receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    shares = (("in_a", 70000), ("in_b", 30000))  # in_a refuses its share: kept unmatched
    assert await receive_payment(_split(co, 100000, shares)) is True
    assert await receive_dispute(_dispute(co, "created", shares=shares)) is True
    assert _dispute_of(await doc_of(co, "in_a")) is None
    assert _dispute_of(await doc_of(co, "in_b"))["state"] == "created"


async def test_a_dispute_for_more_than_the_split_payment_received_is_refused_by_name(stripe_company):
    from celerp.services.payments import receive_dispute, receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_dispute(_dispute(co, "created", amount_minor=100001)) is True
    assert _dispute_of(await doc_of(co, "in_a")) is None
    assert await ledger_count(co, "doc.payment.disputed") == 0
    notes = [n for n in (await co.api.get("/notifications", headers=co.headers)).json()["items"]
             if "dp_split" in n["body"]]
    assert len(notes) == 1 and "more than the payment" in notes[0]["body"]


async def test_a_dispute_while_every_share_is_unmatched_is_recorded_once_a_person_records_them(stripe_company):
    """Stripe gave no settlement time, so every share of the payment is kept unmatched when a
    dispute is opened and lost. Each step is told once and kept on the payment (acknowledged):
    once a person dates and records the shares, each step is recorded once on the first invoice
    holding a share, moving the payment to Disputed payments; delivered again, nothing changes."""
    from celerp.services.payments import receive_dispute, receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment({**_split(co), "paid_at": None}) is True
    steps = [("created", None), ("funds_withdrawn", None), ("closed", "lost")]
    for _ in range(2):
        for state, decided in steps:
            assert await receive_dispute(_dispute(co, state, outcome=decided)) is True
    notes = [n for n in (await co.api.get("/notifications", headers=co.headers)).json()["items"]
             if "dp_split" in n["body"]]
    assert len(notes) == len(steps)  # each step told once, never a journal entry to make by hand
    assert all("journal" not in n["body"] and n["action_url"] == "/settings/payments" for n in notes), notes
    for inv in ("in_a", "in_b"):
        r = await co.api.post("/payments/unmatched/paid-date", headers=co.headers,
                              json={"reference": f"pi_split:{inv}", "paid_on": "2026-03-05"})
        assert r.status_code == 200, r.text
        r = await co.api.post("/payments/unmatched/record", headers=co.headers,
                              json={"reference": f"pi_split:{inv}", "entity_id": f"doc:stripe:invoice:{inv}"})
        assert r.status_code == 200, r.text
    for delivered in (False, True):  # recorded with the shares, then delivered again: no change
        if delivered:
            for state, decided in steps:
                assert await receive_dispute(_dispute(co, state, outcome=decided)) is True
        a, b = await doc_of(co, "in_a"), await doc_of(co, "in_b")
        assert (_dispute_of(a)["state"], _dispute_of(a)["outcome"]) == ("closed", "lost")
        assert _dispute_of(b) is None
        assert await ledger_count(co, "doc.payment.disputed") == len(steps)
        posted = await _journal(co, "doc:stripe:invoice:in_a", "dispute")
        assert len(posted) == 2  # withdrawn, then lost
        assert all(sum(float(line.get("debit") or 0) for line in je) == 1000.0 for je in posted)


async def test_a_dispute_of_an_unmatched_whole_payment_is_recorded_once_a_person_records_it(stripe_company):
    """The same for a payment Stripe did not split, kept unmatched because its invoice was not
    here: told once, kept on the payment, recorded on the invoice a person records it on."""
    from celerp.services.payments import receive_dispute, receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    whole = {**_split(co), "entity_id": "doc:stripe:invoice:in_gone", "amount_minor": 60000}
    whole.pop("shares"), whole.pop("amount_received", None)
    assert await receive_payment(whole) is True
    step = {**_dispute(co, "created", amount_minor=60000), "entity_id": "doc:stripe:invoice:in_gone"}
    step.pop("shares"), step.pop("amount_received")
    assert await receive_dispute(step) is True and await receive_dispute(step) is True
    r = await co.api.post("/payments/unmatched/record", headers=co.headers,
                          json={"reference": "pi_split", "entity_id": "doc:stripe:invoice:in_a"})
    assert r.status_code == 200, r.text
    for _ in range(2):  # recorded with the payment, then delivered again: no change
        assert _dispute_of(await doc_of(co, "in_a"))["state"] == "created"
        assert await ledger_count(co, "doc.payment.disputed") == 1
        assert await receive_dispute(step) is True


@pytest.mark.parametrize("undo", ["person", "stripe"])
async def test_a_kept_refund_larger_than_one_part_on_its_invoice_is_given_back_from_each(stripe_company, undo):
    """Invoice in_b holds its own 200.00 share and the 100.00 balance part a person recorded.
    A kept 250.00 refund applied to it is given back from both parts (more than either holds,
    less than the two together), and undone, by the person or by Stripe's reversal, from both."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    delivery = _split(co, 90000, (("in_a", 60000), ("in_b", 20000)))
    assert await receive_payment(delivery) is True
    r = await co.api.post("/payments/unmatched/record", headers=co.headers,
                          json={"reference": "pi_split:balance", "entity_id": "doc:stripe:invoice:in_b"})
    assert r.status_code == 200, r.text
    refund = {**_refund(co, "re_open", None), "amount_minor": 25000, "shares": delivery["shares"]}
    assert await receive_refund(refund) is True

    assert (await _apply(co, "re_open", "doc:stripe:invoice:in_b")).status_code == 200
    b = await doc_of(co, "in_b")
    assert float(b["amount_outstanding"]) == 250.0
    assert sorted(float(p.get("refunded") or 0) for p in b["payments"]) == [50.0, 200.0]

    if undo == "person":
        assert (await _apply(co, "re_open", None)).status_code == 200
    else:
        assert await receive_refund({**refund, "transition": "reversed",
                                     "occurred_at": "2026-03-07T10:00:00+00:00"}) is True
    b = await doc_of(co, "in_b")
    assert float(b["amount_outstanding"]) == 0
    assert [float(p.get("refunded") or 0) for p in b["payments"]] == [0.0, 0.0]


async def test_the_balance_part_recorded_on_an_invoice_posts_a_receipt_not_revenue(stripe_company):
    """What Stripe left on the customer's balance is money received: recorded on an invoice it
    posts the same receipt as a delivered share (deposit account against the receivable),
    never a credit note or a revenue line."""
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co, 90000, (("in_a", 60000), ("in_b", 20000)))) is True
    share = await _journal(co, "doc:stripe:invoice:in_b", "pay:")
    r = await co.api.post("/payments/unmatched/record", headers=co.headers,
                          json={"reference": "pi_split:balance", "entity_id": "doc:stripe:invoice:in_b"})
    assert r.status_code == 200, r.text
    b = await doc_of(co, "in_b")
    assert _held(b) == [200.0] and _held(b, "pi_split:balance") == [100.0]
    assert float(b["amount_outstanding"]) == 0
    receipts = await _journal(co, "doc:stripe:invoice:in_b", "pay:")
    assert len(share) == 1 and len(receipts) == 2

    def accounts(je):
        return {(line["account"], bool(line.get("debit"))) for line in je}
    assert {frozenset(accounts(je)) for je in receipts} == {frozenset(accounts(share[0]))}
    assert await ledger_count(co, "doc.credit_note.created") == 0


# ── Later deliveries find the share where it is held ─────────────────────────
async def _recorded_share_on_a_sharing_invoice(co) -> None:
    """pi_split (1300.00) over in_a 700.00 (in_a owes 600.00 and refuses it), in_b 300.00
    and in_c 300.00 (in_c owes 1400.00); a person records in_a's share on in_c, which then
    holds two shares of the same payment."""
    from celerp.services.payments import receive_payment
    await turned_on(co)
    for i, number, amount in (("in_a", "EX-A", 60000), ("in_b", "EX-B", 30000), ("in_c", "EX-C", 140000)):
        co.relay.add(invoice(i, number=number, status="open", amount=amount))
    assert (await sync(co)).ok
    assert await receive_payment(_split(co, 130000, _SHARES)) is True
    assert [p["reference"] for p in (await _unmatched(co))["items"]] == ["pi_split:in_a"]


_SHARES = (("in_a", 70000), ("in_b", 30000), ("in_c", 30000))


async def _record_share_on_c(co) -> None:
    r = await co.api.post("/payments/unmatched/record", headers=co.headers,
                          json={"reference": "pi_split:in_a", "entity_id": "doc:stripe:invoice:in_c"})
    assert r.status_code == 200, r.text



async def test_a_share_a_person_recorded_on_another_invoice_is_not_asked_about_again(stripe_company):
    """in_c holds its own share of pi_split, as Stripe applies it, and in_a's share a person
    recorded there: Stripe's event for in_c does not ask the relay about pi_split again,
    since the share Stripe applies to in_c is the one in_c holds."""
    from celerp_docs.doc_service import stripe_invoice_adoption
    co = stripe_company
    await _recorded_share_on_a_sharing_invoice(co)
    await _record_share_on_c(co)
    event = {"id": "in_c", "object": "invoice", "status": "open", "amount_paid": 30000, "total": 140000,
             "currency": "usd", "payments": {"object": "list", "has_more": False, "data": [
                 {"status": "paid", "amount_paid": 30000,
                  "payment": {"type": "payment_intent", "payment_intent": "pi_split"}}]}}
    assert await stripe_invoice_adoption(co.cid, event) is None

def _share_refund(co, refund_id: str, invoice_id: str, amount_minor: int) -> dict:
    return {**_refund(co, refund_id, invoice_id), "amount_minor": amount_minor,
            "shares": [{"invoice": i, "amount_minor": a} for i, a in _SHARES]}


def _refunded(doc: dict) -> dict[str, float]:
    """What each share of pi_split on *doc* had given back, by its part (allocation_of)."""
    from celerp.services.payments import allocation_of
    return {allocation_of(p): float(p.get("refunded") or 0) for p in doc.get("payments") or []
            if p.get("reference") == "pi_split" and p.get("status") != "deleted"}


async def test_a_refund_of_a_share_a_person_recorded_elsewhere_goes_to_that_share(stripe_company):
    """Stripe's credit note names in_a, whose share a person recorded on in_c beside in_c's own
    share: the refund comes off the share it names, on in_c, never off in_c's own share and
    never left waiting on in_a."""
    from celerp.services.payments import receive_refund
    co = stripe_company
    await _recorded_share_on_a_sharing_invoice(co)
    await _record_share_on_c(co)

    assert await receive_refund(_share_refund(co, "re_a", "in_a", 40000)) is True
    assert await receive_refund(_share_refund(co, "re_c", "in_c", 10000)) is True

    c = await doc_of(co, "in_c")
    assert _refunded(c) == {"pi_split:in_a": 400.0, "pi_split:in_c": 100.0}
    assert float(c["amount_outstanding"]) == 400 + 100 + 400  # 1400 - 300 - 700 + refunds
    assert (await _unmatched(co))["refunds"] == []


async def test_a_refund_kept_before_its_share_was_recorded_follows_the_share(stripe_company):
    """The refund arrives while in_a's share is still unmatched: it waits, then applies to the
    share once a person records it on in_c."""
    from celerp.services.payments import receive_refund
    co = stripe_company
    await _recorded_share_on_a_sharing_invoice(co)
    assert await receive_refund(_share_refund(co, "re_a", "in_a", 40000)) is True
    assert [k["refund_id"] for k in (await _unmatched(co))["refunds"]] == ["re_a"]

    await _record_share_on_c(co)

    assert _refunded(await doc_of(co, "in_c")) == {"pi_split:in_a": 400.0, "pi_split:in_c": 0.0}
    assert (await _unmatched(co))["refunds"] == []


async def test_deleting_a_share_a_person_recorded_puts_that_share_back_and_nothing_else(stripe_company):
    """in_a's 700.00 share recorded on in_c beside in_c's own share, then deleted from in_c: the
    700.00 is unmatched again under its share, in_c keeps its own share, and the payment's 1300.00
    is all still posted or unmatched."""
    co = stripe_company
    await _recorded_share_on_a_sharing_invoice(co)
    await _record_share_on_c(co)
    c = await doc_of(co, "in_c")
    recorded = next(p for p in c["payments"] if p.get("allocation") == "pi_split:in_a")

    r = await co.api.delete(f"/docs/doc:stripe:invoice:in_c/payments/{recorded['index']}", headers=co.headers)

    assert r.status_code == 200, r.text
    assert [(p["reference"], float(p["amount"])) for p in (await _unmatched(co))["items"]] == [("pi_split:in_a", 700.0)]
    b, c = _held(await doc_of(co, "in_b")), _held(await doc_of(co, "in_c"))
    assert (b, c) == ([300.0], [300.0])
    assert sum(b) + sum(c) + 700 == 1300


async def test_deleting_a_cash_payment_whose_reference_reads_a_recorded_share_puts_nothing_back(stripe_company):
    """in_a's 700.00 share recorded on in_c, then a cash payment on in_c whose free-text
    reference reads that share, deleted: the cash payment is no part of the Stripe payment, so
    the share stays recorded on in_c and nothing goes back with the unmatched payments."""
    co = stripe_company
    await _recorded_share_on_a_sharing_invoice(co)
    await _record_share_on_c(co)
    r = await co.api.post("/docs/doc:stripe:invoice:in_c/payment", headers=co.headers, json={
        "amount": 1.0, "method": "cash", "payment_date": "2026-03-06", "bank_account": "1111",
        "reference": "pi_split:in_a"})
    assert r.status_code == 200, r.text
    cash = next(p for p in (await doc_of(co, "in_c"))["payments"] if p.get("method") == "cash")

    r = await co.api.delete(f"/docs/doc:stripe:invoice:in_c/payments/{cash['index']}", headers=co.headers)

    assert r.status_code == 200, r.text
    assert (await _unmatched(co))["items"] == []
    b, c = _held(await doc_of(co, "in_b")), _held(await doc_of(co, "in_c"))
    assert (b, sorted(c)) == ([300.0], [300.0, 700.0])


async def test_a_ledger_rebuild_gives_back_every_split_payment_record_as_stored(stripe_company):
    """Shares posted on two invoices, one recorded by a person beside another invoice's own share,
    refunds off two shares and the release: replaying the ledger rebuilds every record exactly as
    it was stored, invoices and their journal entries alike."""
    from migration_support import maker
    from sqlalchemy import text
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company
    from celerp.services.payments import receive_refund, receive_release
    co = stripe_company
    await _recorded_share_on_a_sharing_invoice(co)
    await _record_share_on_c(co)
    assert await receive_refund(_share_refund(co, "re_a", "in_a", 40000)) is True
    assert await receive_refund(_share_refund(co, "re_c", "in_c", 10000)) is True
    assert await receive_release({**_split(co, 130000, _SHARES), "released_at": "2026-03-07T10:00:00+00:00"})

    async def stored() -> dict:
        async with maker(co.engine)() as s:
            return {r[0]: r[1] for r in (await s.execute(text(
                "SELECT entity_id, state::text FROM projections WHERE company_id = :c"), {"c": str(co.cid)})).all()}
    before = await stored()
    async with maker(co.engine)() as s:
        await lock_company(s, co.cid)
        await ProjectionEngine.rebuild(s, company_id=co.cid)
        await s.commit()

    assert _refunded(await doc_of(co, "in_c")) == {"pi_split:in_a": 400.0, "pi_split:in_c": 100.0}
    assert await stored() == before


async def test_a_release_marks_every_share_wherever_it_is_held(stripe_company):
    """Stripe disconnected: each share of the split payment is no longer linked to it, on the
    invoice it was delivered for and on the one a person recorded it on, not only the first."""
    from celerp.services.payments import receive_release
    co = stripe_company
    await _recorded_share_on_a_sharing_invoice(co)
    await _record_share_on_c(co)
    released = {**_split(co, 130000, _SHARES), "released_at": "2026-03-07T10:00:00+00:00"}

    assert await receive_release(released) is True

    marks = {}
    for i in ("in_b", "in_c"):
        for p in (await doc_of(co, i))["payments"]:
            marks[p.get("allocation")] = p.get("stripe_released_at")
    assert set(marks) == {"pi_split:in_a", "pi_split:in_b", "pi_split:in_c"}
    assert all(marks.values()), marks


async def _reset(co, monkeypatch) -> None:
    """Disconnect Stripe and delete the company (an installation Celerp Connect has no closing
    to prepare for)."""
    from migration_support import maker
    from sqlalchemy import text
    from celerp.services import payments
    async def no_closure(_cid):
        return None
    monkeypatch.setattr(payments, "prepare_company_closure", no_closure)
    async with maker(co.engine)() as s:
        await s.execute(text("DELETE FROM connector_configs WHERE company_id = :c"), {"c": str(co.cid)})
        await s.commit()
    r = await co.api.post("/companies/me/reset", json={"company_name": "Stripe Studio"}, headers=co.headers)
    assert r.status_code == 200, r.text


async def _kept_rows(co) -> list[tuple]:
    from migration_support import maker
    from sqlalchemy import text
    async with maker(co.engine)() as s:
        return [tuple(r) for r in (await s.execute(text(
            "SELECT reference, amount_minor, recorded_company FROM unmatched_payments "
            "WHERE reference LIKE 'pi_split%' ORDER BY reference"))).all()]


@pytest.mark.parametrize("recorded", [False, True])
async def test_a_split_payment_delivered_again_after_its_company_is_deleted_keeps_what_it_received(
        stripe_company, monkeypatch, recorded):
    """$900 split: $800 posted on two invoices, $100 kept unmatched (or recorded on an invoice
    by a person). The company is deleted and the payment delivered again: what can still be
    allocated is the $900 received, once, never the $100 kept as well."""
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    delivery = _split(co, 90000, shares=(("in_a", 60000), ("in_b", 20000)))
    assert await receive_payment(delivery) is True
    if recorded:
        r = await co.api.post("/payments/unmatched/record", headers=co.headers,
                              json={"reference": "pi_split:balance", "entity_id": "doc:stripe:invoice:in_b"})
        assert r.status_code == 200, r.text
    assert sum(a for _, a, _ in await _kept_rows(co)) == 10000

    await _reset(co, monkeypatch)
    assert await receive_payment(delivery) is True
    assert await receive_payment(delivery) is True

    assert await _kept_rows(co) == [("pi_split", 90000, None)]


async def _kept_refund_rows(co) -> list[tuple]:
    from migration_support import maker
    from sqlalchemy import text
    async with maker(co.engine)() as s:
        return [tuple(r) for r in (await s.execute(text(
            "SELECT transition, applied_document, closed_at IS NOT NULL FROM unmatched_refunds "
            "WHERE refund_id = 're_open' ORDER BY transition"))).all()]


async def test_a_refund_a_person_applied_waits_again_once_its_company_is_deleted(stripe_company, monkeypatch):
    """The invoice a person applied the kept refund to goes with its company: the refund waits
    again with the payment, and Stripe's reversal delivered afterwards closes its cycle."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True
    assert (await _apply(co, "re_open", "doc:stripe:invoice:in_a")).status_code == 200

    await _reset(co, monkeypatch)
    assert await _kept_refund_rows(co) == [("applied", None, False)]

    assert await receive_refund(_reversal(co)) is True
    assert await _kept_refund_rows(co) == [("applied", None, True), ("reversed", None, True)]


async def test_a_refund_a_person_applied_follows_a_restored_copy_once_its_company_is_deleted(
        stripe_company, _data_dir, monkeypatch):
    """A copy restored as a new company holds the invoice a person applied the kept refund to.
    Once the original company is deleted, the refund is named applied there, so applying it
    again in the copy gives nothing back a second time."""
    from celerp.services.payments import receive_payment, receive_refund
    from company_backup_support import released_backup, restore_as_new, work_in
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True
    assert (await _apply(co, "re_open", "doc:stripe:invoice:in_a")).status_code == 200
    copy = await restore_as_new(co, await released_backup(co))

    await _reset(co, monkeypatch)
    assert await _kept_refund_rows(co) == [("applied", "doc:stripe:invoice:in_a", False)]

    await work_in(co, copy)
    held = [float((await doc_of(co, i))["amount_outstanding"]) for i in ("in_a", "in_b")]
    assert (await _apply(co, "re_open", "doc:stripe:invoice:in_a")).status_code == 200
    assert [float((await doc_of(co, i))["amount_outstanding"]) for i in ("in_a", "in_b")] == held


async def _second_company(co):
    """Another company of the same owner, with one finalized invoice of 1070.00."""
    from types import SimpleNamespace
    from celerp_accounting.routes import seed_chart_of_accounts_hook
    from company_backup_support import company, token
    from migration_support import maker
    cid = await company(co.engine, co.user, "Second Studio", "second-marker", settings={"currency": "USD"})
    async with maker(co.engine)() as s:
        await seed_chart_of_accounts_hook(session=s, company_id=cid)
        await s.commit()
    headers = {"Authorization": f"Bearer {await token(co.engine, co.user, cid)}"}
    r = await co.api.post("/docs", headers=headers, json={
        "doc_type": "invoice", "contact_name": "Buyer",
        "line_items": [{"description": "Widget", "quantity": 2, "unit_price": 500.0}],
        "subtotal": 1000.0, "tax": 70.0, "total": 1070.0, "currency": "USD"})
    assert r.status_code == 200, r.text
    eid = r.json()["id"]
    assert (await co.api.post(f"/docs/{eid}/finalize", headers=headers)).status_code == 200
    return SimpleNamespace(cid=str(cid), headers=headers, invoice=eid)


async def _outstanding(co, other) -> float:
    r = await co.api.get(f"/docs/{other.invoice}", headers=other.headers)
    assert r.status_code == 200, r.text
    return float(r.json()["amount_outstanding"])


async def test_a_refund_cycle_closed_before_a_person_records_the_payment_stays_closed(stripe_company, monkeypatch):
    """The company the payment was made to is deleted and Stripe reverses the refund that names
    no invoice: the cycle closes while the payment is unmatched. A person of another company
    then records the whole payment on an invoice there; the refund and its reversal delivered
    again give nothing back on that invoice."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True
    other = await _second_company(co)
    await _reset(co, monkeypatch)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_reversal(co)) is True
    r = await co.api.post("/payments/unmatched/record", headers=other.headers,
                          json={"reference": "pi_split", "entity_id": other.invoice})
    assert r.status_code == 200, r.text
    assert await _outstanding(co, other) == 70.0

    assert await receive_refund(_refund(co, "re_open", None)) is True
    assert await receive_refund(_reversal(co)) is True
    assert await _outstanding(co, other) == 70.0
    assert [row[2] for row in await _kept_refund_rows(co)] == [True, True]


async def test_a_refund_applied_in_another_company_is_taken_back_there_once(stripe_company, monkeypatch):
    """A share Stripe put on an invoice that was never imported is kept unmatched; the company
    is deleted and a person of another company records that share on an invoice there and
    applies the refund naming no invoice to it. Stripe's reversal takes it back from that
    invoice, once, and only that company can undo it."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co, second=False)
    delivery = _split(co, 90000, shares=(("in_a", 60000), ("in_c", 30000)))
    assert await receive_payment(delivery) is True
    assert await receive_refund({**_refund(co, "re_open", None), "shares": delivery["shares"]}) is True
    other = await _second_company(co)
    await _reset(co, monkeypatch)
    r = await co.api.post("/payments/unmatched/record", headers=other.headers,
                          json={"reference": "pi_split:in_c", "entity_id": other.invoice})
    assert r.status_code == 200, r.text
    assert await _outstanding(co, other) == 770.0
    r = await co.api.post("/payments/unmatched/refunds/apply", headers=other.headers,
                          json={"refund_id": "re_open", "cycle": 1, "entity_id": other.invoice})
    assert r.status_code == 200, r.text
    assert await _outstanding(co, other) == 870.0

    reversal = {**_reversal(co), "shares": delivery["shares"]}
    assert await receive_refund(reversal) is True
    assert await receive_refund(reversal) is True
    assert await _outstanding(co, other) == 770.0
    assert await _kept_refund_rows(co) == [("applied", None, True), ("reversed", None, True)]


@pytest.mark.parametrize("names", ["in_a", "in_c"])
async def test_a_refund_applied_in_another_company_is_not_booked_again_by_a_delivery_naming_an_invoice(
        stripe_company, monkeypatch, names):
    """A person of another company applied the kept refund there after the company the payment
    was made to was deleted. Stripe's refund delivered again naming an invoice of that former
    company (in_c, whose share the person recorded, or in_a) books nothing anywhere."""
    from celerp.services.payments import receive_refund
    co = stripe_company
    delivery, other = await _share_recorded_elsewhere_after_reset(co, monkeypatch)
    assert await receive_refund({**_refund(co, "re_open", None), "shares": delivery["shares"]}) is True
    r = await co.api.post("/payments/unmatched/refunds/apply", headers=other.headers,
                          json={"refund_id": "re_open", "cycle": 1, "entity_id": other.invoice})
    assert r.status_code == 200, r.text
    rows = await _kept_refund_rows(co)

    assert await receive_refund({**_refund(co, "re_open", names), "shares": delivery["shares"]}) is True

    assert await _outstanding(co, other) == 870.0
    assert await _kept_refund_rows(co) == rows


async def _share_recorded_elsewhere_after_reset(co, monkeypatch):
    """The 900.00 split (in_a 600.00 imported, in_c 300.00 kept unmatched); the company is
    reset and a person of another company records the kept share on its invoice."""
    from celerp.services.payments import receive_payment
    await _two_open_invoices(co, second=False)
    delivery = _split(co, 90000, shares=(("in_a", 60000), ("in_c", 30000)))
    assert await receive_payment(delivery) is True
    other = await _second_company(co)
    await _reset(co, monkeypatch)
    r = await co.api.post("/payments/unmatched/record", headers=other.headers,
                          json={"reference": "pi_split:in_c", "entity_id": other.invoice})
    assert r.status_code == 200, r.text
    return delivery, other


async def _other_doc(co, other) -> dict:
    r = await co.api.get(f"/docs/{other.invoice}", headers=other.headers)
    assert r.status_code == 200, r.text
    return r.json()


async def test_a_dispute_after_reset_is_recorded_once_where_a_share_was_recorded(stripe_company, monkeypatch):
    """The company the payment was made to is gone, and the share it kept is recorded on
    another company's invoice: Stripe disputing the whole payment records each step once on
    that invoice, checked against the whole 900.00, however often it is delivered."""
    from celerp.services.payments import receive_dispute
    co = stripe_company
    delivery, other = await _share_recorded_elsewhere_after_reset(co, monkeypatch)
    step = _dispute(co, "created", amount_minor=90000, received=90000, shares=(("in_a", 60000), ("in_c", 30000)))
    books = SimpleNamespace(engine=co.engine, cid=other.cid)
    before = await ledger_count(books, "doc.payment.disputed")

    assert await receive_dispute(step) is True
    assert await receive_dispute(step) is True

    assert (_dispute_of(await _other_doc(co, other)) or {}).get("state") == "created"
    assert await ledger_count(books, "doc.payment.disputed") == before + 1


async def test_a_fee_after_reset_posts_once_on_the_books_where_a_share_was_recorded(stripe_company, monkeypatch):
    """The fee of a split payment whose company was reset goes to the books a person of
    another company recorded its kept share in: posted there once, however often delivered."""
    from celerp.services.payments import receive_fees
    from migration_support import count
    co = stripe_company
    delivery, other = await _share_recorded_elsewhere_after_reset(co, monkeypatch)
    fee = {"company_id": co.cid, "entity_id": "doc:stripe:invoice:in_a", "reference": "pi_split",
           "occurred_at": PAID, "fees": {"version": 1, "currency": "usd", "transaction_id": "txn_split",
                                         "total_minor": 320, "processor_minor": 320, "platform_minor": 0,
                                         "other_minor": 0}}

    assert await receive_fees(fee) is True
    assert await receive_fees(fee) is True

    assert await count(co.engine, "projections", "company_id = :c AND entity_id LIKE :e",
                       c=other.cid, e="je:auto:%:online-fees:%") == 1


async def test_a_release_after_reset_reaches_the_share_recorded_in_another_company(stripe_company, monkeypatch):
    """Stripe disconnected after the company the payment was made to was reset: the share a
    person of another company recorded is no longer linked to Stripe on that invoice too."""
    from celerp.services.payments import receive_release
    co = stripe_company
    delivery, other = await _share_recorded_elsewhere_after_reset(co, monkeypatch)
    released = {**delivery, "released_at": "2026-03-07T10:00:00+00:00"}

    assert await receive_release(released) is True
    assert await receive_release(released) is True

    marks = {p.get("allocation"): p.get("stripe_released_at") for p in (await _other_doc(co, other))["payments"]}
    assert marks.get("pi_split:in_c"), marks


async def test_a_refund_applied_while_stripe_reverses_it_is_taken_back_where_it_was_applied(stripe_company, monkeypatch):
    """A person applies a refund that names no invoice after Stripe's reversal of it has
    looked for where it was applied and before it takes it back: the reversal finds the
    refund applied meanwhile and takes it back there, so the invoice ends with nothing
    refunded and no refund waits."""
    from celerp.services import payments
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True
    looked_up = payments._lock_refund_destination
    applied = []

    async def apply_meanwhile(session, refund, company_id):
        destination = await looked_up(session, refund, company_id)
        if not applied:
            applied.append((await _apply(co, "re_open", "doc:stripe:invoice:in_a")).status_code)
        return destination

    monkeypatch.setattr(payments, "_lock_refund_destination", apply_meanwhile)
    reversal = {**_refund(co, "re_open", None), "transition": "reversed", "occurred_at": "2026-03-07T10:00:00+00:00"}

    assert await receive_refund(reversal) is True
    assert applied == [200]
    assert [float((await doc_of(co, i))["amount_outstanding"]) for i in ("in_a", "in_b")] == [0.0, 0.0]
    assert (await _unmatched(co))["refunds"] == []


async def test_a_kept_refund_a_person_applies_while_stripe_delivers_it_again_is_booked_once(stripe_company, monkeypatch):
    """A refund naming in_a was kept while in_a's period was locked. Stripe delivers it again,
    and a person applies the kept refund after the delivery looked for it and before it locks:
    the delivery goes round again and finds it applied, so in_a is refunded once."""
    from celerp.services import payments
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    await _period_lock(co, "2099-12-31")
    assert await receive_refund(_refund(co, "re_a", "in_a")) is True
    await _period_lock(co, None)
    assert [r["refund_id"] for r in (await _unmatched(co))["refunds"]] == ["re_a"]
    looked_up = payments.recorded_on
    applied = []

    async def apply_meanwhile(session, key):
        if not applied:
            applied.append((await _apply(co, "re_a", "doc:stripe:invoice:in_a")).status_code)
        return await looked_up(session, key)

    monkeypatch.setattr(payments, "recorded_on", apply_meanwhile)

    assert await receive_refund(_refund(co, "re_a", "in_a")) is True
    assert applied == [200]
    assert [float((await doc_of(co, i))["amount_outstanding"]) for i in ("in_a", "in_b")] == [100.0, 0.0]



_NAMED = {"message": "Set up the deposit account first.", "message_key": "pay.err_no_deposit_account", "params": {},
          "fix": {"href": "/settings/accounting", "label_key": "nav.settings"}}


async def _kept_refund_waiting(co) -> None:
    from celerp.services.payments import receive_payment, receive_refund
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True


async def _kept_refund_applied(co) -> None:
    await _kept_refund_waiting(co)
    assert (await _apply(co, "re_open", "doc:stripe:invoice:in_a")).status_code == 200


# door -> (state before, the request, the inner write the door's refusals come from, the door's own reason)
_REMAP_DOORS = {
    "refund_apply": (_kept_refund_waiting, lambda co: _apply(co, "re_open", "doc:stripe:invoice:in_a"),
                     "record_stripe_refund", "pay.unmatched_refund_refused"),
    "refund_unapply": (_kept_refund_applied, lambda co: _apply(co, "re_open", None),
                       "record_stripe_refund", "pay.unmatched_refund_refused"),
    "record_share": (_recorded_share_on_a_sharing_invoice, lambda co: co.api.post(
        "/payments/unmatched/record", headers=co.headers,
        json={"reference": "pi_split:in_a", "entity_id": "doc:stripe:invoice:in_c"}),
        "record_stripe_payment", "pay.unmatched_refused_refused"),
}


async def _remap_state(co) -> tuple:
    docs = [await doc_of(co, i) for i in ("in_a", "in_b", "in_c")]
    return (await _unmatched(co))["items"], [d and (d["amount_outstanding"], d.get("payments")) for d in docs]


@pytest.mark.parametrize("condition", ["period_lock", "named_4xx", "unnamed_4xx"])
@pytest.mark.parametrize("door", sorted(_REMAP_DOORS))
async def test_a_refusal_naming_its_way_out_reaches_the_person_through_the_unmatched_payment_doors(
        stripe_company, monkeypatch, door, condition):
    """An invoice that refuses a kept refund or an unmatched payment for a reason the person can
    clear (a period lock over the date, another refusal naming its way out) answers with that
    reason and its way out, nothing changed; only a refusal naming no way out reads as the
    door's own. Once the condition is cleared the same request lands."""
    import celerp_docs.routes_payments as rp
    from fastapi import HTTPException
    from test_helpers import mark_running
    co = stripe_company
    setup, request, inner, own = _REMAP_DOORS[door]
    mark_running(monkeypatch, "celerp-accounting", "celerp-subscriptions")
    await setup(co)
    if condition == "period_lock":
        r = await co.api.post("/accounting/period-lock", headers=co.headers, json={"lock_date": "2099-12-31"})
        assert r.status_code == 200, r.text
        key, way = "error.period_locked", "period-lock"
    else:
        named = condition == "named_4xx"
        detail = _NAMED if named else {k: v for k, v in _NAMED.items() if k != "fix"}

        def refuse(*a, **k):
            raise HTTPException(status_code=422, detail=detail)
        real = getattr(rp, inner)
        monkeypatch.setattr(rp, inner, refuse)
        key, way = (_NAMED["message_key"], _NAMED["fix"]["href"]) if named else (own, None)
    before = await _remap_state(co)
    r = await request(co)
    assert r.status_code == 409, r.text
    body = r.json()["detail"]
    assert body["message_key"] == key, body
    assert (way is None and "fix" not in body) or way in str(body.get("fix")), body
    assert await _remap_state(co) == before
    if condition == "period_lock":
        r = await co.api.post("/accounting/period-lock", headers=co.headers, json={"lock_date": None})
        assert r.status_code == 200, r.text
    else:
        monkeypatch.setattr(rp, inner, real)
    r = await request(co)
    assert r.status_code == 200, r.text


async def test_every_stripe_delivery_in_a_company_with_funds_takes_the_fund_lock_after_the_company(
        stripe_company):
    """With funds on, every posting holds the company's fund lock (lock_fund_ledger): a Stripe
    payment, its refunds (named and kept), a person's apply and undo of a kept refund, its
    fee, every dispute step and its release each take it right after the company lock, before
    any unmatched payment or refund row, so the repo's lock-order guard (tests/lock_rank.py,
    judged at teardown) finds no row lock before it."""
    import sqlalchemy as sa
    import uuid
    from celerp.models.company import Company
    from migration_support import maker
    from celerp.services.payments import (receive_dispute, receive_fees, receive_payment, receive_refund,
                                          receive_release)
    co = stripe_company
    await _two_open_invoices(co)
    async with maker(co.engine)() as s:
        settings = await s.scalar(sa.select(Company.settings).where(Company.id == uuid.UUID(co.cid)))
        await s.execute(sa.update(Company).where(Company.id == uuid.UUID(co.cid))
                        .values(settings={**(settings or {}), "funds_enabled": True}))
        await s.commit()
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_b", "in_b")) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True
    assert (await _apply(co, "re_open", "doc:stripe:invoice:in_a")).status_code == 200
    assert (await _apply(co, "re_open", None)).status_code == 200
    from test_receipt_lifecycle_oracle import FEE
    assert await receive_fees({"company_id": co.cid, "entity_id": "doc:stripe:invoice:in_a",
                               "reference": "pi_split", "occurred_at": PAID, "fees": FEE}) is True
    for state, outcome in (("created", None), ("funds_withdrawn", None), ("funds_reinstated", None),
                           ("closed", "won")):
        assert await receive_dispute(_dispute(co, state, outcome=outcome)) is True
    assert await receive_release({**_split(co), "released_at": "2026-03-07T10:00:00+00:00"}) is True
    assert await receive_payment(_split(co)) is True


async def test_a_reversal_the_invoice_a_person_recorded_the_payment_on_refuses_is_delivered_again(
        stripe_company, monkeypatch):
    """A person of another company records the whole payment on an invoice there. Its refund
    naming no invoice arrives under a period lock and is kept; the person applies it to that
    invoice. Stripe's reversal, refused by a period lock, is not acknowledged; delivered again
    once the lock is cleared it takes the refund back, once."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    other = await _second_company(co)
    await _reset(co, monkeypatch)
    assert await receive_payment(_split(co)) is True
    lock = SimpleNamespace(api=co.api, headers=other.headers)
    r = await co.api.post("/payments/unmatched/record", headers=other.headers,
                          json={"reference": "pi_split", "entity_id": other.invoice})
    assert r.status_code == 200, r.text
    await _period_lock(lock, "2099-12-31")
    assert await receive_refund(_refund(co, "re_open", None)) is True
    await _period_lock(lock, None)
    assert await _outstanding(co, other) == 70.0
    r = await co.api.post("/payments/unmatched/refunds/apply", headers=other.headers,
                          json={"refund_id": "re_open", "cycle": 1, "entity_id": other.invoice})
    assert r.status_code == 200, r.text
    assert await _outstanding(co, other) == 170.0

    await _period_lock(lock, "2099-12-31")
    assert await receive_refund(_reversal(co)) is False
    assert await _outstanding(co, other) == 170.0
    await _period_lock(lock, None)

    assert await receive_refund(_reversal(co)) is True
    assert await receive_refund(_reversal(co)) is True
    assert await _outstanding(co, other) == 70.0
    assert await _kept_refund_rows(co) == [("applied", None, True), ("reversed", None, True)]


async def _refund_entries(co, refund_id: str) -> dict[str, list[str]]:
    """The journal entries holding the refund and its failure, as its postings name them and
    as a Stripe balance move of each finds them."""
    from celerp.services.payments import refund_postings
    from celerp_accounting.stripe_payouts import _source_entries
    from migration_support import maker
    found = {}
    async with maker(co.engine)() as s:
        for kind, transition in (("refund", "applied"), ("refund_failure", "reversed")):
            found[transition] = [p.entry_id for p in await refund_postings(s, co.cid, refund_id, transition)]
            assert (await _source_entries(s, co.cid, {"type": kind, "source": refund_id}) or []) == found[transition]
    return found


async def test_refund_entries_posted_by_the_released_build_are_each_found_once_after_an_upgrade(stripe_company):
    """The released build posted a refund's journal entry without a source key, and an upgraded
    company keeps it so. Every reader of the refund's postings finds each entry once: a Stripe
    balance move, a person undoing a later cycle of the same refund, and Stripe's reversal
    taking that cycle back."""
    from migration_support import maker
    from sqlalchemy import text
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_x", "in_b")) is True
    assert await receive_refund({**_refund(co, "re_x", "in_b"), "transition": "reversed",
                                 "occurred_at": "2026-03-07T10:00:00+00:00"}) is True
    keyed = await _refund_entries(co, "re_x")
    [refund], [failure] = keyed["applied"], keyed["reversed"]
    assert refund != failure
    async with maker(co.engine)() as s:
        stripped = await s.execute(text(
            "UPDATE ledger SET metadata = (metadata::jsonb - 'source_key')::json WHERE company_id = :c "
            "AND event_type = 'acc.journal_entry.created' AND metadata::jsonb ? 'source_key'"), {"c": str(co.cid)})
        await s.commit()
    assert stripped.rowcount == 2

    assert await _refund_entries(co, "re_x") == keyed

    again = {**_refund(co, "re_x", None), "cycle": 2, "occurred_at": "2026-03-08T10:00:00+00:00"}
    person = {"refund_id": "re_x", "cycle": 2}
    assert await receive_refund(again) is True
    for path, owed in (("apply", 100.0), ("unapply", 0.0), ("apply", 100.0)):
        r = await co.api.post(f"/payments/unmatched/refunds/{path}", headers=co.headers,
                              json={**person, "entity_id": "doc:stripe:invoice:in_a"} if path == "apply" else person)
        assert r.status_code == 200, r.text
        assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == owed
    assert await receive_refund({**again, "transition": "reversed", "occurred_at": "2026-03-09T10:00:00+00:00"}) is True

    assert [float((await doc_of(co, i))["amount_outstanding"]) for i in ("in_a", "in_b")] == [0, 0]
    after = await _refund_entries(co, "re_x")
    # The application the person undid is gone with its undo; the one Stripe's failure took
    # back stays with its take-back, beside the released build's two entries.
    for transition, released in (("applied", refund), ("reversed", failure)):
        first, second = after[transition]
        assert first == released and second.startswith("je:auto:doc:stripe:invoice:in_a:"), after
    assert len({*after["applied"], *after["reversed"]}) == 4


async def test_a_released_build_refund_entry_is_found_under_the_key_variant_it_was_posted_with(stripe_company):
    """An older deletion renumbered the invoice's payments, so another payment's give-back
    already holds the key this refund's entry would take and the refund posts under the next
    variant. With the source key gone (the released build's shape) the refund's readers still
    find the refund's own entry, never the older one."""
    from migration_support import maker
    from sqlalchemy import select, text
    from celerp.models.ledger import LedgerEntry
    from celerp.services.je_keys import je_idempotency_key
    from celerp.services.payments import REFUND_EVENTS, receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    taken = je_idempotency_key("doc:stripe:invoice:in_b", "payment.refunded:refund_0_0", "c")
    async with maker(co.engine)() as s:
        posted = (await s.execute(select(LedgerEntry).where(
            LedgerEntry.company_id == co.cid, LedgerEntry.event_type == "acc.journal_entry.created",
        ).order_by(LedgerEntry.id).limit(1))).scalar_one()
        copied = {c.key: getattr(posted, c.key) for c in LedgerEntry.__mapper__.column_attrs if c.key != "id"}
        s.add(LedgerEntry(**{**copied, "entity_id": "je:auto:older", "idempotency_key": taken}))
        await s.commit()

    assert await receive_refund(_refund(co, "re_x", "in_b")) is True
    keyed = await _refund_entries(co, "re_x")
    [refund] = keyed["applied"]
    assert refund != "je:auto:older"
    async with maker(co.engine)() as s:
        event = (await s.execute(select(LedgerEntry).where(
            LedgerEntry.company_id == co.cid, LedgerEntry.event_type.in_(REFUND_EVENTS)))).scalar_one()
        assert (event.data["payment_index"], event.data["refund_number"]) == (0, 0)
        [variant] = (await s.execute(select(LedgerEntry.idempotency_key).where(
            LedgerEntry.company_id == co.cid, LedgerEntry.entity_id == refund,
            LedgerEntry.event_type == "acc.journal_entry.created"))).scalars()
        assert variant == taken.removesuffix(":c") + "~1:c"
        await s.execute(text(
            "UPDATE ledger SET metadata = (metadata::jsonb - 'source_key')::json WHERE company_id = :c "
            "AND event_type = 'acc.journal_entry.created' AND metadata::jsonb ? 'source_key'"), {"c": str(co.cid)})
        await s.commit()

    assert await _refund_entries(co, "re_x") == keyed


class _Paused(Exception):
    pass


async def test_release_reaches_a_holding_made_after_its_commit(stripe_company, monkeypatch):
    """Stripe's release of a split payment is durably kept on the receipt, then its propagation
    stops before the per-company transactions. Another company records the kept share: the share
    is released in its own recording transaction, before any propagation resumes."""
    from sqlalchemy import text
    from migration_support import maker
    from celerp.services import payments
    from celerp.services.payments import receive_payment, receive_release
    co = stripe_company
    await _two_open_invoices(co, second=False)
    delivery = _split(co, 90000, shares=(("in_a", 60000), ("in_c", 30000)))
    assert await receive_payment(delivery) is True
    other = await _second_company(co)
    await _reset(co, monkeypatch)

    real_lock = payments._lock_receipt

    async def paused(*a, **k):
        raise _Paused()
    monkeypatch.setattr(payments, "_lock_receipt", paused)
    try:
        await receive_release({**delivery, "released_at": "2026-03-07T10:00:00+00:00"})
    except Exception:  # the propagation stopped after the durable receipt commit
        pass
    monkeypatch.setattr(payments, "_lock_receipt", real_lock)

    async with maker(co.engine)() as s:
        kept = await s.scalar(text("SELECT released_at FROM receipt_allocations WHERE reference = 'pi_split'"))
    assert kept is not None, "precondition: the release is durably kept on the receipt"

    r = await co.api.post("/payments/unmatched/record", headers=other.headers,
                          json={"reference": "pi_split:in_c", "entity_id": other.invoice})
    assert r.status_code == 200, r.text
    marks = {p.get("allocation"): p.get("stripe_released_at") for p in (await _other_doc(co, other))["payments"]}
    assert marks.get("pi_split:in_c"), (
        "a holding was created without consuming the receipt's committed release "
        "(record_unmatched_payment decided from the unmatched row alone)")


async def _release_kept_on_the_receipt(co, released_at: str) -> None:
    """Stripe's release durably kept on the receipt pi_split and nowhere else: the state a
    release leaves when its propagation stops after its receipt commit."""
    from datetime import datetime
    from sqlalchemy import text
    from migration_support import maker
    async with maker(co.engine)() as s:
        await s.execute(text(
            "INSERT INTO receipt_allocations (reference, released_at) VALUES ('pi_split', :at) "
            "ON CONFLICT (reference) DO UPDATE SET released_at = :at"), {"at": datetime.fromisoformat(released_at)})
        await s.commit()


def _released_on(doc: dict) -> dict:
    from datetime import datetime
    return {p.get("allocation"): p.get("stripe_released_at") and datetime.fromisoformat(p["stripe_released_at"])
            for p in doc["payments"]}


async def test_a_release_without_shares_reaches_every_share_of_a_split_payment(stripe_company):
    """A release delivered in the whole-payment form (no shares, as an older relay sends it) of a
    payment Stripe split: every share is released wherever it is held, not only a holding under
    the payment's own reference."""
    from celerp.services.payments import receive_payment, receive_release
    co = stripe_company
    await _two_open_invoices(co)
    delivery = _split(co, 90000)
    assert await receive_payment(delivery) is True
    legacy = {k: v for k, v in delivery.items() if k != "shares"}

    assert await receive_release({**legacy, "released_at": "2026-03-07T10:00:00+00:00"}) is True

    marks = {**_released_on(await doc_of(co, "in_a")), **_released_on(await doc_of(co, "in_b"))}
    assert set(marks) == {"pi_split:in_a", "pi_split:in_b"} and all(marks.values()), marks


async def test_a_delivery_to_a_recorded_payment_consumes_the_release_kept_on_its_receipt(stripe_company, monkeypatch):
    """A whole payment a person of another company recorded; Stripe's release is kept on the
    receipt but its propagation never reached the holding. The payment delivered again finds
    it recorded and releases it there, from the receipt, in the same transaction."""
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _two_open_invoices(co, second=False)
    whole = {k: v for k, v in _split(co, 60000).items() if k != "shares"}
    other = await _second_company(co)
    await _reset(co, monkeypatch)
    assert await receive_payment(whole) is True
    r = await co.api.post("/payments/unmatched/record", headers=other.headers,
                          json={"reference": "pi_split", "entity_id": other.invoice})
    assert r.status_code == 200, r.text
    await _release_kept_on_the_receipt(co, "2026-03-07T10:00:00+00:00")

    assert await receive_payment(whole) is True

    marks = {p.get("reference"): p.get("stripe_released_at") for p in (await _other_doc(co, other))["payments"]}
    assert marks.get("pi_split"), "the recorded payment was delivered without its receipt's release"


async def test_a_later_dated_release_never_moves_the_kept_release_forward(stripe_company):
    """The first release (7 March) is kept on the receipt and stops before reaching any invoice;
    a repeat dated 9 March releases every share at 7 March, the earliest Stripe reported."""
    from datetime import datetime
    from celerp.services.payments import receive_payment, receive_release
    co = stripe_company
    await _two_open_invoices(co)
    delivery = _split(co, 90000)
    assert await receive_payment(delivery) is True
    await _release_kept_on_the_receipt(co, "2026-03-07T10:00:00+00:00")

    assert await receive_release({**delivery, "released_at": "2026-03-09T10:00:00+00:00"}) is True

    marks = {**_released_on(await doc_of(co, "in_a")), **_released_on(await doc_of(co, "in_b"))}
    first = datetime.fromisoformat("2026-03-07T10:00:00+00:00")
    assert marks and all(at == first for at in marks.values()), marks


async def test_a_recorded_share_restored_after_the_release_is_released_where_it_is_relinked(
        stripe_company, monkeypatch, tmp_path):
    """A person recorded a kept share on in_c; the company is backed up and reset, and Stripe's
    release arrives while the share waits unmatched. The backup restored as a new company names
    the share recorded on its in_c again, released in that same restore."""
    from celerp.config import settings
    from celerp.services.payments import receive_release
    from company_backup_support import download, restore, token
    from test_helpers import mark_running
    mark_running(monkeypatch, "celerp-accounting", "celerp-subscriptions")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    co = stripe_company
    await _recorded_share_on_a_sharing_invoice(co)
    await _record_share_on_c(co)
    backup = await download(co.api, co.tok)
    other = await _second_company(co)
    await _reset(co, monkeypatch)
    assert await receive_release({**_split(co, 130000, _SHARES), "released_at": "2026-03-07T10:00:00+00:00"}) is True

    r = await restore(co.api, other.headers["Authorization"].split()[1], backup, mode="new_company")
    assert r.status_code == 201 and r.json()["outcome"] == "created", r.text
    copy = r.json()["company_id"]
    headers = {"Authorization": f"Bearer {await token(co.engine, co.user, copy)}"}
    r = await co.api.get("/docs/doc:stripe:invoice:in_c", headers=headers)
    assert r.status_code == 200, r.text
    marks = _released_on(r.json())
    assert "pi_split:in_a" in marks, marks
    assert marks["pi_split:in_a"], "the restored share was relinked without the release Stripe made"


async def test_a_release_reaches_the_restored_copy_a_reset_relinks_the_recorded_share_to(
        stripe_company, monkeypatch, tmp_path):
    """A person recorded a kept share on in_c, and the company's backup was restored as a new
    company while the share stayed recorded in the first. Stripe's release arrives, then the
    first company is reset: the share is relinked to the restored copy's in_c, released there."""
    from celerp.config import settings
    from celerp.services.payments import receive_release
    from company_backup_support import download, restore, token
    from test_helpers import mark_running
    mark_running(monkeypatch, "celerp-accounting", "celerp-subscriptions")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    co = stripe_company
    await _recorded_share_on_a_sharing_invoice(co)
    await _record_share_on_c(co)
    backup = await download(co.api, co.tok)
    other = await _second_company(co)
    r = await restore(co.api, other.headers["Authorization"].split()[1], backup, mode="new_company")
    assert r.status_code == 201 and r.json()["outcome"] == "created", r.text
    copy = r.json()["company_id"]
    assert await receive_release({**_split(co, 130000, _SHARES), "released_at": "2026-03-07T10:00:00+00:00"}) is True

    await _reset(co, monkeypatch)
    headers = {"Authorization": f"Bearer {await token(co.engine, co.user, copy)}"}
    r = await co.api.get("/docs/doc:stripe:invoice:in_c", headers=headers)
    assert r.status_code == 200, r.text
    marks = _released_on(r.json())
    assert "pi_split:in_a" in marks, marks
    assert marks["pi_split:in_a"], "the reset relinked the share to the restored copy without the release Stripe made"


# ── A release follows a share into another company across a stop ─────────────
RELEASED = "2026-03-07T10:00:00+00:00"


async def _copy_headers(co, copy) -> dict:
    from company_backup_support import token
    return {"Authorization": f"Bearer {await token(co.engine, co.user, copy)}"}


async def _copy_marks(co, copy):
    doc = (await co.api.get("/docs/doc:stripe:invoice:in_c", headers=await _copy_headers(co, copy))).json()
    return _released_on(doc)


async def _copy_releases(co, copy) -> list[dict]:
    """The releases recorded in the copy's books on its in_c, each as its ledger data."""
    from sqlalchemy import text
    from migration_support import maker
    async with maker(co.engine)() as s:
        return list((await s.execute(text(
            "SELECT data FROM ledger WHERE company_id = :c AND entity_id = 'doc:stripe:invoice:in_c' "
            "AND event_type = 'doc.payment.stripe_released' ORDER BY id"), {"c": uuid.UUID(copy)})).scalars())


async def _owed(co) -> list | None:
    """The companies the payment pi_split still owes its release to, as kept on its row."""
    from sqlalchemy import text
    from migration_support import maker
    async with maker(co.engine)() as s:
        return await s.scalar(text("SELECT follow_up FROM receipt_allocations WHERE reference = 'pi_split'"))


async def _released_once_in_the_copy(co, copy, journal_before) -> None:
    """The copy's in_c holds in_a's share released at the date Stripe released it, recorded once
    in its books, its receipts journal as it was, and nothing owed any more."""
    from datetime import datetime
    marks = await _copy_marks(co, copy)
    assert marks.get("pi_split:in_a") == datetime.fromisoformat(RELEASED), marks
    doc = (await co.api.get("/docs/doc:stripe:invoice:in_c", headers=await _copy_headers(co, copy))).json()
    index = next(p["index"] for p in doc["payments"] if p.get("allocation") == "pi_split:in_a")
    releases = await _copy_releases(co, copy)
    assert [(r["payment_index"], r["released_at"]) for r in releases] == [
        (index, datetime.fromisoformat(RELEASED).isoformat())], releases
    assert await _journal(co, "doc:stripe:invoice:in_c", "pay:", uuid.UUID(copy)) == journal_before
    assert not await _owed(co)


async def _documents(co, cid, on: bool) -> None:
    """Turn Documents off in the company *cid* (only Accounting chosen), or back on."""
    from sqlalchemy import text
    from migration_support import maker
    async with maker(co.engine)() as s:
        await s.execute(text(
            "UPDATE companies SET settings = CAST(settings AS jsonb) - 'enabled_modules' "
            "|| CASE WHEN :on THEN '{}'::jsonb ELSE '{\"enabled_modules\": [\"celerp-accounting\"]}'::jsonb END "
            "WHERE id = :c"), {"c": uuid.UUID(cid), "on": on})
        await s.commit()


async def _reset_copy(co, copy) -> None:
    from sqlalchemy import text
    from migration_support import maker
    async with maker(co.engine)() as s:
        name = await s.scalar(text("SELECT name FROM companies WHERE id = :c"), {"c": uuid.UUID(copy)})
    r = await co.api.post("/companies/me/reset", json={"company_name": name}, headers=await _copy_headers(co, copy))
    assert r.status_code == 200, r.text


async def _relinked_to_a_copy(co, monkeypatch, tmp_path, *, stop: bool, docs_off: bool = False) -> tuple[str, list]:
    """pi_split's in_a share recorded on in_c, the company backed up and restored as a copy, Stripe's
    release received, then the first company reset: the share is relinked to the copy's in_c. With
    *stop* the process stops right after the reset commits (its follow-up never runs here)."""
    from celerp.config import settings
    from celerp.services import payments
    from company_backup_support import download, restore
    from test_helpers import mark_running
    mark_running(monkeypatch, "celerp-accounting", "celerp-subscriptions")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    await _recorded_share_on_a_sharing_invoice(co)
    await _record_share_on_c(co)
    backup = await download(co.api, co.tok)
    other = await _second_company(co)
    r = await restore(co.api, other.headers["Authorization"].split()[1], backup, mode="new_company")
    assert r.status_code == 201, r.text
    copy = r.json()["company_id"]
    journal = await _journal(co, "doc:stripe:invoice:in_c", "pay:", uuid.UUID(copy))
    assert await payments.receive_release({**_split(co, 130000, _SHARES), "released_at": RELEASED}) is True
    if docs_off:
        await _documents(co, copy, on=False)
    if stop:
        monkeypatch.setattr(payments, "release_relinked", _stopped)
    await _reset(co, monkeypatch)
    return copy, journal


async def _stopped(*_a, **_k):  # the process stops right after the transaction before it commits
    return None


@pytest.mark.parametrize("stop", [True, False], ids=["stopped", "control"])
@pytest.mark.parametrize("door", ["reset"])
async def test_release_reaches_a_cross_company_holding_after_a_stop(stripe_company, monkeypatch, tmp_path, door, stop):
    """A reset relinks a person-recorded share to a restored copy; the process stops right after
    the reset commits. No further Stripe delivery arrives (the relay never resends an acknowledged
    release); the next process start runs payments.reconcile_payments(), with the post-commit
    step still stopped, and the copy's share is released. control: the same sequence with no
    stop (the oracle reads a real release)."""
    from celerp.config import settings
    from celerp.services import payments
    from company_backup_support import download, restore
    from test_helpers import mark_running
    mark_running(monkeypatch, "celerp-accounting", "celerp-subscriptions")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    co = stripe_company
    await _recorded_share_on_a_sharing_invoice(co)
    await _record_share_on_c(co)
    backup = await download(co.api, co.tok)
    other = await _second_company(co)
    release = {**_split(co, 130000, _SHARES), "released_at": RELEASED}

    async def stopped(*_a, **_k):  # the process stops right after the first transaction commits
        return None

    if door == "reset":
        r = await restore(co.api, other.headers["Authorization"].split()[1], backup, mode="new_company")
        copy = r.json()["company_id"]
        assert await payments.receive_release(release) is True
        if stop:
            monkeypatch.setattr(payments, "release_relinked", stopped)
        await _reset(co, monkeypatch)
    if stop:  # the next start of the process
        await payments.reconcile_payments()
    marks = await _copy_marks(co, copy)
    assert marks.get("pi_split:in_a"), f"{door}: the copy's share stays unreleased after a stop between transactions"


async def test_a_restore_stopped_before_its_follow_up_releases_the_copy_on_the_next_reconcile(
        stripe_company, monkeypatch, tmp_path):
    """The first company was reset and Stripe's release kept on the waiting share; its backup is
    restored as a copy whose in_c holds the share, and the process stops right after the restore
    commits. The next reconcile names the share recorded on the copy's in_c and releases it there,
    once, at Stripe's date, with no second receipt in the copy's books."""
    from celerp.config import settings
    from celerp.services import payments
    from company_backup_support import download, restore
    from test_helpers import mark_running
    mark_running(monkeypatch, "celerp-accounting", "celerp-subscriptions")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    co = stripe_company
    await _recorded_share_on_a_sharing_invoice(co)
    await _record_share_on_c(co)
    backup = await download(co.api, co.tok)
    other = await _second_company(co)
    await _reset(co, monkeypatch)
    assert await payments.receive_release({**_split(co, 130000, _SHARES), "released_at": RELEASED}) is True
    monkeypatch.setattr(payments, "release_relinked", _stopped)  # the step after the restore's commit
    r = await restore(co.api, other.headers["Authorization"].split()[1], backup, mode="new_company")
    assert r.status_code == 201, r.text
    copy = r.json()["company_id"]
    journal = await _journal(co, "doc:stripe:invoice:in_c", "pay:", uuid.UUID(copy))

    await payments.reconcile_payments()
    await _released_once_in_the_copy(co, copy, journal)
    assert (await _unmatched_row(co, "pi_split:in_a"))[:2] == (copy, "doc:stripe:invoice:in_c")


async def _unmatched_row(co, reference: str) -> tuple:
    from sqlalchemy import text
    from migration_support import maker
    async with maker(co.engine)() as s:
        return tuple((await s.execute(text(
            "SELECT recorded_company, recorded_document, released_at FROM unmatched_payments WHERE reference = :r"),
            {"r": reference})).one())


async def test_a_release_the_copy_refuses_with_documents_off_is_kept_told_and_released_once_it_is_on(
        stripe_company, monkeypatch, tmp_path):
    """The copy has Documents turned off when the reset relinks the share to it: the reset still
    completes, the release stays owed to the copy and the copy is told; once Documents is on again
    the next reconcile releases it there once."""
    from sqlalchemy import text
    from celerp.services import payments
    from migration_support import maker
    co = stripe_company
    copy, journal = await _relinked_to_a_copy(co, monkeypatch, tmp_path, stop=False, docs_off=True)
    assert await _owed(co) == [copy]
    async with maker(co.engine)() as s:
        told = (await s.execute(text(
            "SELECT action_url FROM notifications WHERE company_id = :c "
            "AND i18n->>'title' = 'notice.payment_release_waiting.title'"), {"c": uuid.UUID(copy)})).scalars().all()
    assert len(told) == 1, told
    await payments.reconcile_payments()  # still off: kept, told once
    assert await _owed(co) == [copy] and not (await _copy_releases(co, copy))

    await _documents(co, copy, on=True)
    await payments.reconcile_payments()
    await _released_once_in_the_copy(co, copy, journal)


async def test_a_release_replayed_and_delivered_again_is_recorded_in_the_copy_once(
        stripe_company, monkeypatch, tmp_path):
    """The process stops after the reset; the next reconcile releases the copy's share, a second
    reconcile (a stop after the copy's release committed) and Stripe's release delivered again
    record nothing more."""
    from celerp.services import payments
    co = stripe_company
    copy, journal = await _relinked_to_a_copy(co, monkeypatch, tmp_path, stop=True)
    assert await _owed(co) == [copy]
    await payments.reconcile_payments()
    await payments.reconcile_payments()
    await _released_once_in_the_copy(co, copy, journal)
    assert await payments.receive_release({**_split(co, 130000, _SHARES), "released_at": RELEASED}) is True
    await _released_once_in_the_copy(co, copy, journal)


async def test_a_copy_reset_before_the_replay_leaves_the_share_waiting_released_and_nothing_owed(
        stripe_company, monkeypatch, tmp_path):
    """The process stops after the reset, then the copy is reset too before any reconcile: the
    replay finds the share where it is now, waiting among the unmatched payments with Stripe's
    release, and owes the gone copy nothing."""
    from datetime import datetime
    from celerp.services import payments
    co = stripe_company
    copy, _ = await _relinked_to_a_copy(co, monkeypatch, tmp_path, stop=True)
    await _reset_copy(co, copy)
    await payments.reconcile_payments()
    assert await _unmatched_row(co, "pi_split:in_a") == (None, None, datetime.fromisoformat(RELEASED))
    assert not await _owed(co)


class _Stop(Exception):
    """The process stops here."""


@pytest.mark.parametrize("order", ["release_stopped_then_reset", "reset_stopped_then_release"])
async def test_a_release_and_a_reset_crossing_reach_the_copy_once(stripe_company, monkeypatch, tmp_path, order):
    """Stripe's release and the first company's reset cross. release_stopped_then_reset: the release
    is kept on the payment, then the process stops before any company's own transaction records it;
    the reset relinks the share to the copy and the process stops again after it commits; the next
    reconcile releases it in the copy. reset_stopped_then_release: the reset commits first and the
    process stops, then the release is delivered whole. Either way the copy's books hold the
    release once, at Stripe's date, and nothing is owed."""
    from celerp.config import settings
    from celerp.services import payments
    from company_backup_support import download, restore
    from test_helpers import mark_running
    mark_running(monkeypatch, "celerp-accounting", "celerp-subscriptions")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    co = stripe_company
    await _recorded_share_on_a_sharing_invoice(co)
    await _record_share_on_c(co)
    backup = await download(co.api, co.tok)
    other = await _second_company(co)
    r = await restore(co.api, other.headers["Authorization"].split()[1], backup, mode="new_company")
    assert r.status_code == 201, r.text
    copy = r.json()["company_id"]
    journal = await _journal(co, "doc:stripe:invoice:in_c", "pay:", uuid.UUID(copy))
    release = {**_split(co, 130000, _SHARES), "released_at": RELEASED}
    monkeypatch.setattr(payments, "release_relinked", _stopped)
    if order == "release_stopped_then_reset":
        async def stop(*_a, **_k):  # the first company's own transaction, after the release was kept
            raise _Stop
        real = payments._lock_company_of
        monkeypatch.setattr(payments, "_lock_company_of", stop)
        with pytest.raises(_Stop):
            await payments.receive_release(release)
        monkeypatch.setattr(payments, "_lock_company_of", real)
        await _reset(co, monkeypatch)
    else:
        await _reset(co, monkeypatch)
        assert await payments.receive_release(release) is True
    await payments.reconcile_payments()
    await _released_once_in_the_copy(co, copy, journal)


async def test_a_refund_kept_for_a_share_a_restored_copy_holds_is_given_back_there(
        stripe_company, monkeypatch, tmp_path):
    """in_a's share, recorded on in_c, is in the backup; then it is deleted from in_c, waits,
    Stripe's refund of it is kept and the company is reset. The backup restored as a copy holds the
    share on its in_c: the restore names it recorded there, and with the process stopped right after the restore commits,
    the next reconcile gives the kept refund back on the copy's share, once."""
    from sqlalchemy import text
    from celerp.config import settings
    from celerp.services import payments
    from company_backup_support import download, restore
    from migration_support import maker
    from test_helpers import mark_running
    mark_running(monkeypatch, "celerp-accounting", "celerp-subscriptions")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    co = stripe_company
    await _recorded_share_on_a_sharing_invoice(co)
    await _record_share_on_c(co)
    backup = await download(co.api, co.tok)
    recorded = next(p for p in (await doc_of(co, "in_c"))["payments"] if p.get("allocation") == "pi_split:in_a")
    r = await co.api.delete(f"/docs/doc:stripe:invoice:in_c/payments/{recorded['index']}", headers=co.headers)
    assert r.status_code == 200, r.text
    assert await payments.receive_refund(_share_refund(co, "re_a", "in_a", 40000)) is True
    assert [k["refund_id"] for k in (await _unmatched(co))["refunds"]] == ["re_a"]
    other = await _second_company(co)
    await _reset(co, monkeypatch)
    monkeypatch.setattr(payments, "release_relinked", _stopped)  # the step after the restore's commit
    r = await restore(co.api, other.headers["Authorization"].split()[1], backup, mode="new_company")
    assert r.status_code == 201, r.text
    copy = r.json()["company_id"]
    assert await _owed(co) == [copy]

    await payments.reconcile_payments()
    await payments.reconcile_payments()
    doc = (await co.api.get("/docs/doc:stripe:invoice:in_c", headers=await _copy_headers(co, copy))).json()
    assert _refunded(doc) == {"pi_split:in_a": 400.0, "pi_split:in_c": 0.0}
    async with maker(co.engine)() as s:
        assert (await s.scalar(text("SELECT count(*) FROM unmatched_refunds WHERE refund_id = 're_a'"))) == 0
    assert not await _owed(co)


@pytest.mark.parametrize("order", ["older_first", "newer_first"])
async def test_refund_routing_follows_the_newer_allocation(stripe_company, order):
    """A refund of a split payment is kept against in_a, then Stripe's routing moves it to in_b (a
    newer allocation) before in_b is imported. In either arrival order the refund is booked once,
    on in_b, never on in_a."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await turned_on(co)
    pay = {**_split(co), "allocation_seq": 1}
    assert await receive_payment(pay) is True
    old = {**_refund(co, "re_route", "in_a"), "allocation_seq": 1}
    new = {**_refund(co, "re_route", "in_b"), "allocation_seq": 2}
    for d in ((old, new) if order == "older_first" else (new, old)):
        assert await receive_refund(d) is True
    co.relay.add(invoice("in_a", number="EX-A", status="open", amount=60000))
    co.relay.add(invoice("in_b", number="EX-B", status="open", amount=30000))
    assert (await sync(co)).ok
    assert await receive_payment({**_split(co), "allocation_seq": 2}) is True
    a, b = _refunded(await doc_of(co, "in_a")), _refunded(await doc_of(co, "in_b"))
    assert sum(b.values()) == 100.0 and sum(a.values()) == 0, (
        f"the refund was booked against obsolete routing: in_a {a}, in_b {b}")


@pytest.mark.parametrize("cell", ["future_routing_waits", "unversioned_never_overwrites", "applied_keeps_its_invoice"])
async def test_refund_routing_converges_on_the_current_allocation(stripe_company, cell):
    """A kept refund's routing follows the allocation it was read from: routing read from an
    allocation the payment has not reached yet waits for it; a delivery naming no allocation never
    replaces routing that names one; a refund a person applied stays where they applied it."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await turned_on(co)
    assert await receive_payment({**_split(co), "allocation_seq": 1}) is True
    if cell == "applied_keeps_its_invoice":
        assert await receive_refund({**_refund(co, "re_route", None), "allocation_seq": 1}) is True
    else:
        assert await receive_refund({**_refund(co, "re_route", "in_b"), "allocation_seq": 2}) is True
    if cell == "unversioned_never_overwrites":
        assert await receive_refund(_refund(co, "re_route", "in_a")) is True
    co.relay.add(invoice("in_a", number="EX-A", status="open", amount=60000))
    co.relay.add(invoice("in_b", number="EX-B", status="open", amount=30000))
    assert (await sync(co)).ok
    assert await receive_payment({**_split(co), "allocation_seq": 1}) is True
    if cell == "future_routing_waits":
        b = _refunded(await doc_of(co, "in_b"))
        assert sum(b.values()) == 0, f"routing read from an allocation not reached yet was booked: {b}"
    if cell == "applied_keeps_its_invoice":
        assert (await _apply(co, "re_route", "doc:stripe:invoice:in_a")).status_code == 200
        assert await receive_refund({**_refund(co, "re_route", "in_b"), "allocation_seq": 2}) is True
    assert await receive_payment({**_split(co), "allocation_seq": 2}) is True
    a, b = _refunded(await doc_of(co, "in_a")), _refunded(await doc_of(co, "in_b"))
    expected = (100.0, 0.0) if cell == "applied_keeps_its_invoice" else (0.0, 100.0)
    assert (sum(a.values()), sum(b.values())) == expected, f"in_a {a}, in_b {b}"
