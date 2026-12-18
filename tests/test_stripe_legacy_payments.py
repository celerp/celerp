# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A customer who opened a payment page before the upgrade pays after it. Celerp
Connect delivers the payment as it delivers every payment taken on such a page: with
no books and ``managed`` false. It is recorded once, on the books the invoice is
paid on now, dated when Stripe reported it paid, and is the company's to manage like a
payment entered by hand: Stripe never sends its refunds, so it is refunded, voided or
deleted here. One that comes with no time it was paid is kept unmatched, never dated
today."""

from __future__ import annotations

import uuid
from datetime import datetime

import pytest

from sqlalchemy import text

from company_backup_support import token
from migration_support import auth, code_config, maker, real_client, real_engine  # noqa: F401
from test_company_reset_payments import _Cloud, _harbor, _invoice, _paid
from test_stripe_refunds import _RefundCloud, _deliver_one, _doc, _kept_refunds, _ledger

pytestmark = pytest.mark.asyncio

PAID_AT = "2026-09-01T09:00:00+00:00"


def _released_page_payment(company_id, entity_id: str) -> dict:
    """The payment as Celerp Connect delivers one taken on a page opened before the upgrade."""
    return {"company_id": str(company_id), "entity_id": entity_id, "amount_minor": 107000, "currency": "usd",
            "reference": "pi_7", "paid_at": PAID_AT, "occurred_at": PAID_AT, "context": None,
            "managed": False, "delivery_id": str(uuid.uuid4())}


async def _deliver(payload: dict) -> bool:
    from celerp.gateway.client import GatewayClient
    gateway = GatewayClient(gateway_token="t", instance_id="i", gateway_url="wss://relay.invalid/ws")
    gateway._ws = object()
    acked = []

    async def send(ws, message):
        acked.append(message["payload"]["delivery_id"])
    gateway._send = send
    await gateway._handle_invoice_payment(dict(payload))
    return acked == [payload["delivery_id"]]


async def _held_by(client, engine, boss, company, entity_id) -> list:
    r = await client.get(f"/docs/{entity_id}", headers=auth(await token(engine, boss, company)))
    assert r.status_code == 200, r.text
    return [p.get("held_by") for p in r.json()["payments"]]


async def test_a_page_opened_before_the_upgrade_and_paid_after_is_recorded_once_for_the_company(
        real_engine, real_client, monkeypatch):
    boss, a, b = await _harbor(real_engine)
    invoice = await _invoice(real_client, real_engine, boss, a)
    _Cloud(monkeypatch, real_engine)
    payment = _released_page_payment(a, invoice)

    assert await _deliver(payment) is True
    assert await _deliver({**payment, "delivery_id": str(uuid.uuid4())}) is True  # Stripe reported it twice

    assert await _paid(real_engine, invoice) == [("pi_7", 1070.0)]
    (recorded,) = (await _doc(real_engine, invoice))["payments"]
    assert (recorded["bank_account"], recorded["payment_date"], recorded["method"]) == (
        "1111", "2026-09-01", "stripe")
    assert await _held_by(real_client, real_engine, boss, a, invoice) == [None]
    r = await real_client.post(f"/docs/{invoice}/void-payment", json={"payment_index": recorded["index"]},
                               headers=auth(await token(real_engine, boss, a)))
    assert r.status_code == 200, r.text
    assert (await _doc(real_engine, invoice))["amount_outstanding"] == 1070.0


async def test_a_page_payment_with_no_time_it_was_paid_is_kept_unmatched_not_dated_today(
        real_engine, real_client, monkeypatch):
    """A Celerp Connect not yet upgraded, or one Stripe would not tell when the charge
    settled, delivers no paid time: the day it counts from is never invented, so it waits
    among the unmatched payments, without a time, for a person to record it."""
    boss, a, b = await _harbor(real_engine)
    invoice = await _invoice(real_client, real_engine, boss, a)
    _Cloud(monkeypatch, real_engine)
    for paid_at in ({}, {"paid_at": None}):
        payment = {"company_id": str(a), "entity_id": invoice, "amount_minor": 107000, "currency": "usd",
                   "reference": "pi_7", "managed": False, "delivery_id": str(uuid.uuid4()), **paid_at}

        assert await _deliver(payment) is True

        assert await _paid(real_engine, invoice) == []
        async with maker(real_engine)() as s:
            kept = (await s.execute(text(
                "SELECT reference, paid_at FROM unmatched_payments WHERE recorded_company IS NULL"))).all()
        assert [tuple(r) for r in kept] == [("pi_7", None)]


async def test_a_refund_named_for_a_payment_the_company_manages_is_kept_not_posted(
        real_engine, real_client, monkeypatch):
    boss, a, b = await _harbor(real_engine)
    invoice = await _invoice(real_client, real_engine, boss, a)
    cloud = _RefundCloud(monkeypatch, real_engine)
    assert await _deliver(_released_page_payment(a, invoice)) is True
    before = await _ledger(real_engine, invoice)

    cloud.refund(a, invoice, "re_1", 20000, datetime.fromisoformat(PAID_AT),
                 reference="pi_7")
    assert await _deliver_one(cloud.deliveries[-1]) is True

    assert await _ledger(real_engine, invoice) == before
    assert [r[0] for r in await _kept_refunds(real_engine)] == ["re_1"]
