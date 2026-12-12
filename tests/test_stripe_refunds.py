# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A refund of an online payment is made in Stripe and delivered by Celerp Connect. Each
refund gives its money back from the payment it refunds, found by the payment's
reference, once, on the books the payment was recorded on; one Stripe reverses posts
its exact mirror once. A refund that cannot be applied yet (its company, invoice or
payment is not there, or it gives back more than is left of the payment) is kept,
whole, with the unmatched payments, and applies, in the order Stripe reported, when its
payment is recorded on its invoice. A refund Stripe undoes and later puts through again
gives the money back again, each time once. A System Recovery restore has Celerp Connect
deliver the payment, its refunds and its release again, which rebuilds the books
exactly. A payment Stripe holds the money for is never refunded, voided or deleted
here, until Stripe is disconnected: the payment is then no longer linked to Stripe,
for good, and is refunded or voided here like any other. A payment received through
Stripe was real, so it is never deleted."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text

from company_backup_support import token
from migration_support import auth, code_config, maker, real_client, real_engine  # noqa: F401
from test_company_reset_payments import (_PAYMENT, BOOKS, _Cloud, _harbor, _invoice, _paid, _pay_by_hand,
                                         _reset, _system_recovery, _unmatched)
from test_system_recovery_exact import _migration_history  # noqa: F401
from ui.i18n import refusal_text, t

pytestmark = pytest.mark.asyncio

_REFUND = ("company_id", "entity_id", "reference", "refund_id", "cycle", "transition", "amount_minor",
           "currency", "occurred_at", "context", "delivery_id")
_RELEASE = ("company_id", "entity_id", "reference", "released_at", "delivery_id")
_FEES = ("company_id", "entity_id", "reference", "fees", "occurred_at", "delivery_id")
PAID_AT = datetime(2026, 9, 1, 9, 0, tzinfo=timezone.utc)
STRIPE_OWNED = "This payment was received through Stripe, so it can only be refunded or reversed in Stripe."


def _at(hours: int) -> datetime:
    return PAID_AT + timedelta(hours=hours)


class _RefundCloud(_Cloud):
    """Celerp Connect delivering payments and the changes to their refunds as one stream,
    each until the installation acknowledges it."""

    def refund(self, company_id, entity_id: str, refund_id: str, amount_minor: int, occurred_at: datetime, *,
               reference: str = "pi_1", transition: str = "applied", cycle: int = 1, books=BOOKS) -> None:
        self.deliveries.append({"kind": "refund", "company_id": str(company_id), "entity_id": entity_id,
                                "reference": reference, "refund_id": refund_id, "cycle": cycle,
                                "transition": transition,
                                "amount_minor": amount_minor, "currency": "usd",
                                "occurred_at": occurred_at.isoformat(), "context": books,
                                "delivery_id": str(uuid.uuid4()), "acked": False})

    def release(self, company_id, entity_id: str, released_at: datetime, *, reference: str = "pi_1") -> None:
        """Stripe was disconnected: the payment is no longer linked to it."""
        self.deliveries.append({"kind": "release", "company_id": str(company_id), "entity_id": entity_id,
                                "reference": reference, "released_at": released_at.isoformat(),
                                "delivery_id": str(uuid.uuid4()), "acked": False})

    def fees(self, company_id, entity_id: str, transaction_id: str, occurred_at: datetime, *,
             processor_minor: int, platform_minor: int, reference: str = "pi_1", currency: str = "usd") -> None:
        """Stripe reported the fees actually taken (or returned) on one balance transaction."""
        self.deliveries.append({"kind": "fees", "company_id": str(company_id), "entity_id": entity_id,
                                "reference": reference, "occurred_at": occurred_at.isoformat(),
                                "fees": {"version": 1, "currency": currency, "transaction_id": transaction_id,
                                         "processor_minor": processor_minor, "platform_minor": platform_minor,
                                         "other_minor": 0, "total_minor": processor_minor + platform_minor},
                                "delivery_id": str(uuid.uuid4()), "acked": False})

    async def deliver(self) -> None:
        for d in [d for d in self.deliveries if not d["acked"]]:
            d["acked"] = await _deliver_one(d)


async def _deliver_one(d: dict) -> bool:
    """Deliver *d* through the gateway as Celerp Connect does; whether it was acknowledged."""
    from celerp.gateway.client import GatewayClient
    gateway = GatewayClient(gateway_token="t", instance_id="i", gateway_url="wss://relay.invalid/ws")
    gateway._ws = object()
    acked = []

    async def send(ws, message):
        assert message["type"] == "event.ack"
        acked.append(message["payload"]["delivery_id"])
    gateway._send = send
    if d.get("kind") == "refund":
        await gateway._handle_invoice_refund({k: v for k, v in d.items() if k in _REFUND})
    elif d.get("kind") == "fees":
        await gateway._handle_invoice_fees({k: v for k, v in d.items() if k in _FEES})
    elif d.get("kind") == "release":
        await gateway._handle_invoice_payment_release({k: v for k, v in d.items() if k in _RELEASE})
    else:
        await gateway._handle_invoice_payment({k: v for k, v in d.items() if k in _PAYMENT})
    return acked == [d["delivery_id"]]


async def _paid_invoice(engine, client, monkeypatch, *, reference: str = "pi_1"):
    """A company whose invoice of 1,070.00 USD a customer paid online."""
    boss, a, b = await _harbor(engine)
    invoice = await _invoice(client, engine, boss, a)
    cloud = _RefundCloud(monkeypatch, engine)
    cloud.pay(a, invoice, reference, paid_at=PAID_AT, books=BOOKS)
    await cloud.deliver()
    assert await _paid(engine, invoice) == [(reference, 1070.0)]
    return boss, a, b, invoice, cloud


async def _doc(engine, entity_id) -> dict:
    async with maker(engine)() as s:
        return await s.scalar(text("SELECT state FROM projections WHERE entity_id = :e"), {"e": entity_id})


async def _books(engine, entity_id) -> dict[str, Decimal]:
    """Net debit per account across the posted journal entries of the invoice's
    payments, its refunds and their reversals."""
    async with maker(engine)() as s:
        entries = (await s.scalars(text("SELECT state FROM projections WHERE entity_id LIKE :j"),
                                   {"j": f"je:auto:{entity_id}:pay%"})).all()
    net: dict[str, Decimal] = {}
    for je in entries:
        if je.get("status") != "posted":
            continue
        for line in je.get("entries", []):
            net[line["account"]] = (net.get(line["account"], Decimal(0)) + Decimal(str(line.get("debit") or 0))
                                    - Decimal(str(line.get("credit") or 0)))
    return {k: v for k, v in net.items() if v}


async def _journal(engine, entity_id) -> list[tuple[str, str]]:
    """(journal entry, day) of the invoice's payment, refunds and reversals."""
    async with maker(engine)() as s:
        return sorted((r[0], str(r[1].get("ts"))[:10]) for r in (await s.execute(text(
            "SELECT entity_id, state FROM projections WHERE entity_id LIKE :j"),
            {"j": f"je:auto:{entity_id}:pay%"})).all())


async def _ar_account(engine, entity_id) -> str:
    async with maker(engine)() as s:
        je = await s.scalar(text("SELECT state FROM projections WHERE entity_id = :j"),
                            {"j": f"je:auto:{entity_id}:pay:0"})
    return next(line["account"] for line in je["entries"] if line.get("credit"))


async def _kept_refunds(engine) -> list[tuple]:
    async with maker(engine)() as s:
        return [tuple(r) for r in (await s.execute(text(
            "SELECT refund_id, cycle, transition, reference, amount_minor, former_company, document "
            "FROM unmatched_refunds ORDER BY occurred_at, refund_id, cycle, transition"))).all()]


async def _ledger(engine, entity_id) -> list[str]:
    async with maker(engine)() as s:
        return list((await s.scalars(text(
            "SELECT event_type FROM ledger WHERE entity_id = :e OR entity_id LIKE :j ORDER BY id"),
            {"e": entity_id, "j": f"je:auto:{entity_id}:%"})).all())


def _payment(doc: dict) -> dict:
    return next(p for p in doc["payments"] if p.get("reference") == "pi_1")


