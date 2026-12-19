# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Every later delivery of a Stripe payment adopted without an invoice (refund, release,
dispute, fees) arrives naming no invoice, as the payment did. The books keep or record each
one, before and after a person records the payment on an invoice, and never refuse it as
malformed (an unacknowledged delivery is sent again without end)."""

from __future__ import annotations

import ast
import datetime
import inspect

import pytest

from test_payments_stripe import BOOKS, PAID, _company_id, _doc_state, _h, _payable_invoice, _register
from test_payments_stripe import payments_on  # noqa: F401  (fixture)

LATER = (PAID + datetime.timedelta(days=1)).isoformat()


def _payment(cid):
    return {"company_id": cid, "entity_id": None, "reference": "pi_adopted", "amount_minor": 107000,
            "currency": "usd", "paid_at": PAID.isoformat(), "context": BOOKS, "managed": True}


def _refund(cid, refund_id):
    return {"company_id": cid, "entity_id": None, "reference": "pi_adopted", "refund_id": refund_id,
            "transition": "applied", "cycle": 1, "amount_minor": 10000, "currency": "usd",
            "occurred_at": LATER, "context": BOOKS}


def _dispute(cid):
    return {"company_id": cid, "entity_id": None, "reference": "pi_adopted", "dispute_id": "dp_adopted",
            "state": "created", "outcome": None, "amount_minor": 5000, "currency": "usd", "occurred_at": LATER}


def _fees(cid):
    return {"company_id": cid, "entity_id": None, "reference": "pi_adopted", "occurred_at": LATER,
            "fees": {"version": 1, "currency": "usd", "transaction_id": "txn_adopted", "total_minor": 300,
                     "processor_minor": 300, "platform_minor": 0, "other_minor": 0}}


def _release(cid):
    return {"company_id": cid, "entity_id": None, "reference": "pi_adopted", "released_at": LATER}


@pytest.mark.asyncio
async def test_before_the_payment_arrives_a_refund_and_a_dispute_are_kept(client, session, payments_on):
    from sqlalchemy import select

    from celerp.models.payment_closure import ReceiptAllocation
    from celerp.services.payments import receive_dispute, receive_fees, receive_refund, receive_release
    tok = await _register(client)
    cid = _company_id(tok)
    assert await receive_release(_release(cid)) is True  # kept on the payment
    assert await receive_dispute(_dispute(cid)) is True  # kept on the payment, as reported
    kept = await session.scalar(select(ReceiptAllocation.disputes).where(ReceiptAllocation.reference == "pi_adopted")
                                .execution_options(populate_existing=True))
    assert [(s["state"], s["amount_minor"], s["occurred_at"]) for s in kept["dp_adopted"]["pending"]] == [
        ("created", 5000, LATER)]
    assert await receive_fees(_fees(cid)) is False
    assert await receive_refund(_refund(cid, "re_early")) is True
    body = (await client.get("/payments/unmatched", headers=_h(tok))).json()
    assert [r["refund_id"] for r in body["refunds"]] == ["re_early"]


@pytest.mark.asyncio
async def test_each_later_delivery_is_kept_with_the_unmatched_payment(client, session, payments_on):
    from celerp.services.payments import receive_dispute, receive_fees, receive_payment, receive_refund, receive_release
    tok = await _register(client)
    cid = _company_id(tok)
    assert await receive_payment(_payment(cid)) is True
    assert await receive_refund(_refund(cid, "re_kept")) is True
    # The payment keeps a dispute until a person records it (then it lands there).
    assert await receive_dispute(_dispute(cid)) is True
    assert await receive_fees(_fees(cid)) is True
    assert await receive_release(_release(cid)) is True
    body = (await client.get("/payments/unmatched", headers=_h(tok))).json()
    assert [p["reference"] for p in body["items"]] == ["pi_adopted"]
    assert [r["refund_id"] for r in body["refunds"]] == ["re_kept"]


@pytest.mark.asyncio
async def test_recorded_on_an_invoice_every_later_delivery_lands_there(client, session, payments_on):
    from celerp.services.payments import receive_dispute, receive_fees, receive_payment, receive_refund, receive_release
    tok = await _register(client)
    cid = _company_id(tok)
    eid, _ = await _payable_invoice(client, tok)
    assert await receive_payment(_payment(cid)) is True
    assert await receive_refund(_refund(cid, "re_before")) is True
    r = await client.post("/payments/unmatched/record", headers=_h(tok),
                          json={"reference": "pi_adopted", "entity_id": eid})
    assert r.status_code == 200, r.text
    # The refund kept before the payment was recorded lands with it, not only when a later refund arrives.
    assert (await _doc_state(client, tok, eid))["amount_outstanding"] == 100.0
    assert await receive_refund(_refund(cid, "re_after")) is True
    assert await receive_dispute(_dispute(cid)) is True
    assert await receive_fees(_fees(cid)) is True
    assert await receive_release(_release(cid)) is True
    doc = await _doc_state(client, tok, eid)
    [payment] = doc["payments"]
    assert doc["amount_outstanding"] == 200.0  # both refunds of 100.00 gave the money back
    assert list(payment["disputes"]) == ["dp_adopted"]
    assert payment.get("stripe_released_at")
    assert (await client.get("/payments/unmatched", headers=_h(tok))).json() == {"items": [], "refunds": []}


def test_every_delivery_reads_its_payload_through_the_shared_check():
    """One check reads the company, invoice and payment every Celerp Connect delivery names,
    so a later delivery takes exactly what the payment delivery takes."""
    from celerp.services import payments
    tree = ast.parse(inspect.getsource(payments))
    receivers = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name.startswith("receive_")]
    assert {n.name for n in receivers} >= {"receive_payment", "receive_fees", "receive_dispute",
                                           "receive_refund", "receive_release"}
    for fn in receivers:
        called = {c.func.id for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
        payload_reads = {c.args[0].value for c in ast.walk(fn) if isinstance(c, ast.Call)
                         and isinstance(c.func, ast.Attribute) and c.func.attr == "get"
                         and isinstance(c.func.value, ast.Name) and c.func.value.id == "payload"
                         and c.args and isinstance(c.args[0], ast.Constant)}
        named = {c.value for c in ast.walk(fn) if isinstance(c, ast.Constant) and c.value in ("company_id", "entity_id")}
        assert "_delivered_for" in called, fn.name
        assert not named and "reference" not in payload_reads, (fn.name, named, payload_reads)


@pytest.mark.parametrize("payload", [
    None, [], "pi_adopted",
    {"company_id": "", "entity_id": None, "reference": "pi_adopted"},
    {"company_id": 7, "entity_id": None, "reference": "pi_adopted"},
    {"company_id": "c", "entity_id": 5, "reference": "pi_adopted"},
    {"company_id": "c", "entity_id": "x" * 513, "reference": "pi_adopted"},
    {"company_id": "c", "entity_id": None, "reference": ""},
    {"company_id": "c", "entity_id": None, "reference": "r" * 256},
])
def test_a_delivery_in_another_shape_names_nothing(payload):
    from celerp.services.payments import _delivered_for
    assert _delivered_for(payload) is None


def test_a_delivery_with_no_invoice_names_the_empty_document():
    from celerp.services.payments import _delivered_for
    assert _delivered_for({"company_id": "c", "entity_id": None, "reference": "pi"}) == ("c", "", "pi")
    assert _delivered_for({"company_id": "c", "entity_id": "d", "reference": "pi"}) == ("c", "d", "pi")
