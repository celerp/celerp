# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Rebuilding the ledger of a company that runs Stripe sync gives back exactly what it stored.

The company starts from the demo records, then goes through every Stripe flow that writes to
the books: a paid invoice imported with its fees and a refund, a payment with no invoice
recorded on one, the Stripe balance set as the opening figure, a payout, and a subscription
imported, taken over and billed by Celerp. Every record and the trial balance are read before
and after the rebuild and must match.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest
from sqlalchemy import text

_TESTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_TESTS / "celerp-subscriptions" / "tests"))
from agreement_kit import generate_due  # noqa: E402

from migration_support import real_client, real_engine  # noqa: E402,F401
from test_company_backup_lifecycle import _data_dir  # noqa: E402,F401
from stripe_connector_support import (  # noqa: E402,F401  (fixtures)
    agreement_of, balance_txn, doc_of, epoch, invoice, payout, reasons, stripe_company, stripe_relay, subscription, sync,
)
from test_stripe_payouts import SET_OPENING, _action, _card, _held_balance, _on_day, accounting_running  # noqa: E402,F401
from test_stripe_subscriptions import MARCH, _take_over  # noqa: E402

_spec = importlib.util.spec_from_file_location("seed_demo", _TESTS.parent / "scripts" / "seed_demo.py")
seed_demo = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed_demo)

pytestmark = pytest.mark.asyncio

# The opening balance date is 2026-03-01 (_held_balance): only what Stripe finalized after it imports.
_AFTER_OPENING = "2026-03-02T10:00:00"


async def _stored(co) -> dict:
    async with co.engine.connect() as conn:
        rows = (await conn.execute(text(
            "SELECT entity_id, state::text FROM projections WHERE company_id = :c"), {"c": co.cid})).all()
    return {eid: json.loads(state) for eid, state in rows}