async def _assert_books(engine, entity_id, *, refunded: str) -> None:
    """The invoice and its books once *refunded* of its 1,070.00 payment is given back."""
    ar = await _ar_account(engine, entity_id)
    left = Decimal("1070") - Decimal(refunded)
    doc = await _doc(engine, entity_id)
    assert Decimal(str(_payment(doc).get("refunded") or 0)) == Decimal(refunded)
    assert Decimal(str(doc["amount_paid"])) == left
    assert Decimal(str(doc["amount_outstanding"])) == Decimal(refunded)
    assert await _books(engine, entity_id) == ({"1111": left, ar: -left} if left else {})


# ── One refund, applied once ─────────────────────────────────────────────────

async def test_a_refund_delivered_twice_is_applied_once(real_engine, real_client, monkeypatch):
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.refund(a, invoice, "re_1", 20000, _at(1))
    await cloud.deliver()
    cloud.deliveries[-1]["acked"] = False  # the acknowledgement was lost
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    await _assert_books(real_engine, invoice, refunded="200")
    assert (await _ledger(real_engine, invoice)).count("doc.payment.refunded") == 1
    assert await _kept_refunds(real_engine) == []


async def test_two_partial_refunds_each_give_back_their_share(real_engine, real_client, monkeypatch):
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.refund(a, invoice, "re_1", 20000, _at(1))
    cloud.refund(a, invoice, "re_2", 30000, _at(30))
    await cloud.deliver()

    await _assert_books(real_engine, invoice, refunded="500")
    assert await _journal(real_engine, invoice) == [
        (f"je:auto:{invoice}:pay:0", "2026-09-01"),
        (f"je:auto:{invoice}:payrefund:refund_0_0", "2026-09-01"),
        (f"je:auto:{invoice}:payrefund:refund_0_1", "2026-09-02")]


async def test_refunds_made_in_stripe_while_disconnected_arrive_weeks_later_into_exact_books(
        real_engine, real_client, monkeypatch):
    """Refunds made in Stripe while the company was disconnected reach Celerp when it
    reconnects the same Stripe account: weeks after the payment, one of them already
    failed and reversed, each dated when it happened."""
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.refund(a, invoice, "re_1", 20000, _at(24 * 20))
    cloud.refund(a, invoice, "re_2", 30000, _at(24 * 21))
    cloud.refund(a, invoice, "re_2", 30000, _at(24 * 23), transition="reversed")
    cloud.refund(a, invoice, "re_3", 5000, _at(24 * 22))
    await cloud.deliver()
    for d in cloud.deliveries:  # reconnecting again finds the same refunds
        d["acked"] = False
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    await _assert_books(real_engine, invoice, refunded="250")
    assert await _kept_refunds(real_engine) == []
    assert await _journal(real_engine, invoice) == [
        (f"je:auto:{invoice}:pay:0", "2026-09-01"),
        (f"je:auto:{invoice}:payrefund:refund_0_0", "2026-09-21"),
        (f"je:auto:{invoice}:payrefund:refund_0_1", "2026-09-22"),
        (f"je:auto:{invoice}:payrefund:refund_0_2", "2026-09-23"),
        (f"je:auto:{invoice}:payrefundrev:refund_0_1", "2026-09-24")]
    assert (await _ledger(real_engine, invoice)).count("doc.payment.refunded") == 3


async def test_a_refund_is_dated_and_posted_on_the_books_its_payment_was_recorded_on(
        real_engine, real_client, monkeypatch):
    from test_company_reset_payments import _company_settings
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    await _company_settings(real_engine, a, timezone="Pacific/Kiritimati", stripe_deposit_account="1112")
    cloud.refund(a, invoice, "re_1", 20000, datetime(2026, 9, 3, 23, 0, tzinfo=timezone.utc))
    await cloud.deliver()

    await _assert_books(real_engine, invoice, refunded="200")  # back from 1111, not 1112
    assert (f"je:auto:{invoice}:payrefund:refund_0_0", "2026-09-03") in await _journal(real_engine, invoice)


async def test_a_refund_larger_than_what_is_left_of_the_payment_is_kept_whole_and_not_cut_down(
        real_engine, real_client, monkeypatch):
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.refund(a, invoice, "re_1", 100000, _at(1))
    cloud.refund(a, invoice, "re_2", 10000, _at(2))
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    await _assert_books(real_engine, invoice, refunded="1000")
    assert await _kept_refunds(real_engine) == [("re_2", 1, "applied", "pi_1", 10000, str(a), invoice)]


# ── A refund Stripe reverses ─────────────────────────────────────────────────

async def test_a_refund_reversed_after_it_was_applied_restores_the_payment_once(
        real_engine, real_client, monkeypatch):
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.refund(a, invoice, "re_1", 20000, _at(1))
    cloud.refund(a, invoice, "re_1", 20000, _at(5), transition="reversed")
    await cloud.deliver()
    cloud.deliveries[-1]["acked"] = False
    await cloud.deliver()  # the reversal again

    await _assert_books(real_engine, invoice, refunded="0")
    doc = await _doc(real_engine, invoice)
    assert doc["status"] == "paid" and _payment(doc)["status"] == "active"
    assert (await _ledger(real_engine, invoice)).count("doc.payment.refund_reversed") == 1
    assert (f"je:auto:{invoice}:payrefundrev:refund_0_0", "2026-09-01") in await _journal(real_engine, invoice)
    assert await _kept_refunds(real_engine) == []


async def test_a_reversal_of_a_refund_never_applied_changes_nothing_until_the_refund_arrives(
        real_engine, real_client, monkeypatch):
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    before = await _ledger(real_engine, invoice)
    cloud.refund(a, invoice, "re_1", 20000, _at(5), transition="reversed")
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    assert await _ledger(real_engine, invoice) == before
    await _assert_books(real_engine, invoice, refunded="0")
    assert await _kept_refunds(real_engine) == [("re_1", 1, "reversed", "pi_1", 20000, str(a), invoice)]

    cloud.refund(a, invoice, "re_1", 20000, _at(1))  # the refund it reverses, delivered late
    await cloud.deliver()

    await _assert_books(real_engine, invoice, refunded="0")
    assert await _kept_refunds(real_engine) == []


async def test_a_refund_undone_and_put_through_again_gives_the_money_back_each_time_once(
        real_engine, real_client, monkeypatch):
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.refund(a, invoice, "re_1", 20000, _at(1))
    cloud.refund(a, invoice, "re_1", 20000, _at(2), transition="reversed")
    cloud.refund(a, invoice, "re_1", 20000, _at(3), cycle=2)
    await cloud.deliver()
    for d in cloud.deliveries:  # delivered again: nothing changes
        d["acked"] = False
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries) and await _kept_refunds(real_engine) == []
    await _assert_books(real_engine, invoice, refunded="200")
    ledger = await _ledger(real_engine, invoice)
    assert ledger.count("doc.payment.refunded") == 2 and ledger.count("doc.payment.refund_reversed") == 1

    cloud.refund(a, invoice, "re_1", 20000, _at(4), transition="reversed", cycle=2)
    await cloud.deliver()

    await _assert_books(real_engine, invoice, refunded="0")
    assert (await _ledger(real_engine, invoice)).count("doc.payment.refund_reversed") == 2


async def test_a_reversal_waits_for_the_refund_of_its_own_cycle(real_engine, real_client, monkeypatch):
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.refund(a, invoice, "re_1", 20000, _at(1))
    cloud.refund(a, invoice, "re_1", 20000, _at(4), transition="reversed", cycle=2)
    await cloud.deliver()

    await _assert_books(real_engine, invoice, refunded="200")
    assert await _kept_refunds(real_engine) == [("re_1", 2, "reversed", "pi_1", 20000, str(a), invoice)]


async def test_a_refund_with_no_time_it_happened_is_kept_not_posted(real_engine, real_client, monkeypatch):
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    before = await _ledger(real_engine, invoice)
    cloud.refund(a, invoice, "re_1", 20000, _at(1))
    cloud.deliveries[-1]["occurred_at"] = None
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    assert await _ledger(real_engine, invoice) == before
    assert await _kept_refunds(real_engine) == [("re_1", 1, "applied", "pi_1", 20000, str(a), invoice)]


# ── Kept until its payment is on its invoice ─────────────────────────────────

