# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A refund gives back money from one payment, and the books follow it.

The refund names the payment it returns money from and moves the same bank and the same
receivable that payment moved, at that payment's rates, in proportion to the amount
refunded. It can give back at most what is left of that payment.
"""
from __future__ import annotations

import pytest

from test_cost_restatement import _state
from test_money_stock_and_contact_invariants import _account_net


async def _invoice(client, auth, total: float, **extra) -> str:
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "line_items": [{"name": "Service", "quantity": 1, "unit_price": total}],
        "total": total, **extra,
    })
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    r = await client.post(f"/docs/{doc_id}/finalize", headers=auth["headers"])
    assert r.status_code == 200, r.text
    return doc_id


async def _pay(client, session, auth, doc_id: str, amount: float, bank: str = "1111", **extra) -> int:
    r = await client.post(f"/docs/{doc_id}/payment", headers=auth["headers"], json={
        "amount": amount, "payment_date": "2026-03-02", "bank_account": bank, **extra})
    assert r.status_code == 200, r.text
    return (await _state(session, auth, doc_id))["payments"][-1]["index"]


async def _refund(client, doc_id: str, auth, **body):
    return await client.post(f"/docs/{doc_id}/refund", headers=auth["headers"],
                             json={"payment_date": "2026-03-09", **body})


async def _books(session, auth, *accounts: str) -> dict[str, float]:
    return {a: await _account_net(session, auth["company_id"], a) for a in accounts}


@pytest.mark.asyncio
async def test_refunding_a_whole_payment_takes_the_money_back_out_of_the_bank(client, session, auth):
    inv = await _invoice(client, auth, 100.0)
    index = await _pay(client, session, auth, inv, 100.0)

    r = await _refund(client, inv, auth, payment_index=index, amount=100.0)
    assert r.status_code == 200, r.text
    assert await _books(session, auth, "1111", "1120") == {"1111": 0.0, "1120": 100.0}
    doc = await _state(session, auth, inv)
    assert (doc["amount_paid"], doc["amount_outstanding"]) == (0.0, 100.0)


@pytest.mark.asyncio
async def test_a_partial_refund_moves_its_share_of_the_payment(client, session, auth):
    inv = await _invoice(client, auth, 100.0)
    index = await _pay(client, session, auth, inv, 100.0)

    r = await _refund(client, inv, auth, payment_index=index, amount=30.0)
    assert r.status_code == 200, r.text
    assert await _books(session, auth, "1111", "1120") == {"1111": 70.0, "1120": 30.0}

    r = await _refund(client, inv, auth, payment_index=index, amount=70.01)
    assert r.status_code == 422, r.text
    assert await _books(session, auth, "1111", "1120") == {"1111": 70.0, "1120": 30.0}


@pytest.mark.asyncio
async def test_refunding_one_of_two_payments_reverses_only_that_one(client, session, auth):
    r = await client.post("/accounting/accounts", headers=auth["headers"], json={
        "code": "1112", "name": "Second bank", "account_type": "asset", "parent_code": "1110"})
    assert r.status_code == 200, r.text
    inv = await _invoice(client, auth, 100.0, currency="EUR", conversion_rate=1.1)
    first = await _pay(client, session, auth, inv, 60.0, bank="1111", conversion_rate=1.1)
    second = await _pay(client, session, auth, inv, 40.0, bank="1112", conversion_rate=1.25)
    assert await _books(session, auth, "1111", "1112", "1120", "6960") == \
        {"1111": 66.0, "1112": 50.0, "1120": 0.0, "6960": -6.0}

    r = await _refund(client, inv, auth, payment_index=second, amount=50.0)
    assert r.status_code == 422, r.text

    r = await _refund(client, inv, auth, payment_index=second, amount=40.0)
    assert r.status_code == 200, r.text
    assert await _books(session, auth, "1111", "1112", "1120", "6960") == \
        {"1111": 66.0, "1112": 0.0, "1120": 44.0, "6960": 0.0}

    r = await _refund(client, inv, auth, payment_index=first, amount=30.0)
    assert r.status_code == 200, r.text
    assert await _books(session, auth, "1111", "1112", "1120", "6960") == \
        {"1111": 33.0, "1112": 0.0, "1120": 77.0, "6960": 0.0}
    doc = await _state(session, auth, inv)
    assert (doc["amount_paid"], doc["amount_outstanding"]) == (30.0, 70.0)


@pytest.mark.asyncio
async def test_a_refund_must_say_which_payment_it_gives_back(client, session, auth):
    inv = await _invoice(client, auth, 100.0)
    await _pay(client, session, auth, inv, 100.0)

    r = await _refund(client, inv, auth, amount=30.0)
    assert r.status_code == 422, r.text
    r = await _refund(client, inv, auth, payment_index=99, amount=30.0)
    assert r.status_code == 422, r.text
    assert await _books(session, auth, "1111") == {"1111": 100.0}
    assert (await _state(session, auth, inv))["amount_paid"] == 100.0


@pytest.mark.asyncio
async def test_sending_the_same_refund_again_changes_nothing(client, session, auth):
    inv = await _invoice(client, auth, 100.0)
    index = await _pay(client, session, auth, inv, 100.0)

    first = await _refund(client, inv, auth, payment_index=index, amount=30.0, idempotency_key="refund-once")
    again = await _refund(client, inv, auth, payment_index=index, amount=30.0, idempotency_key="refund-once")
    assert first.status_code == again.status_code == 200, (first.text, again.text)
    assert first.json() == again.json()
    assert await _books(session, auth, "1111", "1120") == {"1111": 70.0, "1120": 30.0}
    assert (await _state(session, auth, inv))["amount_paid"] == 70.0


@pytest.mark.asyncio
async def test_voiding_a_partly_refunded_payment_reverses_only_what_is_left(client, session, auth):
    inv = await _invoice(client, auth, 100.0)
    index = await _pay(client, session, auth, inv, 100.0)
    assert (await _refund(client, inv, auth, payment_index=index, amount=30.0)).status_code == 200

    r = await client.post(f"/docs/{inv}/void-payment", headers=auth["headers"], json={"payment_index": index})
    assert r.status_code == 200, r.text
    assert await _books(session, auth, "1111", "1120") == {"1111": 0.0, "1120": 100.0}
    doc = await _state(session, auth, inv)
    assert (doc["amount_paid"], doc["amount_outstanding"]) == (0.0, 100.0)


@pytest.mark.asyncio
async def test_voiding_the_payment_then_the_invoice_returns_bank_and_receivable_to_where_they_were(client, session, auth):
    before = await _books(session, auth, "1111", "1120")
    inv = await _invoice(client, auth, 3.5)
    index = await _pay(client, session, auth, inv, 3.5)

    r = await client.post(f"/docs/{inv}/void-payment", headers=auth["headers"], json={"payment_index": index})
    assert r.status_code == 200, r.text
    assert (await client.post(f"/docs/{inv}/void", headers=auth["headers"], json={})).status_code == 200
    assert await _books(session, auth, "1111", "1120") == before


@pytest.mark.parametrize("finish", ["void", "refund"])
@pytest.mark.asyncio
async def test_giving_back_a_foreign_currency_payment_in_pieces_leaves_nothing_behind(client, session, auth, finish):
    inv = await _invoice(client, auth, 100.0, currency="EUR", conversion_rate=1.105)
    index = await _pay(client, session, auth, inv, 100.0, conversion_rate=1.105)
    assert await _books(session, auth, "1111", "1120") == {"1111": 110.5, "1120": 0.0}

    for amount in (1.0, 1.0, 1.0):
        assert (await _refund(client, inv, auth, payment_index=index, amount=amount)).status_code == 200
    if finish == "void":
        r = await client.post(f"/docs/{inv}/void-payment", headers=auth["headers"], json={"payment_index": index})
    else:
        r = await _refund(client, inv, auth, payment_index=index, amount=97.0)
    assert r.status_code == 200, r.text
    assert await _books(session, auth, "1111", "1120", "6960") == {"1111": 0.0, "1120": 110.5, "6960": 0.0}


@pytest.mark.parametrize("doc_type, control", [("invoice", "1120"), ("bill", "2110")])
@pytest.mark.parametrize("undo", ["void", "refund", "refund_in_pieces"])
@pytest.mark.parametrize("rate, bank, fx", [(1.20, 121.20, 9.09), (1.11, 112.11, 0.0)])
@pytest.mark.asyncio
async def test_foreign_currency_payments_in_parts_clear_exactly_what_was_owed(client, session, auth, doc_type, control,
                                                                              undo, rate, bank, fx):
    """EUR 101 issued at 1.11 is 112.11. The first 50.50 clears 56.06 of it and the second, which
    settles it, the 56.05 left. Received at 1.20 that is 121.20 of cash and 9.09 of exchange
    difference; at the document's own rate no difference arises. Giving both payments back leaves
    112.11 owed again and nothing else."""
    sign = 1 if doc_type == "invoice" else -1
    doc = await _invoice(client, auth, 101.0, doc_type=doc_type, currency="EUR", conversion_rate=1.11)
    assert await _books(session, auth, control) == {control: sign * 112.11}
    paid = [await _pay(client, session, auth, doc, 50.5, conversion_rate=rate) for _ in range(2)]
    assert await _books(session, auth, "1111", control, "6960") == {"1111": sign * bank, control: 0.0, "6960": -sign * fx}

    for index in paid:
        if undo == "void":
            r = await client.post(f"/docs/{doc}/void-payment", headers=auth["headers"], json={"payment_index": index})
            assert r.status_code == 200, r.text
        for amount in {"refund": (50.5,), "refund_in_pieces": (20.0, 30.5)}.get(undo, ()):
            r = await _refund(client, doc, auth, payment_index=index, amount=amount)
            assert r.status_code == 200, r.text
    assert await _books(session, auth, "1111", control, "6960") == {"1111": 0.0, control: sign * 112.11, "6960": 0.0}


@pytest.mark.parametrize("doc_type, control", [("invoice", "1120"), ("bill", "2110")])
@pytest.mark.parametrize("undo", ["void", "refund"])
@pytest.mark.parametrize("currency, rate, total, parts, paid_at, owed, bank", [
    ("JPY", 0.006879, 18.0, (17.0, 1.0), 0.006879, 0.12, 0.12),
    ("JPY", 0.006879, 18.0, (17.0, 1.0), 0.008, 0.12, 0.15),
    ("JPY", 0.006879, 18.0, (1.0, 17.0), 0.004, 0.12, 0.07),
    ("JPY", 0.006879, 5.0, (1.0,) * 5, 0.006879, 0.03, 0.03),
    ("KWD", 1.0, 87.094, (34.628, 52.466), 1.0, 87.09, 87.09),
    ("KWD", 1.0, 87.094, (34.628, 52.466), 1.3, 87.09, 113.23),
])
@pytest.mark.asyncio
async def test_a_payment_worth_less_than_a_cent_leaves_nothing_owed(client, session, auth, doc_type, control, undo,
                                                                    currency, rate, total, parts, paid_at, owed, bank):
    """JPY 18 at 0.006879 is 0.12. The first 17 clear all of it (0.1169), so the last 1, 0.01 on its
    own, clears nothing. KWD 87.094 at 1 is 87.09: 34.63 and the 52.46 left, not 52.47. Paid at another
    rate the bank moves the cash (0.14 and 0.01; 0.00 and 0.07; 45.02 and 68.21) and the rest is an
    exchange difference. Giving the payments back leaves what was owed."""
    sign = 1 if doc_type == "invoice" else -1
    doc = await _invoice(client, auth, total, doc_type=doc_type, currency=currency, conversion_rate=rate)
    assert await _books(session, auth, control) == {control: sign * owed}
    paid = [await _pay(client, session, auth, doc, part, conversion_rate=paid_at) for part in parts]
    assert (await _state(session, auth, doc))["amount_outstanding"] == 0.0
    assert await _books(session, auth, "1111", control, "6960") == {
        "1111": sign * bank, control: 0.0, "6960": pytest.approx(sign * (owed - bank))}

    for index, part in zip(paid, parts):
        r = await _refund(client, doc, auth, payment_index=index, amount=part) if undo == "refund" else \
            await client.post(f"/docs/{doc}/void-payment", headers=auth["headers"], json={"payment_index": index})
        assert r.status_code == 200, r.text
    assert await _books(session, auth, "1111", control, "6960") == {"1111": 0.0, control: sign * owed, "6960": 0.0}


@pytest.mark.parametrize("doc_type, note_type, action, control", [
    ("invoice", "credit_note", "apply-to-invoice", "1120"), ("bill", "debit_note", "apply-to-bill", "2110")])
@pytest.mark.asyncio
async def test_a_credit_worth_less_than_a_cent_leaves_nothing_owed(client, session, auth, doc_type, note_type, action,
                                                                   control):
    """JPY 18 at 0.006879 is 0.12, credited by notes of 17 (0.12) and 1 (0.01). The first clears all
    of the document and the second nothing more, so its own 0.01 is an exchange difference."""
    sign = 1 if doc_type == "invoice" else -1
    r = await client.post("/crm/contacts", headers=auth["headers"], json={
        "name": "Example Trading", "contact_type": "customer" if doc_type == "invoice" else "vendor"})
    assert r.status_code == 200, r.text
    shared = {"currency": "JPY", "conversion_rate": 0.006879, "contact_id": r.json()["id"]}
    doc = await _invoice(client, auth, 18.0, doc_type=doc_type, **shared)
    for total in (17.0, 1.0):
        note = await _invoice(client, auth, total, doc_type=note_type, **shared)
        r = await client.post(f"/docs/{note}/{action}", headers=auth["headers"], json={
            "target_doc_id": doc, "amount": total, "date": "2026-03-05"})
        assert r.status_code == 200, r.text
    assert (await _state(session, auth, doc))["amount_outstanding"] == 0.0
    assert await _books(session, auth, control, "6960") == {control: 0.0, "6960": pytest.approx(sign * -0.01)}


@pytest.mark.parametrize("doc_type, note_type, action, control", [
    ("invoice", "credit_note", "apply-to-invoice", "1120"), ("bill", "debit_note", "apply-to-bill", "2110")])
@pytest.mark.parametrize("documents, notes", [
    ((101.0,), (50.5, 50.5)), ((50.5, 50.5), (101.0,))])
@pytest.mark.asyncio
async def test_credit_notes_in_parts_clear_exactly_what_was_owed(client, session, auth, doc_type, note_type, action,
                                                                 control, documents, notes):
    """EUR 101 at 1.11 is 112.11 and EUR 50.50 is 56.06. Two notes of 50.50 on a document of 101
    clear 56.06 and the 56.05 left, and a note of 101 on two documents of 50.50 gives 56.06 and the
    56.05 left: the 0.01 between the two sides is an exchange difference. Undoing the second
    application leaves 0.01 more on the side that was issued in one piece."""
    sign = 1 if doc_type == "invoice" else -1
    r = await client.post("/crm/contacts", headers=auth["headers"], json={
        "name": "Example Trading", "contact_type": "customer" if doc_type == "invoice" else "vendor"})
    assert r.status_code == 200, r.text
    shared = {"currency": "EUR", "conversion_rate": 1.11, "contact_id": r.json()["id"]}
    owed = [await _invoice(client, auth, total, doc_type=doc_type, **shared) for total in documents]
    credits = [await _invoice(client, auth, total, doc_type=note_type, **shared) for total in notes]
    issued = sum({101.0: 112.11, 50.5: 56.06}[total] * side
                 for side, totals in ((1, documents), (-1, notes)) for total in totals)
    assert await _books(session, auth, control) == {control: pytest.approx(sign * issued)}

    pairs = [(owed[i % len(owed)], credits[i % len(credits)]) for i in range(2)]
    for target, note in pairs:
        r = await client.post(f"/docs/{note}/{action}", headers=auth["headers"], json={
            "target_doc_id": target, "amount": 50.5, "date": "2026-03-05"})
        assert r.status_code == 200, r.text
    assert await _books(session, auth, control, "6960") == {control: 0.0, "6960": pytest.approx(sign * issued)}
    for doc in (*owed, *credits):
        assert (await _state(session, auth, doc))["amount_outstanding"] == 0.0

    index = (await _state(session, auth, pairs[1][0]))["payments"][-1]["index"]
    r = await client.post(f"/docs/{pairs[1][0]}/void-payment", headers=auth["headers"], json={"payment_index": index})
    assert r.status_code == 200, r.text
    assert await _books(session, auth, control, "6960") == {control: pytest.approx(sign * issued), "6960": 0.0}


@pytest.mark.parametrize("when", ["not-a-date", "2026-02-30", ""])
@pytest.mark.asyncio
async def test_a_refund_needs_a_real_date(client, session, auth, when):
    inv = await _invoice(client, auth, 100.0)
    index = await _pay(client, session, auth, inv, 100.0)

    r = await _refund(client, inv, auth, payment_index=index, amount=30.0, payment_date=when)
    assert r.status_code == 422, r.text
    assert await _books(session, auth, "1111") == {"1111": 100.0}
    assert (await _state(session, auth, inv))["amount_paid"] == 100.0


@pytest.mark.asyncio
async def test_a_refunded_payment_cannot_be_deleted(client, session, auth):
    inv = await _invoice(client, auth, 100.0)
    index = await _pay(client, session, auth, inv, 100.0)
    assert (await _refund(client, inv, auth, payment_index=index, amount=30.0)).status_code == 200

    r = await client.delete(f"/docs/{inv}/payments/{index}", headers=auth["headers"])
    assert r.status_code == 409, r.text
    assert await _books(session, auth, "1111", "1120") == {"1111": 70.0, "1120": 30.0}
