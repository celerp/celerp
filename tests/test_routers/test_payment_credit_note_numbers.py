# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A credit note applied to an invoice takes a place in its list of payments and posts no payment
entry. A cash payment recorded later under that same number did post its own entry, so taking the
cash payment back has to reach that entry."""
import random
import uuid

import pytest

from celerp.models.projections import Projection
from celerp.services.auto_je import payment_entry_ids
from celerp_accounting.statement_lines import _doc_payment
from test_routers.test_payment_give_back_histories import _event, _give_back, _old_delete, _old_pay, _row, _totals
from test_routers.test_payments import _create_and_finalize_invoice, _entry_statuses, _h, _pay_on, _register

pytestmark = pytest.mark.asyncio


async def _old_credit(session, inv, amount):
    """A credit note applied by an older release: listed as a payment, no index, no payment entry."""
    doc = await _row(session, inv)
    await _event(session, doc.company_id, inv, "doc", "doc.payment.received",
                 {"amount": amount, "method": "credit_note", "source_doc_id": f"doc:{uuid.uuid4()}",
                  "payment_date": "2026-01-10", "currency": "USD"}, str(uuid.uuid4()))


async def _cash_on_a_credit_notes_number(client, session, when):
    """60.00 cash and a 40.00 credit note; the cash is deleted and 55.00 entered, before or after the upgrade."""
    token = await _register(client)
    inv = await _create_and_finalize_invoice(client, token, 300.0)
    assert await _old_pay(session, inv, 60.0)
    await _old_credit(session, inv, 40.0)
    await _old_delete(session, inv, 0)
    if when == "before":
        assert await _old_pay(session, inv, 55.0)
    await session.commit()
    if when == "after":
        await _pay_on(client, token, inv, "2026-01-12", 55.0)
    pays = (await client.get(f"/docs/{inv}", headers=_h(token))).json()["payments"]
    assert [(p["index"], p["amount"]) for p in pays] == [(0, 40.0), (1, 55.0)]
    assert await _entry_statuses(session, inv) == {"0": "void", "1": "posted"}
    assert (await _totals(client, token))[0] == 55.0
    return token, inv


@pytest.mark.parametrize("when", ["before", "after"])
async def test_deleting_the_cash_takes_its_entry_off_the_bank(client, session, when):
    token, inv = await _cash_on_a_credit_notes_number(client, session, when)
    assert (await client.delete(f"/docs/{inv}/payments/1", headers=_h(token))).status_code == 200
    assert (await _totals(client, token))[0] == 0.0
    assert (await _entry_statuses(session, inv))["1"] == "void"


@pytest.mark.parametrize("when", ["before", "after"])
async def test_voiding_the_cash_says_nothing_of_a_missing_entry(client, session, when):
    token, inv = await _cash_on_a_credit_notes_number(client, session, when)
    await _give_back(client, token, inv, 1, "void", 55.0)
    assert (await _totals(client, token))[0] == 0.0
    assert not (await client.get(f"/docs/{inv}", headers=_h(token))).json()["payments"][1].get("no_entry")


@pytest.mark.parametrize("credit", [False, True], ids=["cash_only", "with_credit_notes"])
async def test_every_payment_keeps_the_entry_it_posted(client, session, credit):
    """Random payments, credit notes and deletions of older releases, against the book kept while writing them."""
    token = await _register(client)
    wrong = []
    for seed in range(40):
        rnd = random.Random(seed)
        inv = await _create_and_finalize_invoice(client, token, 9000.0)
        book, posted_under, steps = [], set(), []  # book: the number of each listed payment's entry, or None
        for k in range(rnd.randint(3, 7)):
            kind = rnd.choice(["pay", "pay", "pay", "del", "del"] + (["credit"] if credit else []))
            if kind == "del" and book:
                at = rnd.randrange(len(book))
                await _old_delete(session, inv, at)
                book.pop(at)
                steps.append(("del", at))
                continue
            number = len(book)
            if kind == "credit":
                await _old_credit(session, inv, 10.0 + k)
                book.append(None)
            else:
                posted = await _old_pay(session, inv, 10.0 + k)
                assert bool(posted) == (number not in posted_under), (seed, steps)
                book.append(number if posted else None)
                posted_under.add(number)
            steps.append((kind, number))
        await session.commit()
        session.expire_all()
        doc = await _row(session, inv)
        ids = await payment_entry_ids(session, doc.company_id, doc)
        said = None if ids is None else [None if i is None else int(i.rsplit(":", 1)[1]) for i in ids.values()]
        if any(s[0] == "del" for s in steps) and said != book:
            wrong.append((seed, steps, book, said))
    assert not wrong


async def _invoice_whose_draft_carried_a_payment(client, session):
    """An older release stored a draft with a payment on it. Issued, it holds none of that; two payments
    follow and the second is deleted."""
    token = await _register(client)
    other = await _create_and_finalize_invoice(client, token, 300.0)
    company_id, inv = (await _row(session, other)).company_id, f"doc:{uuid.uuid4()}"
    await _event(session, company_id, inv, "doc", "doc.created", {
        "doc_type": "invoice", "status": "draft", "currency": "USD", "total": 300.0, "subtotal": 300.0, "tax": 0.0,
        "issue_date": "2026-01-02", "doc_number": "OLD-1", "ref_id": "OLD-1", "contact_name": "Customer",
        "amount_paid": 20.0, "amount_outstanding": 280.0,
        "line_items": [{"name": "X", "quantity": 1, "unit_price": 300.0, "line_total": 300.0}],
        "payments": [{"index": 0, "amount": 20.0, "method": "transfer", "payment_date": "2026-01-05",
                      "status": "active"}]}, str(uuid.uuid4()))
    await session.commit()
    assert (await client.post(f"/docs/{inv}/finalize", headers=_h(token))).status_code == 200
    await _old_pay(session, inv, 60.0)
    await _old_pay(session, inv, 70.0)
    await _old_delete(session, inv, 1)
    await session.commit()
    row = await _row(session, inv)
    assert [p["amount"] for p in row.state["payments"]] == [60.0]
    return token, inv, company_id


async def test_a_bank_line_finds_the_payment_behind_its_entry(client, session):
    _, inv, company_id = await _invoice_whose_draft_carried_a_payment(client, session)
    entry_id = f"je:auto:{inv}:pay:0"
    entry = (await session.get(Projection, {"company_id": company_id, "entity_id": entry_id})).state
    assert await _doc_payment(session, company_id, entry_id, {**entry, "record_id": inv})


async def test_voiding_a_payment_after_a_paid_draft_finds_its_entry(client, session):
    token, inv, _ = await _invoice_whose_draft_carried_a_payment(client, session)
    await _give_back(client, token, inv, 0, "void", 60.0)
    assert not (await client.get(f"/docs/{inv}", headers=_h(token))).json()["payments"][0].get("no_entry")


async def test_deleting_a_payment_taken_after_a_paid_draft_takes_its_entry_off_the_bank(client, session):
    token, inv, _ = await _invoice_whose_draft_carried_a_payment(client, session)
    await _pay_on(client, token, inv, "2026-01-12", 55.0)
    assert (await client.delete(f"/docs/{inv}/payments/2", headers=_h(token))).status_code == 200
    assert (await _totals(client, token))[0] == 60.0
    assert (await _entry_statuses(session, inv))["2"] == "void"