async def test_a_refund_for_a_company_that_no_longer_exists_is_kept_with_its_payment(
        real_engine, real_client, monkeypatch):
    boss, a, b = await _harbor(real_engine)
    invoice = await _invoice(real_client, real_engine, boss, a)
    cloud = _RefundCloud(monkeypatch, real_engine)
    assert (await _reset(real_client, real_engine, boss, a)).status_code == 200
    cloud.pay(a, invoice, "pi_1", paid_at=PAID_AT, books=BOOKS)
    cloud.refund(a, invoice, "re_1", 20000, _at(1))
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    assert await _unmatched(real_engine) == [("pi_1", 107000, "USD", str(a), invoice)]
    assert await _kept_refunds(real_engine) == [("re_1", 1, "applied", "pi_1", 20000, str(a), invoice)]


async def test_a_refund_kept_for_another_company_or_invoice_never_applies_to_a_payment_of_its_reference(
        real_engine, real_client, monkeypatch):
    boss, a, b = await _harbor(real_engine)
    invoice = await _invoice(real_client, real_engine, boss, a)
    other = await _invoice(real_client, real_engine, boss, a)
    cloud = _RefundCloud(monkeypatch, real_engine)
    cloud.refund(b, invoice, "re_b", 20000, _at(1))
    cloud.refund(a, other, "re_other", 30000, _at(2))
    await cloud.deliver()

    cloud.pay(a, invoice, "pi_1", paid_at=PAID_AT, books=BOOKS)
    await cloud.deliver()

    await _assert_books(real_engine, invoice, refunded="0")
    assert sorted(r[0] for r in await _kept_refunds(real_engine)) == ["re_b", "re_other"]


async def test_refunds_delivered_before_their_payment_apply_in_order_when_it_is_recorded(
        real_engine, real_client, monkeypatch):
    boss, a, b = await _harbor(real_engine)
    invoice = await _invoice(real_client, real_engine, boss, a)
    cloud = _RefundCloud(monkeypatch, real_engine)
    cloud.refund(a, invoice, "re_b", 30000, _at(30))
    cloud.refund(a, invoice, "re_a", 20000, _at(1))
    await cloud.deliver()
    assert len(await _kept_refunds(real_engine)) == 2 and await _paid(real_engine, invoice) == []

    cloud.pay(a, invoice, "pi_1", paid_at=PAID_AT, books=BOOKS)
    await cloud.deliver()

    await _assert_books(real_engine, invoice, refunded="500")
    assert await _kept_refunds(real_engine) == []
    async with maker(real_engine)() as s:
        refunds = [(r["refund_id"], r["refund_number"]) for r in (await s.scalars(text(
            "SELECT data FROM ledger WHERE entity_id = :e AND event_type = 'doc.payment.refunded' ORDER BY id"),
            {"e": invoice})).all()]
    assert refunds == [("re_a", 0), ("re_b", 1)]


async def test_a_reset_and_recovery_replays_the_payment_then_its_refunds_into_exact_books(
        tmp_path, monkeypatch, code_config, real_engine, real_client):
    from celerp.services import backup_export, backup_import
    _system_recovery(tmp_path, monkeypatch)
    boss, a, b = await _harbor(real_engine)
    invoice = await _invoice(real_client, real_engine, boss, a)
    cloud = _RefundCloud(monkeypatch, real_engine)
    source = await backup_export.export_full()
    try:
        cloud.pay(a, invoice, "pi_1", paid_at=PAID_AT, books=BOOKS)
        cloud.refund(a, invoice, "re_1", 20000, _at(1))
        cloud.refund(a, invoice, "re_2", 30000, _at(2))
        cloud.refund(a, invoice, "re_2", 30000, _at(3), transition="reversed")
        await cloud.deliver()
        await _assert_books(real_engine, invoice, refunded="200")
        books, journal = await _books(real_engine, invoice), await _journal(real_engine, invoice)

        assert (await _reset(real_client, real_engine, boss, a)).status_code == 200
        cloud.refund(a, invoice, "re_3", 10000, _at(4))  # the company is gone: kept
        await cloud.deliver()
        assert await _kept_refunds(real_engine) == [("re_3", 1, "applied", "pi_1", 10000, str(a), invoice)]

        result = await backup_import.run_recovery(source)
    finally:
        source.unlink(missing_ok=True)
    assert result.ok is True, result.error
    assert await _paid(real_engine, invoice) == []

    await cloud.deliver()  # Cloud delivers the payment and its refunds again, in order

    assert all(d["acked"] for d in cloud.deliveries)
    await _assert_books(real_engine, invoice, refunded="300")
    assert await _kept_refunds(real_engine) == [] and await _unmatched(real_engine) == []
    assert set(journal) <= set(await _journal(real_engine, invoice))
    after_books, after_journal, after_ledger = (await _books(real_engine, invoice), await _journal(
        real_engine, invoice), await _ledger(real_engine, invoice))
    assert after_books["1111"] == books["1111"] - Decimal("100")

    for d in cloud.deliveries:  # and again: nothing changes
        d["acked"] = False
    await cloud.deliver()
    assert await _books(real_engine, invoice) == after_books
    assert await _journal(real_engine, invoice) == after_journal
    assert await _ledger(real_engine, invoice) == after_ledger


# ── Stripe holds the money ───────────────────────────────────────────────────

def _remove_payment(client, tok, eid, action):
    if action == "refund":
        return client.post(f"/docs/{eid}/refund", headers=tok, json={
            "payment_index": 0, "amount": 100.0, "payment_date": "2026-09-05"})
    if action == "void":
        return client.post(f"/docs/{eid}/void-payment", headers=tok, json={"payment_index": 0})
    return client.delete(f"/docs/{eid}/payments/0", headers=tok)


@pytest.mark.parametrize("action", ["refund", "void", "delete"])
async def test_a_stripe_payment_refunded_in_stripe_still_cannot_be_refunded_voided_or_deleted_here(
        real_engine, real_client, monkeypatch, action):
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.refund(a, invoice, "re_1", 20000, _at(1))
    await cloud.deliver()
    before, events = await _doc(real_engine, invoice), await _ledger(real_engine, invoice)

    r = await _remove_payment(real_client, auth(await token(real_engine, boss, a)), invoice, action)

    assert r.status_code == 422 and r.json()["detail"]["message"] == STRIPE_OWNED
    assert await _doc(real_engine, invoice) == before and await _ledger(real_engine, invoice) == events


# ── Stripe is disconnected: the payment is no longer linked to it ────────────

RELEASED_AT = datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)


async def _notices(engine, company_id, entity_id) -> list[tuple[str, str]]:
    async with maker(engine)() as s:
        return [tuple(r) for r in (await s.execute(text(
            "SELECT title, priority FROM notifications WHERE company_id = :c AND action_url = :u"),
            {"c": company_id, "u": f"/docs/{entity_id}"})).all()]


async def _held_by(client, engine, boss, company, entity_id) -> list:
    r = await client.get(f"/docs/{entity_id}", headers=auth(await token(engine, boss, company)))
    assert r.status_code == 200, r.text
    return [p.get("held_by") for p in r.json()["payments"]]


@pytest.mark.parametrize("action", ["refund", "void"])
async def test_a_released_payment_is_refunded_or_voided_here(real_engine, real_client, monkeypatch, action):
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    assert await _held_by(real_client, real_engine, boss, a, invoice) == ["stripe"]
    cloud.release(a, invoice, RELEASED_AT)
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    assert _payment(await _doc(real_engine, invoice))["stripe_released_at"] == RELEASED_AT.isoformat()
    assert await _held_by(real_client, real_engine, boss, a, invoice) == [None]

    r = await _remove_payment(real_client, auth(await token(real_engine, boss, a)), invoice, action)

    assert r.status_code == 200, r.text
    if action == "refund":
        await _assert_books(real_engine, invoice, refunded="100")
    else:
        doc = await _doc(real_engine, invoice)
        assert doc["amount_paid"] == 0 and doc["amount_outstanding"] == 1070.0
        assert await _books(real_engine, invoice) == {}


# ── A payment received through Stripe was real, so it is never deleted ───────

KEPT = t("error.stripe_receipt_kept")