async def _trial_balance(co) -> dict:
    r = await co.api.get("/accounting/trial-balance", headers=co.headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _demo_records(co) -> None:
    await seed_demo.seed_items(co.api, co.tok)
    contacts = await seed_demo.seed_contacts(co.api, co.tok)
    await seed_demo.seed_docs(co.api, co.tok, contacts, "invoice", 3)
    await seed_demo.seed_docs(co.api, co.tok, contacts, "purchase_order", 3)


async def _paid_invoice_with_fees_and_refund(co) -> None:
    from celerp.connectors.upsert import stripe_payment_books
    from celerp.services.payments import receive_fees, receive_refund

    co.relay.add(invoice("in_paid", number="EX-0100", amount=10000, finalized=_AFTER_OPENING))
    assert (await sync(co)).ok
    await co.relay.deliver()
    doc = await doc_of(co, "in_paid")
    fees = {"version": 1, "currency": "usd", "transaction_id": "txn_fee_paid", "total_minor": 320,
            "processor_minor": 320, "platform_minor": 0, "other_minor": 0}
    assert await receive_fees({"company_id": co.cid, "entity_id": doc["entity_id"], "reference": "pi_paid",
                               "fees": fees, "occurred_at": "2026-03-02T11:00:00+00:00"})
    note = {"id": "cn_paid", "object": "credit_note", "invoice": "in_paid", "amount": 4000, "total": 4000,
            "currency": "usd", "status": "issued", "created": epoch("2026-03-05T10:00:00"),
            "number": "EX-0100-CN-01", "refunds": [{"refund": "re_paid", "amount_refunded": 4000}],
            "lines": {"object": "list", "data": [{"description": "Refund", "quantity": 1, "amount": 4000}]}}
    co.relay.change("credit_note.created", note)
    assert (await sync(co)).ok
    assert await receive_refund({
        "company_id": co.cid, "entity_id": doc["entity_id"], "reference": "pi_paid", "refund_id": "re_paid",
        "amount_minor": 4000, "transition": "applied", "cycle": 1, "currency": "USD",
        "occurred_at": "2026-03-05T10:00:00+00:00", "context": await stripe_payment_books(co.cid, "usd")})


async def _unmatched_payment_recorded(co) -> None:
    """The payment lands after the earlier syncs, so it sits past their cursor."""
    co.relay.unlinked = [{"id": "pi_link", "object": "payment_intent", "amount_received": 2500,
                          "currency": "usd", "created": int(time.time()) + 60}]
    co.relay.add(co.relay.unlinked[0])
    assert (await sync(co)).ok
    await co.relay.deliver()
    rows = (await co.api.get("/payments/unmatched", headers=co.headers)).json()
    assert [r["document_id"] for r in rows.get("items", rows) if r["reference"] == "pi_link"] == [None], rows
    r = await co.api.post("/docs", headers=co.headers, json={
        "doc_type": "invoice", "contact_name": "Buyer",
        "line_items": [{"description": "Item", "quantity": 1, "unit_price": 25.0}], "total": 25.0,
        "currency": "USD"})
    eid = r.json()["id"]
    assert (await co.api.post(f"/docs/{eid}/finalize", headers=co.headers)).status_code == 200
    r = await co.api.post("/payments/unmatched/record", headers=co.headers,
                          json={"reference": "pi_link", "entity_id": eid})
    assert r.status_code == 200, r.text


async def _opening_balance_set(co) -> None:
    url, vals = _action(await _card(co), SET_OPENING)
    answer = await co.ui.post(url, data=vals, headers={"HX-Request": "true"})
    assert answer.status_code == 200, answer.text


async def _subscription_taken_over_and_billed(co, monkeypatch) -> None:
    sub = subscription()
    co.relay.add(sub, invoice("in_mar", number="EX-0200", subscription=sub["id"], period=MARCH,
                              finalized="2026-03-02T01:00:00"))
    assert (await sync(co, "subscriptions")).ok
    assert (await sync(co, "orders")).ok
    eid = (await agreement_of(co, sub["id"]))["entity_id"]
    r = await _take_over(co, eid)
    assert r.status_code == 200, r.text
    _on_day(monkeypatch, "2026-04-02")
    r = await generate_due(co.api, co.headers, eid)
    assert r.status_code == 200, r.text


async def _every_stripe_flow(co, monkeypatch) -> None:
    await _demo_records(co)
    await _held_balance(co, monkeypatch)
    await _paid_invoice_with_fees_and_refund(co)
    await _unmatched_payment_recorded(co)
    await _opening_balance_set(co)
    co.relay.add(payout("po_1", amount=5000, arrival="2026-03-12T00:00:00"))
    co.relay.balance_transactions.append(balance_txn("txn_radar", -150, "2026-03-06T03:00:00", kind="stripe_fee"))
    result = await sync(co, "journals")
    assert result.ok and result.created == 2, reasons(result)
    await _subscription_taken_over_and_billed(co, monkeypatch)


async def _rebuild_equals_stored(co) -> None:
    stored, trial = await _stored(co), await _trial_balance(co)
    r = await co.api.post("/ledger/rebuild", headers=co.headers)
    assert r.status_code == 200, r.text

    assert await _stored(co) == stored
    assert await _trial_balance(co) == trial


async def test_ledger_rebuild_equals_stored_after_every_stripe_flow(stripe_company, accounting_running,
                                                                    monkeypatch):
    co = stripe_company
    await _every_stripe_flow(co, monkeypatch)
    await _rebuild_equals_stored(co)


async def test_a_copy_restored_as_a_new_company_syncs_every_stripe_stream_without_posting_anything_twice(
        stripe_company, accounting_running, _data_dir, monkeypatch):
    """A restore mints a new company id and keeps the ledger as it was: once the original lets
    go of the Stripe account and the copy connects it, every sync finds what the books already
    hold (the payout's transfer among it) and posts nothing again, and the copy rebuilds to what
    it stores. The copy reads from the import-from day with no cursor, so the one record it adds
    is the March invoice the source's cursor had passed (it ran past the unmatched payment)."""
    from test_held_allocation_lifecycle import _backup, _restore_as_new, _work_in
    from stripe_connector_support import turned_on

    co = stripe_company
    await _every_stripe_flow(co, monkeypatch)
    copy = await _restore_as_new(co, await _backup(co))
    await _work_in(co, copy)
    co.relay.company_id = copy
    await turned_on(co)
    held = await _stored(co)

    for entity in ("orders", "subscriptions", "journals"):
        result = await sync(co, entity)
        assert result.ok, (entity, reasons(result))
    after = await _stored(co)
    assert {k: after[k] for k in held} == held
    assert set(after) - set(held) == {"doc:stripe:invoice:in_mar", "je:auto:doc:stripe:invoice:in_mar:fin"}
    await _rebuild_equals_stored(co)


async def test_a_refund_a_released_build_recorded_on_its_invoice_is_not_listed_again(stripe_company, accounting_running,
                                                                                   monkeypatch):
    """The released build kept no source key on the entry a Stripe refund posted: the refund's
    event carries its ledger name, the entry only the document and payment. After an upgrade the
    journals sync finds that entry and lists the refund's balance move as nothing to record, as it
    does for one this build posted, so following the list never counts the refund twice."""
    co = stripe_company
    await _held_balance(co, monkeypatch)
    await _paid_invoice_with_fees_and_refund(co)
    co.relay.balance_transactions.append({**balance_txn("txn_re_paid", -4000, "2026-03-05T10:00:00", kind="refund"),
                                          "source": "re_paid"})

    async def refunds_listed() -> list[str]:
        result = await sync(co, "journals")
        assert result.ok, reasons(result)
        return [e["label"] for e in result.attention if e["label"].startswith("refund")]

    async with co.engine.begin() as conn:
        released = await conn.execute(text(
            "UPDATE ledger SET metadata = (metadata::jsonb - 'source_key')::json WHERE company_id = :c"
            " AND event_type = 'acc.journal_entry.created' AND metadata ->> 'source_key' LIKE 'stripe-refund:re_paid:%'"),
            {"c": co.cid})
    assert released.rowcount == 1
    assert await refunds_listed() == []
