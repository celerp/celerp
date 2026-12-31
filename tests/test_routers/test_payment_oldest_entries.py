# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The first releases numbered a payment's entry by its amount in cents, and a payment could be
recorded without any entry. A number belongs to the first payment that posted an entry under it."""
import uuid

import pytest

from test_routers.test_payment_give_back_histories import BANK, RECEIVABLE, _event, _old_delete, _old_pay, _row, _totals
from test_routers.test_payments import _create_and_finalize_invoice, _entry_statuses, _h, _register

pytestmark = pytest.mark.asyncio


async def _first_release_pay(session, inv, amount, entry=True):
    """A payment of the first releases, its entry numbered by its cents, or without an entry."""
    company_id = (await _row(session, inv)).company_id
    await _event(session, company_id, inv, "doc", "doc.payment.received", {
        "amount": amount, "currency": "USD", "method": "transfer", "payment_date": "2026-01-10",
        "bank_account": BANK}, str(uuid.uuid4()))
    if not entry:
        return
    je = f"je:auto:{inv}:pay:{round(amount * 100)}"
    await _event(session, company_id, je, "journal_entry", "acc.journal_entry.created", {
        "memo": "Payment", "ts": "2026-01-10", "entries": [
            {"account": BANK, "debit": amount, "credit": 0.0},
            {"account": RECEIVABLE, "debit": 0.0, "credit": amount}]}, f"{je}:c")
    await _event(session, company_id, je, "journal_entry", "acc.journal_entry.posted", {}, f"{je}:p")


async def test_a_payment_recorded_without_an_entry_does_not_use_its_number_up(client, session):
    token = await _register(client)
    inv = await _create_and_finalize_invoice(client, token, 300.0)
    await _first_release_pay(session, inv, 60.0, entry=False)
    await _old_delete(session, inv, 0)
    assert await _old_pay(session, inv, 55.0)
    await session.commit()
    assert (await client.delete(f"/docs/{inv}/payments/0", headers=_h(token))).status_code == 200
    assert (await _totals(client, token))[0] == 0.0


async def test_an_entry_numbered_by_its_amount_stays_with_its_payment(client, session):
    """60.00 and 70.00 of a first release; the 60.00 is deleted, 55.00 entered, then the 70.00 deleted."""
    token = await _register(client)
    inv = await _create_and_finalize_invoice(client, token, 300.0)
    await _first_release_pay(session, inv, 60.0)
    await _first_release_pay(session, inv, 70.0)
    await _old_delete(session, inv, 0)
    assert await _old_pay(session, inv, 55.0)
    await session.commit()
    assert (await client.delete(f"/docs/{inv}/payments/0", headers=_h(token))).status_code == 200
    assert await _entry_statuses(session, inv) == {"6000": "posted", "7000": "void", "1": "posted"}