async def _released_receipt(engine, client, monkeypatch, tmp_path):
    boss, a, b, invoice, cloud = await _paid_invoice(engine, client, monkeypatch)
    cloud.release(a, invoice, RELEASED_AT)
    await cloud.deliver()
    return boss, a, invoice, KEPT


async def _connected_receipt(engine, client, monkeypatch, tmp_path):
    boss, a, b, invoice, cloud = await _paid_invoice(engine, client, monkeypatch)
    return boss, a, invoice, STRIPE_OWNED


async def _legacy_receipt(engine, client, monkeypatch, tmp_path):
    """Paid on a page opened before payment pages carried their books: the company's
    to manage from the start."""
    boss, a, b = await _harbor(engine)
    invoice = await _invoice(client, engine, boss, a)
    cloud = _RefundCloud(monkeypatch, engine)
    cloud.pay(a, invoice, "pi_1", paid_at=PAID_AT, books=None)
    cloud.deliveries[-1]["managed"] = False
    await cloud.deliver()
    assert await _paid(engine, invoice) == [("pi_1", 1070.0)]
    return boss, a, invoice, KEPT


async def _recovered_receipt(engine, client, monkeypatch, tmp_path):
    """Recorded again after a System Recovery restore, then released."""
    from celerp.services import backup_export, backup_import
    _system_recovery(tmp_path, monkeypatch)
    boss, a, b = await _harbor(engine)
    invoice = await _invoice(client, engine, boss, a)
    cloud = _RefundCloud(monkeypatch, engine)
    source = await backup_export.export_full()
    try:
        assert (await _reset(client, engine, boss, a)).status_code == 200
        cloud.pay(a, invoice, "pi_1", paid_at=PAID_AT, books=BOOKS)
        cloud.release(a, invoice, RELEASED_AT)
        await cloud.deliver()
        result = await backup_import.run_recovery(source)
    finally:
        source.unlink(missing_ok=True)
    assert result.ok is True, result.error
    cloud.deliveries[0]["acked"] = False  # Cloud delivers the payment again
    await cloud.deliver()
    assert await _paid(engine, invoice) == [("pi_1", 1070.0)]
    assert _payment(await _doc(engine, invoice))["stripe_released_at"] == RELEASED_AT.isoformat()
    return boss, a, invoice, KEPT


RECEIPTS = {"connected": _connected_receipt, "released": _released_receipt, "legacy": _legacy_receipt,
            "recovered": _recovered_receipt}


async def _delete_event(engine, company_id, entity_id):
    """Delete the payment by emitting the event itself, as any writer could."""
    from fastapi import HTTPException

    from celerp.events.engine import emit_event
    async with maker(engine)() as s:
        try:
            await emit_event(s, company_id=company_id, entity_id=entity_id, entity_type="doc",
                             event_type="doc.payment.deleted",
                             data={"payment_index": 0, "tombstone": True, "ts": "2026-09-01"},
                             actor_id=None, location_id=None, source="api", idempotency_key="delete-pi_1")
        except HTTPException as refused:
            await s.rollback()
            return refused.status_code, refusal_text(refused.detail)
        await s.commit()
        return 200, None


@pytest.mark.parametrize("writer", ["route", "event"])
@pytest.mark.parametrize("receipt", list(RECEIPTS))
async def test_a_payment_received_through_stripe_is_never_deleted(
        tmp_path, monkeypatch, code_config, real_engine, real_client, receipt, writer):
    boss, a, invoice, detail = await RECEIPTS[receipt](real_engine, real_client, monkeypatch, tmp_path)
    before, events = await _doc(real_engine, invoice), await _ledger(real_engine, invoice)

    if writer == "route":
        r = await _remove_payment(real_client, auth(await token(real_engine, boss, a)), invoice, "delete")
        refused = (r.status_code, r.json().get("detail"))
    else:
        refused = await _delete_event(real_engine, a, invoice)

    assert (refused[0], refusal_text(refused[1])) == (422, detail)
    assert await _doc(real_engine, invoice) == before and await _ledger(real_engine, invoice) == events


async def test_the_owner_is_told_once_that_a_payment_is_no_longer_linked_to_stripe(
        real_engine, real_client, monkeypatch):
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.release(a, invoice, RELEASED_AT)
    await cloud.deliver()
    cloud.deliveries[-1]["acked"] = False  # the acknowledgement was lost
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    assert (await _ledger(real_engine, invoice)).count("doc.payment.stripe_released") == 1
    assert await _notices(real_engine, a, invoice) == [("A payment is no longer linked to Stripe", "high")]


async def test_a_refund_stripe_reports_for_a_released_payment_is_kept_not_posted(
        real_engine, real_client, monkeypatch):
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.release(a, invoice, RELEASED_AT)
    await cloud.deliver()
    before = await _ledger(real_engine, invoice)
    cloud.refund(a, invoice, "re_1", 20000, _at(24 * 10))
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    assert await _ledger(real_engine, invoice) == before
    await _assert_books(real_engine, invoice, refunded="0")
    assert await _kept_refunds(real_engine) == [("re_1", 1, "applied", "pi_1", 20000, str(a), invoice)]


async def test_a_release_for_a_payment_not_recorded_yet_waits_for_it(real_engine, real_client, monkeypatch):
    boss, a, b = await _harbor(real_engine)
    invoice = await _invoice(real_client, real_engine, boss, a)
    cloud = _RefundCloud(monkeypatch, real_engine)
    cloud.release(a, invoice, RELEASED_AT)
    await cloud.deliver()
    assert [d["acked"] for d in cloud.deliveries] == [False]

    cloud.pay(a, invoice, "pi_1", paid_at=PAID_AT, books=BOOKS)
    await cloud.deliver()  # the payment lands; the release is still waiting
    assert [d["acked"] for d in cloud.deliveries] == [False, True]
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    assert _payment(await _doc(real_engine, invoice))["stripe_released_at"] == RELEASED_AT.isoformat()
    assert await _held_by(real_client, real_engine, boss, a, invoice) == [None]


async def test_a_release_of_a_payment_kept_unmatched_applies_when_the_payment_lands_after_its_earlier_refunds(
        tmp_path, monkeypatch, code_config, real_engine, real_client):
    from celerp.services import backup_export, backup_import
    _system_recovery(tmp_path, monkeypatch)
    boss, a, b = await _harbor(real_engine)
    invoice = await _invoice(real_client, real_engine, boss, a)
    cloud = _RefundCloud(monkeypatch, real_engine)
    source = await backup_export.export_full()
    try:
        assert (await _reset(real_client, real_engine, boss, a)).status_code == 200
        cloud.pay(a, invoice, "pi_1", paid_at=PAID_AT, books=BOOKS)
        cloud.refund(a, invoice, "re_1", 20000, _at(1))
        cloud.release(a, invoice, RELEASED_AT)
        cloud.refund(a, invoice, "re_9", 5000, _at(24 * 12))  # after the release: never posted
        await cloud.deliver()
        assert all(d["acked"] for d in cloud.deliveries)
        async with maker(real_engine)() as s:
            assert await s.scalar(text("SELECT released_at FROM unmatched_payments")) == RELEASED_AT
        result = await backup_import.run_recovery(source)
    finally:
        source.unlink(missing_ok=True)
    assert result.ok is True, result.error

    cloud.deliveries[0]["acked"] = False  # Cloud delivers the payment again
    await cloud.deliver()

    assert await _unmatched(real_engine) == []
    assert _payment(await _doc(real_engine, invoice))["stripe_released_at"] == RELEASED_AT.isoformat()
    assert (await _ledger(real_engine, invoice)).count("doc.payment.stripe_released") == 1
    await _assert_books(real_engine, invoice, refunded="200")
    assert await _kept_refunds(real_engine) == [("re_9", 1, "applied", "pi_1", 5000, str(a), invoice)]


async def test_paid_refunded_in_stripe_disconnected_refunded_here_then_reconnected_counts_each_refund_once(
        tmp_path, monkeypatch, code_config, real_engine, real_client):
    """A payment is refunded in part in Stripe, Stripe is disconnected, the rest is
    refunded here, a System Recovery restore replays everything, and the same Stripe
    account is reconnected: every refund counts once."""
    from celerp.services import backup_export, backup_import
    _system_recovery(tmp_path, monkeypatch)
    boss, a, b = await _harbor(real_engine)
    invoice = await _invoice(real_client, real_engine, boss, a)
    cloud = _RefundCloud(monkeypatch, real_engine)
    source = await backup_export.export_full()
    try:
        cloud.pay(a, invoice, "pi_1", paid_at=PAID_AT, books=BOOKS)
        cloud.refund(a, invoice, "re_1", 20000, _at(1))
        cloud.release(a, invoice, RELEASED_AT)
        await cloud.deliver()
        r = await _remove_payment(real_client, auth(await token(real_engine, boss, a)), invoice, "refund")
        assert r.status_code == 200, r.text
        await _assert_books(real_engine, invoice, refunded="300")
        books, ledger = await _books(real_engine, invoice), await _ledger(real_engine, invoice)

        for d in cloud.deliveries:  # the same Stripe account is reconnected
            d["acked"] = False
        cloud.refund(a, invoice, "re_9", 5000, _at(24 * 12))  # refunded in Stripe after the release
        await cloud.deliver()
        assert all(d["acked"] for d in cloud.deliveries)
        assert await _books(real_engine, invoice) == books and await _ledger(real_engine, invoice) == ledger
        assert await _kept_refunds(real_engine) == [("re_9", 1, "applied", "pi_1", 5000, str(a), invoice)]

        result = await backup_import.run_recovery(source)
    finally:
        source.unlink(missing_ok=True)
    assert result.ok is True, result.error
    for d in cloud.deliveries:  # Cloud delivers the payment, its refunds and its release again, in order
        d["acked"] = False
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    await _assert_books(real_engine, invoice, refunded="200")
    assert _payment(await _doc(real_engine, invoice))["stripe_released_at"] == RELEASED_AT.isoformat()
    assert await _held_by(real_client, real_engine, boss, a, invoice) == [None]
    r = await _remove_payment(real_client, auth(await token(real_engine, boss, a)), invoice, "refund")
    assert r.status_code == 200, r.text
    await _assert_books(real_engine, invoice, refunded="300")
    assert await _books(real_engine, invoice) == books


async def test_a_delivery_that_names_no_release_is_not_acknowledged(real_engine, real_client, monkeypatch):
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    for change in ({"reference": ""}, {"released_at": "yesterday"}, {"released_at": "2026-09-10T09:00:00"},
                   {"company_id": ""}, {"entity_id": 5}):
        cloud.release(a, invoice, RELEASED_AT)
        cloud.deliveries[-1].update(change)
    before = await _ledger(real_engine, invoice)

    await cloud.deliver()

    assert [d["acked"] for d in cloud.deliveries[1:]] == [False] * 5
    assert await _ledger(real_engine, invoice) == before


async def test_the_gateway_hands_a_release_to_the_release_intake_and_says_it_records_them(monkeypatch):
    from celerp.gateway.client import GatewayClient
    received = []

    async def receive(payload):
        received.append(payload)
        return True
    monkeypatch.setattr("celerp.services.payments.receive_release", receive)
    gateway = GatewayClient(gateway_token="t", instance_id="i", gateway_url="wss://relay.invalid/ws")

    await gateway._dispatch({"type": "invoice.payment_release", "payload": {"reference": "pi_1"}})
    await asyncio.gather(*gateway._bg_tasks)

    assert received == [{"reference": "pi_1"}]
    assert "invoice.payment_release" in GatewayClient._DELIVERIES


# ── Given back on the books the payment was recorded on ──────────────────────

THB_BOOKS = {"deposit_account": "1111", "timezone": "UTC", "base_currency": "THB", "rate": "35.5"}
NO_BOOKS = ("Celerp cannot tell which books this Stripe payment was recorded on, so it cannot be refunded or "
            "voided here. Record the refund with a journal entry instead.")


async def _settings(engine, company_id, **changes) -> None:
    async with maker(engine)() as s:
        settings = await s.scalar(text("SELECT settings FROM companies WHERE id = :c"), {"c": company_id})
        await s.execute(text("UPDATE companies SET settings = CAST(:s AS json) WHERE id = :c"),
                        {"s": json.dumps({**(settings or {}), **changes}), "c": company_id})
        await s.commit()


async def _rewrite_payment(engine, entity_id, change) -> None:
    """Apply *change* to the payment as the ledger recorded it and as the document shows it."""
    async with maker(engine)() as s:
        event_id, data = (await s.execute(text(
            "SELECT id, data FROM ledger WHERE entity_id = :e AND event_type = 'doc.payment.received'"),
            {"e": entity_id})).one()
        state = await s.scalar(text("SELECT state FROM projections WHERE entity_id = :e"), {"e": entity_id})
        change(data)
        change(state["payments"][0])
        await s.execute(text("UPDATE projections SET state = CAST(:s AS json) WHERE entity_id = :e"),
                        {"s": json.dumps(state), "e": entity_id})
        await s.execute(text("UPDATE ledger SET data = CAST(:d AS json) WHERE id = :i"),
                        {"d": json.dumps(data), "i": event_id})
        await s.commit()


def _as_released_before(payment: dict) -> None:
    """A payment as Celerp recorded it before payments kept their books: no books and,
    from an online payment, no rate of its own."""
    payment.pop("books", None)
    payment.pop("conversion_rate", None)


async def _doc_rate(engine, entity_id, rate) -> None:
    async with maker(engine)() as s:
        state = await s.scalar(text("SELECT state FROM projections WHERE entity_id = :e"), {"e": entity_id})
        await s.execute(text("UPDATE projections SET state = CAST(:s AS json) WHERE entity_id = :e"),
                        {"s": json.dumps({**state, "conversion_rate": rate}), "e": entity_id})
        await s.commit()


async def _released_in_baht(engine, client, monkeypatch, *, older: bool = False):
    """A company keeping its books in THB whose USD invoice of 1,070.00, at 35.5, a
    customer paid online; Stripe was then disconnected."""
    boss, a, b = await _harbor(engine)
    await _settings(engine, a, currency="THB")
    invoice = await _invoice(client, engine, boss, a, conversion_rate=35.5)
    cloud = _RefundCloud(monkeypatch, engine)
    cloud.pay(a, invoice, "pi_1", paid_at=PAID_AT, books=THB_BOOKS)
    cloud.release(a, invoice, RELEASED_AT)
    await cloud.deliver()
    assert all(d["acked"] for d in cloud.deliveries)
    if older:
        await _rewrite_payment(engine, invoice, _as_released_before)
    ar = await _ar_account(engine, invoice)
    assert await _books(engine, invoice) == {"1111": Decimal("37985"), ar: Decimal("-37985")}
    return boss, a, invoice, ar


async def _give_back(client, engine, boss, company_id, invoice):
    tok = auth(await token(engine, boss, company_id))
    refunded = await client.post(f"/docs/{invoice}/refund", headers=tok, json={
        "payment_index": 0, "amount": 100.0, "payment_date": "2026-09-20"})
    voided = await client.post(f"/docs/{invoice}/void-payment", headers=tok,
                               json={"payment_index": 0, "refund_date": "2026-09-21"})
    return refunded, voided


@pytest.mark.parametrize("older", [False, True], ids=["kept", "read_from_its_entry"])
async def test_a_released_payment_is_given_back_on_the_books_it_was_recorded_on(
        real_engine, real_client, monkeypatch, older):
    boss, a, invoice, ar = await _released_in_baht(real_engine, real_client, monkeypatch, older=older)
    # The company now deposits online payments elsewhere. A payment that kept its books
    # also finds the company keeping them in JPY, which has no cents, and the invoice at
    # another rate; an older one is read from its entry, which the ledger keeps in the
    # company's currency, so that currency is the one it was posted in.
    if older:
        await _settings(real_engine, a, stripe_deposit_account="1112")
    else:
        await _settings(real_engine, a, currency="JPY", stripe_deposit_account="1112")
        await _doc_rate(real_engine, invoice, 36)

    tok = auth(await token(real_engine, boss, a))
    r = await real_client.post(f"/docs/{invoice}/refund", headers=tok, json={
        "payment_index": 0, "amount": 100.33, "payment_date": "2026-09-20"})
    assert r.status_code == 200, r.text
    # 100.33 at 35.5 is 3,561.715 THB, given back to the satang
    assert await _books(real_engine, invoice) == {"1111": Decimal("34423.28"), ar: Decimal("-34423.28")}
    r = await real_client.post(f"/docs/{invoice}/void-payment", headers=tok,
                               json={"payment_index": 0, "refund_date": "2026-09-21"})
    assert r.status_code == 200, r.text

    assert await _books(real_engine, invoice) == {}


async def test_an_older_stripe_payment_whose_books_cannot_be_read_is_not_given_back_here(
        real_engine, real_client, monkeypatch):
    boss, a, invoice, ar = await _released_in_baht(real_engine, real_client, monkeypatch, older=True)
    await _doc_rate(real_engine, invoice, 36)  # nothing left says at what rate its entry posted
    before, events = await _doc(real_engine, invoice), await _ledger(real_engine, invoice)

    refunded, voided = await _give_back(real_client, real_engine, boss, a, invoice)

    assert (refunded.status_code, refusal_text(refunded.json().get("detail"))) == (422, NO_BOOKS)
    assert (voided.status_code, refusal_text(voided.json().get("detail"))) == (422, NO_BOOKS)
    assert await _doc(real_engine, invoice) == before and await _ledger(real_engine, invoice) == events
    assert await _books(real_engine, invoice) == {"1111": Decimal("37985"), ar: Decimal("-37985")}


# ── Deliveries at once, and deliveries that name no refund ───────────────────

@pytest.mark.parametrize("transition", ["applied", "reversed"])
async def test_one_refund_delivered_twice_at_once_is_applied_once(real_engine, real_client, monkeypatch,
                                                                 transition):
    from celerp.services.payments import receive_refund
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    if transition == "reversed":
        cloud.refund(a, invoice, "re_1", 20000, _at(1))
        await cloud.deliver()
    cloud.refund(a, invoice, "re_1", 20000, _at(2), transition=transition)
    payload = {k: v for k, v in cloud.deliveries[-1].items() if k in _REFUND}

    assert await asyncio.gather(*(receive_refund(dict(payload)) for _ in range(4))) == [True] * 4

    await _assert_books(real_engine, invoice, refunded="200" if transition == "applied" else "0")
    assert (await _ledger(real_engine, invoice)).count(
        "doc.payment.refunded" if transition == "applied" else "doc.payment.refund_reversed") == 1
    assert await _kept_refunds(real_engine) == []


async def test_a_refund_and_its_payment_delivered_at_once_both_land(real_engine, real_client, monkeypatch):
    from celerp.services.payments import receive_payment, receive_refund
    boss, a, b = await _harbor(real_engine)
    invoice = await _invoice(real_client, real_engine, boss, a)
    cloud = _RefundCloud(monkeypatch, real_engine)
    cloud.pay(a, invoice, "pi_1", paid_at=PAID_AT, books=BOOKS)
    cloud.refund(a, invoice, "re_1", 20000, _at(1))
    pay, refund = ({k: v for k, v in d.items() if k in keys}
                   for d, keys in zip(cloud.deliveries, (_PAYMENT, _REFUND)))

    assert await asyncio.gather(receive_refund(refund), receive_payment(pay)) == [True, True]

    await _assert_books(real_engine, invoice, refunded="200")
    assert await _kept_refunds(real_engine) == []


@pytest.mark.parametrize("change", [
    {"refund_id": ""}, {"reference": None}, {"transition": "pending"}, {"amount_minor": 0},
    {"amount_minor": "200"}, {"company_id": ""}, {"entity_id": 5}, {"cycle": 0}, {"cycle": "1"},
    {"cycle": True}, {"cycle": None}])
async def test_a_delivery_that_names_no_refund_is_not_acknowledged(real_engine, real_client, monkeypatch,
                                                                    change):
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.refund(a, invoice, "re_1", 20000, _at(1))
    cloud.deliveries[-1].update(change)
    before = await _ledger(real_engine, invoice)

    await cloud.deliver()

    assert cloud.deliveries[-1]["acked"] is False
    assert await _ledger(real_engine, invoice) == before and await _kept_refunds(real_engine) == []


async def test_a_refund_that_cannot_be_recorded_is_not_acknowledged(real_engine, real_client, monkeypatch):
    boss, a, b = await _harbor(real_engine)
    cloud = _RefundCloud(monkeypatch, real_engine)
    cloud.refund(b, "doc:gone", "re_1", 20000, _at(1))

    async def rename(old, new):
        async with real_engine.begin() as conn:
            await conn.execute(text(f"ALTER TABLE {old} RENAME TO {new}"))
    await rename("unmatched_refunds", "unmatched_refunds_away")
    try:
        await cloud.deliver()
    finally:
        await rename("unmatched_refunds_away", "unmatched_refunds")

    assert [d["acked"] for d in cloud.deliveries] == [False]
    await cloud.deliver()
    assert [d["acked"] for d in cloud.deliveries] == [True]


async def test_the_gateway_hands_a_refund_delivery_to_the_refund_intake(monkeypatch):
    from celerp.gateway.client import GatewayClient
    received = []

    async def receive(payload):
        received.append(payload)
        return True
    monkeypatch.setattr("celerp.services.payments.receive_refund", receive)
    gateway = GatewayClient(gateway_token="t", instance_id="i", gateway_url="wss://relay.invalid/ws")

    await gateway._dispatch({"type": "invoice.refund", "payload": {"refund_id": "re_1"}})
    await asyncio.gather(*gateway._bg_tasks)

    assert received == [{"refund_id": "re_1"}]


async def test_the_installation_owner_sees_the_refunds_kept_for_later(real_engine, real_client, monkeypatch):
    boss, a, b = await _harbor(real_engine)
    cloud = _RefundCloud(monkeypatch, real_engine)
    cloud.refund(b, "doc:gone", "re_1", 20000, _at(1))
    await cloud.deliver()

    r = await real_client.get("/payments/unmatched", headers=auth(await token(real_engine, boss, a)))

    assert r.status_code == 200, r.text
    assert [{k: v for k, v in item.items() if k != "received_on"} for item in r.json()["refunds"]] == [{
        "refund_id": "re_1", "cycle": 1, "transition": "applied", "reference": "pi_1", "amount": "200.00", "currency": "USD",
        "company_id": str(b), "company_name": "Hillside Supply Co", "document_id": "doc:gone", "document_ref": None,
        "refunded_on": _at(1).date().isoformat(), "applied_document_id": None, "applied_document_ref": None}]


# ── Hardening: the seams refunds open ────────────────────────────────────────

FX_BOOKS = {**BOOKS, "rate": "1.1"}


async def test_refunds_and_a_reversal_out_of_order_on_a_foreign_currency_invoice_leave_exact_books(
        real_engine, real_client, monkeypatch):
    """Each piece of the payment given back or restored converts what the payment's
    total refunded so far converts to, so the books always match what is refunded,
    whichever refund is reversed: refunding the whole payment leaves nothing behind."""
    boss, a, b = await _harbor(real_engine)
    invoice = await _invoice(real_client, real_engine, boss, a, currency="EUR", conversion_rate=1.1)
    cloud = _RefundCloud(monkeypatch, real_engine)
    cloud.pay(a, invoice, "pi_1", paid_at=PAID_AT, books=FX_BOOKS)
    cloud.deliveries[-1]["currency"] = "eur"
    for refund_id, minor, hours, transition in [("re_a", 5, 1, "applied"), ("re_b", 5, 2, "applied"),
                                                ("re_a", 5, 3, "reversed"), ("re_c", 106995, 4, "applied")]:
        cloud.refund(a, invoice, refund_id, minor, _at(hours), transition=transition, books=FX_BOOKS)
        cloud.deliveries[-1]["currency"] = "eur"
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries) and await _kept_refunds(real_engine) == []
    doc = await _doc(real_engine, invoice)
    assert _payment(doc)["refunded"] == 1070.0 and doc["amount_paid"] == 0
    assert await _books(real_engine, invoice) == {}


async def test_a_refund_for_books_the_company_no_longer_keeps_is_kept_not_posted(
        real_engine, real_client, monkeypatch):
    from test_company_reset_payments import _company_settings
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    await _company_settings(real_engine, a, currency="EUR")
    before = await _ledger(real_engine, invoice)
    cloud.refund(a, invoice, "re_1", 20000, _at(1))
    await cloud.deliver()

    assert await _ledger(real_engine, invoice) == before
    assert await _kept_refunds(real_engine) == [("re_1", 1, "applied", "pi_1", 20000, str(a), invoice)]


# ── Refunds Stripe made before the release, whenever they arrive ─────────────

async def test_a_refund_stripe_made_before_the_release_but_delivered_after_it_is_applied(
        real_engine, real_client, monkeypatch):
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.release(a, invoice, RELEASED_AT)
    cloud.refund(a, invoice, "re_1", 20000, _at(1))  # made in Stripe before it was disconnected
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    await _assert_books(real_engine, invoice, refunded="200")
    assert await _kept_refunds(real_engine) == []
    assert _payment(await _doc(real_engine, invoice))["stripe_released_at"] == RELEASED_AT.isoformat()


async def test_a_reversal_kept_across_the_release_follows_its_refund_once(real_engine, real_client, monkeypatch):
    """Stripe undid a refund before it was disconnected; the reversal arrives first, then
    the release, then the refund it undoes: each applies once, in Stripe's order."""
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.refund(a, invoice, "re_1", 20000, _at(2), transition="reversed")
    cloud.release(a, invoice, RELEASED_AT)
    await cloud.deliver()
    assert await _kept_refunds(real_engine) == [("re_1", 1, "reversed", "pi_1", 20000, str(a), invoice)]

    cloud.refund(a, invoice, "re_1", 20000, _at(1))
    await cloud.deliver()
    for d in cloud.deliveries:
        d["acked"] = False  # every acknowledgement was lost
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    await _assert_books(real_engine, invoice, refunded="0")
    ledger = await _ledger(real_engine, invoice)
    assert (ledger.count("doc.payment.refunded"), ledger.count("doc.payment.refund_reversed")) == (1, 1)
    assert await _kept_refunds(real_engine) == []


async def test_a_refund_kept_until_the_release_is_applied_by_it_once(real_engine, real_client, monkeypatch):
    """A refund Stripe made before the release that was kept for its payment (as a
    refund delivered after the release was by the version before this one) applies
    when the release is recorded, once however often the release is delivered."""
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    async with maker(real_engine)() as s:
        await s.execute(text(
            "INSERT INTO unmatched_refunds (refund_id, cycle, transition, reference, amount_minor, currency, "
            "former_company, document, occurred_at, context, received_at) VALUES ('re_1', 1, 'applied', "
            "'pi_1', 20000, 'USD', :c, :d, :at, CAST(:books AS json), now())"),
            {"c": str(a), "d": invoice, "at": _at(1), "books": json.dumps(BOOKS)})
        await s.commit()
    cloud.release(a, invoice, RELEASED_AT)
    await cloud.deliver()
    cloud.deliveries[-1]["acked"] = False
    await cloud.deliver()

    await _assert_books(real_engine, invoice, refunded="200")
    assert (await _ledger(real_engine, invoice)).count("doc.payment.refunded") == 1
    assert await _kept_refunds(real_engine) == []


# ── Payments renumbered by a deletion made before deletions kept their place ──

async def _deleted_before_upgrade(engine, company_id, entity_id, index: int) -> None:
    """Delete the payment at *index* as Celerp did before deletions kept their place:
    the payment leaves the list and every later payment moves up one place."""
    from celerp.models.ledger import LedgerEntry
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company
    async with maker(engine)() as s:
        await lock_company(s, company_id)
        entry = LedgerEntry(company_id=company_id, entity_id=entity_id, entity_type="doc",
                            event_type="doc.payment.deleted", data={"payment_index": index},
                            actor_id=None, location_id=None, source="api",
                            idempotency_key=f"legacy-delete:{entity_id}:{index}", metadata_={})
        s.add(entry)
        await s.flush()
        await ProjectionEngine.apply_event(s, entry)
        await s.commit()


async def _stripe_then_by_hand(engine, client, monkeypatch):
    """A customer paid 500.00 of the invoice online, then 570.00 by hand. Before the
    upgrade, the online payment's record was deleted, so the payment by hand moved to
    the first place."""
    boss, a, b = await _harbor(engine)
    invoice = await _invoice(client, engine, boss, a)
    cloud = _RefundCloud(monkeypatch, engine)
    cloud.pay(a, invoice, "pi_1", amount_minor=50000, paid_at=PAID_AT, books=BOOKS)
    await cloud.deliver()
    await _pay_by_hand(client, engine, boss, a, invoice, 570.0)
    await _deleted_before_upgrade(engine, a, invoice, 0)
    assert [(p["index"], p["method"], p["amount"]) for p in (await _doc(engine, invoice))["payments"]] == [
        (0, None, 570.0)]
    return boss, a, invoice


@pytest.mark.parametrize("writer", ["route", "event"])
async def test_a_payment_by_hand_moved_into_a_stripe_payments_old_place_is_deleted_like_any_other(
        real_engine, real_client, monkeypatch, writer):
    boss, a, invoice = await _stripe_then_by_hand(real_engine, real_client, monkeypatch)
    assert await _held_by(real_client, real_engine, boss, a, invoice) == [None]

    if writer == "route":
        r = await _remove_payment(real_client, auth(await token(real_engine, boss, a)), invoice, "delete")
        assert r.status_code == 200, r.text
    else:
        assert await _delete_event(real_engine, a, invoice) == (200, None)

    doc = await _doc(real_engine, invoice)
    assert doc["payments"][0]["status"] == "deleted" and doc["amount_paid"] == 0


async def test_an_older_payment_by_hand_moved_into_a_stripe_payments_old_place_is_voided_on_todays_books(
        real_engine, real_client, monkeypatch):
    """Recorded before payments kept their books, it reverses on the company's currency
    and the invoice's rate, as any payment by hand does; never on books read as a
    Stripe payment's."""
    boss, a, invoice = await _stripe_then_by_hand(real_engine, real_client, monkeypatch)
    async with maker(real_engine)() as s:
        state = await s.scalar(text("SELECT state FROM projections WHERE entity_id = :e"), {"e": invoice})
        state["payments"][0].pop("books", None)
        await s.execute(text("UPDATE projections SET state = CAST(:s AS json) WHERE entity_id = :e"),
                        {"s": json.dumps(state), "e": invoice})
        await s.commit()

    r = await _remove_payment(real_client, auth(await token(real_engine, boss, a)), invoice, "void")

    assert r.status_code == 200, r.text
    assert (await _doc(real_engine, invoice))["payments"][0]["status"] == "voided"


async def _by_hand_then_stripe(engine, client, monkeypatch):
    """A customer paid 570.00 of the invoice by hand, then 500.00 online. Before the
    upgrade, the payment by hand was deleted, so the online payment moved to the
    first place."""
    boss, a, b = await _harbor(engine)
    invoice = await _invoice(client, engine, boss, a)
    await _pay_by_hand(client, engine, boss, a, invoice, 570.0)
    cloud = _RefundCloud(monkeypatch, engine)
    cloud.pay(a, invoice, "pi_1", amount_minor=50000, paid_at=PAID_AT, books=BOOKS)
    await cloud.deliver()
    await _deleted_before_upgrade(engine, a, invoice, 0)
    assert [(p["index"], p["reference"]) for p in (await _doc(engine, invoice))["payments"]] == [(0, "pi_1")]
    return boss, a, invoice, cloud


@pytest.mark.parametrize("action", ["refund", "void", "delete"])
async def test_a_stripe_payment_moved_into_another_payments_old_place_is_still_stripes(
        real_engine, real_client, monkeypatch, action):
    boss, a, invoice, cloud = await _by_hand_then_stripe(real_engine, real_client, monkeypatch)
    assert await _held_by(real_client, real_engine, boss, a, invoice) == ["stripe"]
    before, events = await _doc(real_engine, invoice), await _ledger(real_engine, invoice)

    r = await _remove_payment(real_client, auth(await token(real_engine, boss, a)), invoice, action)

    assert r.status_code == 422 and r.json()["detail"]["message"] == STRIPE_OWNED
    assert await _doc(real_engine, invoice) == before and await _ledger(real_engine, invoice) == events


async def test_a_refund_of_a_stripe_payment_moved_into_another_payments_old_place_gives_the_money_back(
        real_engine, real_client, monkeypatch):
    boss, a, invoice, cloud = await _by_hand_then_stripe(real_engine, real_client, monkeypatch)
    cloud.refund(a, invoice, "re_1", 20000, _at(1))
    await cloud.deliver()
    cloud.refund(a, invoice, "re_1", 20000, _at(2), transition="reversed")
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    assert await _kept_refunds(real_engine) == []
    ledger = await _ledger(real_engine, invoice)
    assert (ledger.count("doc.payment.refunded"), ledger.count("doc.payment.refund_reversed")) == (1, 1)
    assert not _payment(await _doc(real_engine, invoice)).get("refunded")


async def test_a_refund_applied_before_its_stripe_payment_moved_is_reversed_after_it_moved(
        real_engine, real_client, monkeypatch):
    boss, a, b = await _harbor(real_engine)
    invoice = await _invoice(real_client, real_engine, boss, a)
    await _pay_by_hand(real_client, real_engine, boss, a, invoice, 570.0)
    cloud = _RefundCloud(monkeypatch, real_engine)
    cloud.pay(a, invoice, "pi_1", amount_minor=50000, paid_at=PAID_AT, books=BOOKS)
    cloud.refund(a, invoice, "re_1", 20000, _at(1))
    await cloud.deliver()
    await _deleted_before_upgrade(real_engine, a, invoice, 0)
    cloud.refund(a, invoice, "re_1", 20000, _at(2), transition="reversed")
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    assert await _kept_refunds(real_engine) == []
    assert not _payment(await _doc(real_engine, invoice)).get("refunded")


async def test_a_stripe_payment_moved_into_another_payments_old_place_is_never_deleted_once_released(
        real_engine, real_client, monkeypatch):
    boss, a, invoice, cloud = await _by_hand_then_stripe(real_engine, real_client, monkeypatch)
    cloud.release(a, invoice, RELEASED_AT)
    await cloud.deliver()

    assert await _delete_event(real_engine, a, invoice) == (422, KEPT)


async def test_a_refund_reversed_after_its_stripe_payment_moved_is_reversed_on_the_books(
        real_engine, real_client, monkeypatch):
    """The payment moved into the place of another Stripe payment whose refund was
    already reversed; both reversals are posted."""
    boss, a, b = await _harbor(real_engine)
    invoice = await _invoice(real_client, real_engine, boss, a)
    await _pay_by_hand(real_client, real_engine, boss, a, invoice, 170.0)
    cloud = _RefundCloud(monkeypatch, real_engine)
    cloud.pay(a, invoice, "pi_0", amount_minor=40000, paid_at=PAID_AT, books=BOOKS)
    cloud.pay(a, invoice, "pi_1", amount_minor=50000, paid_at=PAID_AT, books=BOOKS)
    cloud.refund(a, invoice, "re_0", 10000, _at(1), reference="pi_0")
    cloud.refund(a, invoice, "re_0", 10000, _at(2), reference="pi_0", transition="reversed")
    await cloud.deliver()
    await _deleted_before_upgrade(real_engine, a, invoice, 0)
    cloud.refund(a, invoice, "re_1", 10000, _at(3))
    cloud.refund(a, invoice, "re_1", 10000, _at(4), transition="reversed")
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    journal = [je for je, _ in await _journal(real_engine, invoice)]
    assert (sum(":payrefund:" in je for je in journal), sum(":payrefundrev:" in je for je in journal)) == (2, 2)
    assert not _payment(await _doc(real_engine, invoice)).get("refunded")


# ── Fees on a refunded payment ────────────────────────────────────────────────

async def _all_books(engine, entity_id) -> dict[str, Decimal]:
    """Net debit per account across every posted journal entry Celerp made for the
    invoice: its issue, payments, refunds and online fees."""
    async with maker(engine)() as s:
        entries = (await s.scalars(text("SELECT state FROM projections WHERE entity_id LIKE :j"),
                                   {"j": f"je:auto:{entity_id}%"})).all()
    net: dict[str, Decimal] = {}
    for je in entries:
        if je.get("status") != "posted":
            continue
        for line in je.get("entries", []):
            net[line["account"]] = (net.get(line["account"], Decimal(0)) + Decimal(str(line.get("debit") or 0))
                                    - Decimal(str(line.get("credit") or 0)))
    return {k: v for k, v in net.items() if v}


async def test_fee_report_the_books_cannot_take_is_asked_once_by_notice(real_engine, real_client, monkeypatch):
    """A fee report delivered through Celerp Connect in a currency the payment's books cannot
    take is acknowledged, the person is asked once by notice with its exact amount, and that
    ask is recorded as the fee's one "asked" fact (by notice); redelivery asks nothing more
    and posts nothing."""
    from celerp.services.auto_je import fee_asked, online_fee_notice_key
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    before = await _all_books(real_engine, invoice)
    for _ in range(2):
        cloud.fees(a, invoice, "txn_eur", _at(0), processor_minor=270, platform_minor=250, currency="eur")
        await cloud.deliver()
    assert all(d["acked"] for d in cloud.deliveries)
    async with maker(real_engine)() as s:
        assert await fee_asked(s, a, "txn_eur") == "notice"
        facts = (await s.execute(text(
            "SELECT event_type, data FROM ledger WHERE company_id = :c AND idempotency_key = :k"),
            {"c": str(a), "k": online_fee_notice_key("txn_eur")})).all()
        notices = (await s.execute(text(
            "SELECT i18n FROM notifications WHERE company_id = :c AND i18n->>'title' = 'notice.online_fee_failed.title'"),
            {"c": str(a)})).scalars().all()
    assert [(f[0], f[1]) for f in facts] == [("sys.online_fee.noticed", {"transaction_id": "txn_eur", "by": "notice"})]
    assert [n["params"]["amount"] for n in notices] == ["5.20 EUR"]
    assert await _all_books(real_engine, invoice) == before


async def test_an_asker_that_is_not_a_notice_or_a_listing_is_refused_even_once_the_fee_is_asked(
        real_engine, real_client, monkeypatch):
    """ask_about_fee refuses any asker but a notice or a listing before it reads anything, so a
    misspelt asker never comes back with the earlier asker's answer once the fee is asked."""
    from celerp.services.auto_je import ask_about_fee
    _boss, a, _b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.fees(a, invoice, "txn_eur", _at(0), processor_minor=270, platform_minor=250, currency="eur")
    await cloud.deliver()
    async with maker(real_engine)() as s:
        assert await ask_about_fee(s, a, "txn_eur", "listing") == "notice"
        with pytest.raises(ValueError):
            await ask_about_fee(s, a, "txn_eur", "listng")


@pytest.mark.parametrize("processor_returned", [0, -270])
async def test_refund_keeps_celerp_fee_end_to_end(real_engine, real_client, monkeypatch, processor_returned):
    """A paid invoice with its fees booked, then refunded in full: the payment is
    reversed, the Celerp fee stays an expense, the processor fee follows what Stripe
    returned, the bank moves by exactly the fees kept, and the books balance."""
    boss, a, b, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    before = await _all_books(real_engine, invoice)
    cloud.fees(a, invoice, "txn_charge", _at(0), processor_minor=270, platform_minor=250)
    await cloud.deliver()
    cloud.refund(a, invoice, "re_1", 107000, _at(1))
    if processor_returned:
        cloud.fees(a, invoice, "txn_refund", _at(1), processor_minor=processor_returned, platform_minor=0)
    await cloud.deliver()
    assert all(d["acked"] for d in cloud.deliveries)

    after = await _all_books(real_engine, invoice)
    kept = Decimal(250 + 270 + processor_returned) / 100
    change = {k: after.get(k, Decimal(0)) - before.get(k, Decimal(0)) for k in set(after) | set(before)}
    assert change.pop("1111") == -Decimal("1070") - kept  # the refund and the fees kept left the bank
    assert change.pop("6940") == kept >= Decimal("2.50")  # the Celerp fee is never given back
    assert sum(change.values()) == Decimal("1070")  # the receivable the refund reopened
    assert sum(after.values()) == 0
