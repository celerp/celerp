# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Giving a payment back takes out what that payment moved, never another payment's entry,
whatever history the document has.

Releases before v1.5.0 named a payment's entry by its place in the list. Deleting a payment
moved the later ones up a place and voided the entry numbered by the place, and a payment
recorded at a place whose number was used before posted nothing. The helpers below write what
those releases wrote; the payments are then given back by this version. The expected totals
are worked out from the amounts: the bank starts at the posted entries, and each payment given
back takes its own amount off the bank and puts it back on the receivable."""
import html
import random
import re
import uuid

import httpx
import pytest
from sqlalchemy import select
from test_routers.test_payments import (_account_total, _create_and_finalize_invoice, _entry_statuses, _foreign_invoice, _h,
                                        _pay_on, _register)

pytestmark = pytest.mark.asyncio

BANK, RECEIVABLE = "1111", "1120"
NO_ENTRY = re.compile(r"\b(no|not have an?|without an?)( \w+){0,2} entry of its own\b", re.I)


async def _row(session, entity_id):
    from celerp.models.projections import Projection
    return (await session.execute(select(Projection).where(Projection.entity_id == entity_id)
                                  .execution_options(populate_existing=True))).scalar_one_or_none()


async def _event(session, company_id, entity_id, kind, event_type, data, key) -> None:
    """Write one event as an older release left it, past today's checks."""
    from celerp.models.ledger import LedgerEntry
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company
    await lock_company(session, company_id)
    entry = LedgerEntry(company_id=company_id, entity_id=entity_id, entity_type=kind, event_type=event_type,
                        data=data, actor_id=None, location_id=None, source="api", idempotency_key=key, metadata_={})
    session.add(entry)
    await session.flush()
    await ProjectionEngine.apply_event(session, entry)
    await session.flush()


async def _old_pay(session, inv, amount, rate=None, write_index=False) -> bool:
    """Record a payment as before v1.5.0; whether it posted an entry."""
    doc = await _row(session, inv)
    number = len(doc.state.get("payments") or [])
    data = {"amount": amount, "currency": doc.state.get("currency") or "USD", "method": "transfer",
            "payment_date": "2026-01-11", "bank_account": BANK}
    if rate:
        data["conversion_rate"] = rate
    if write_index:
        data["index"] = number
    await _event(session, doc.company_id, inv, "doc", "doc.payment.received", data, str(uuid.uuid4()))
    je = f"je:auto:{inv}:pay:{number}"
    if await _row(session, je) is not None:
        return False
    base = round(amount * (rate or 1), 2)
    await _event(session, doc.company_id, je, "journal_entry", "acc.journal_entry.created", {
        "memo": f"Auto JE for {inv} payment", "ts": "2026-01-11", "entries": [
            {"account": BANK, "debit": base, "credit": 0.0},
            {"account": RECEIVABLE, "debit": 0.0, "credit": base}]}, f"je:{inv}:invoice.paid:{number}:c")
    await _event(session, doc.company_id, je, "journal_entry", "acc.journal_entry.posted", {},
                 f"je:{inv}:invoice.paid:{number}:p")
    return True


async def _old_delete(session, inv, place) -> None:
    """Delete the payment at *place* as before v1.5.0, the entry numbered by the place voided."""
    doc = await _row(session, inv)
    await _event(session, doc.company_id, inv, "doc", "doc.payment.deleted", {"payment_index": place}, str(uuid.uuid4()))
    je = await _row(session, f"je:auto:{inv}:pay:{place}")
    if je is not None and je.state["status"] == "posted":
        await _event(session, doc.company_id, je.entity_id, "journal_entry", "acc.journal_entry.voided",
                     {"reason": "Deleted"}, f"je:{inv}:payment.deleted:{place}:void")


async def _history(session, inv, steps, **pay) -> None:
    """A positive step records that amount, ("delete", place) deletes."""
    for step in steps:
        if isinstance(step, tuple):
            await _old_delete(session, inv, step[1])
        else:
            await _old_pay(session, inv, step, **pay)
    await session.commit()


async def _give_back(client, token, inv, index, action, amount, **extra) -> None:
    """Give the whole payment back: voided, refunded, or 10.00 refunded and the rest voided."""
    if action != "void":
        r = await client.post(f"/docs/{inv}/refund", headers=_h(token), json={
            "payment_index": index, "payment_date": "2026-01-20",
            "amount": 10.0 if action == "part_then_void" else amount, **extra})
        assert r.status_code == 200, r.text
    if action != "refund":
        r = await client.post(f"/docs/{inv}/void-payment", headers=_h(token),
                              json={"payment_index": index, "refund_date": "2026-01-21"})
        assert r.status_code == 200, r.text


async def _rebuild(session, inv) -> None:
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company
    company_id = (await _row(session, inv)).company_id
    await lock_company(session, company_id)
    await ProjectionEngine.rebuild(session, company_id)
    await session.commit()


async def _totals(client, token) -> tuple[float, float]:
    return await _account_total(client, token, BANK), await _account_total(client, token, RECEIVABLE)


D = "delete"
# id: (steps under the old release, place given back, its amount, bank before)
HISTORIES = {
    # the number was used by a payment deleted since: this one posted nothing
    "start": ([300.0, (D, 0), 30.0], 0, 30.0, 0.0),
    "end": ([100.0, 150.0, (D, 1), 40.0], 1, 40.0, 100.0),
    "larger_than_the_deleted": ([20.0, (D, 0), 130.0], 0, 130.0, 0.0),
    "number_used_three_times": ([200.0, (D, 0), 30.0, (D, 0), 45.0], 0, 45.0, 0.0),
    # 70.00 moved from place 2 to 1; deleting it there voided nothing, so its entry is still posted
    "middle_twice": ([100.0, 40.0, 70.0, (D, 1), 25.0, (D, 1)], 1, 25.0, 170.0),
    "beside_one_with_an_entry": ([150.0, (D, 0), 30.0, 50.0], 0, 30.0, 50.0),
    # the number is held by a payment still on the list
    "number_still_held": ([100.0, 40.0, 70.0, (D, 0), 25.0], 2, 25.0, 110.0),
    # the payment has an entry of its own
    "moved_up": ([100.0, 40.0, 70.0, (D, 0)], 1, 70.0, 110.0),
    "own_entry_after_a_reused_number": ([150.0, (D, 0), 30.0, 50.0], 1, 50.0, 50.0),
    "never_deleted": ([100.0, 40.0], 1, 40.0, 140.0),
}


@pytest.mark.parametrize("action", ["void", "refund", "part_then_void"])
@pytest.mark.parametrize("history", HISTORIES)
async def test_a_payment_given_back_moves_its_own_amount(client, session, history, action):
    steps, place, amount, bank = HISTORIES[history]
    token = await _register(client)
    inv = await _create_and_finalize_invoice(client, token, 300.0)
    await _history(session, inv, steps)
    assert await _totals(client, token) == (bank, 300.0 - bank)
    others = await _entry_statuses(session, inv)

    await _give_back(client, token, inv, place, action, amount)
    after = (round(bank - amount, 2), round(300.0 - bank + amount, 2))
    assert await _totals(client, token) == after
    assert await _entry_statuses(session, inv) == others

    # A second void moves nothing more, and a rebuild leaves the balances as they are.
    r = await client.post(f"/docs/{inv}/void-payment", headers=_h(token),
                          json={"payment_index": place, "refund_date": "2026-01-22"})
    assert r.status_code == 409, r.text
    await _rebuild(session, inv)
    assert await _totals(client, token) == after


async def test_deleting_a_payment_without_an_entry_leaves_the_entry_of_another(client, session):
    """The 70.00 entry, left posted by the older deletions, is not the 25.00 payment's."""
    token = await _register(client)
    inv = await _create_and_finalize_invoice(client, token, 300.0)
    await _history(session, inv, HISTORIES["middle_twice"][0])
    before = await _entry_statuses(session, inv)
    assert before == {"0": "posted", "1": "void", "2": "posted"}
    await client.delete(f"/docs/{inv}/payments/1", headers=_h(token))
    assert await _entry_statuses(session, inv) == before


@pytest.mark.parametrize("seed", range(44))
async def test_random_old_histories(client, session, seed):
    """Every payment left by a random old history, and one recorded now, given back in random order."""
    rnd = random.Random(seed)
    token = await _register(client)
    inv = await _create_and_finalize_invoice(client, token, 1000.0)
    live, entries, steps = [], {}, []  # entries: by number, what is still posted
    for _ in range(rnd.randint(3, 8)):
        if live and rnd.random() < .45:
            place = rnd.randrange(len(live))
            live.pop(place)
            entries[place] = 0.0
            steps.append((D, place))
        else:
            amount = float(rnd.randint(11, 60))
            entries.setdefault(len(live), amount)
            live.append(amount)
            steps.append(amount)
    await _history(session, inv, steps)
    await _pay_on(client, token, inv, "2026-01-12", 33.0)
    payments = (await client.get(f"/docs/{inv}", headers=_h(token))).json()["payments"]
    assert [p["amount"] for p in payments] == [*live, 33.0], steps
    bank = sum(entries.values()) + 33.0
    assert await _totals(client, token) == (bank, 1000.0 - bank), steps
    rnd.shuffle(payments)
    for p in payments:
        action = rnd.choice(["void", "refund", "part_then_void"])
        await _give_back(client, token, inv, p["index"], action, p["amount"])
        bank -= p["amount"]
        assert await _totals(client, token) == (bank, 1000.0 - bank), (steps, p["index"], action)


async def _imported(client, session, token, amounts, **extra) -> str:
    """An invoice of 300 an older release imported with these payments on it, without today's mark."""
    from celerp.models.ledger import LedgerEntry
    inv = f"doc:{uuid.uuid4()}"
    paid = sum(amounts)
    r = await client.post("/docs/import", headers=_h(token), json={
        "entity_id": inv, "event_type": "doc.created", "source": "csv_import", "idempotency_key": f"imp:{inv}",
        "data": {"doc_type": "invoice", "status": "partial", "currency": "USD", "total": 300.0, "subtotal": 300.0,
                 "tax": 0.0, "issue_date": "2026-01-02", "doc_number": "OLD-1", "ref_id": "OLD-1",
                 "contact_name": "Customer", "amount_paid": paid, "amount_outstanding": 300.0 - paid,
                 "line_items": [{"name": "X", "quantity": 1, "unit_price": 300.0, "line_total": 300.0}],
                 "payments": [{"index": i, "amount": a, "method": "transfer", "payment_date": "2026-01-05",
                               "bank_account": BANK, "status": "active", "currency": "USD"}
                              for i, a in enumerate(amounts)], **extra}})
    assert r.status_code == 200, r.text
    created = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.entity_id == inv, LedgerEntry.event_type == "doc.created"))).scalar_one()
    created.metadata_ = {}
    await session.commit()
    return inv


@pytest.mark.parametrize("carried, steps, index_written, place, amount", [
    pytest.param([20.0], [250.0, (D, 1)], True, 0, 20.0, id="the_carried_payment"),
    pytest.param([20.0], [250.0, (D, 1), 60.0], False, 1, 60.0, id="one_at_a_deleted_number"),
    pytest.param([20.0], [250.0, (D, 1), 60.0], True, 1, 60.0, id="one_at_a_deleted_number_index_written"),
    pytest.param([20.0, 35.0], [90.0, (D, 0)], False, 0, 35.0, id="a_carried_payment_moved_up"),
    pytest.param([20.0], [250.0], False, 1, 250.0, id="one_with_an_entry"),
])
@pytest.mark.parametrize("action", ["void", "refund"])
async def test_a_document_imported_with_payments(client, session, carried, steps, index_written, place, amount, action):
    token = await _register(client)
    inv = await _imported(client, session, token, carried)
    await _history(session, inv, steps, write_index=index_written)
    bank, receivable = await _totals(client, token)
    await _give_back(client, token, inv, place, action, amount)
    assert await _totals(client, token) == (round(bank - amount, 2), round(receivable + amount, 2))


@pytest.mark.parametrize("parts", [(33.33,), (11.11, 22.22), (0.01, 33.32)])
async def test_foreign_payment_without_an_entry(client, session, parts):
    """USD 80.00 at 34.00 deleted, USD 33.33 at 36.70 recorded at its number: THB 1,223.21 leaves
    the bank (33.33 x 36.70 = 1,223.211), in one piece or several, not the THB 2,720.00."""
    token = await _register(client)
    inv = await _foreign_invoice(client, token, 100.0)
    await _history(session, inv, [80.0, (D, 0)], rate=34.0)
    await _history(session, inv, [33.33], rate=36.7)
    assert await _totals(client, token) == (0.0, 3500.0)
    for part in parts:
        await _give_back(client, token, inv, 0, "refund", part, conversion_rate=36.7)
    assert await _account_total(client, token, BANK) == -1223.21
    await _rebuild(session, inv)
    assert await _account_total(client, token, BANK) == -1223.21


@pytest.mark.parametrize("carried", [[], [5.0]])
async def test_foreign_payment_with_its_own_entry_after_a_deletion(client, session, carried):
    """An older entry moved both sides at the payment's rate, so giving it back moves both sides
    at that rate, also when the document was imported with a payment on it."""
    token = await _register(client)
    if carried:
        r = await client.patch("/companies/me/books", headers=_h(token), json={"currency": "THB"})
        assert r.status_code == 200, r.text
        inv = await _imported(client, session, token, carried, conversion_rate=35.0)
    else:
        inv = await _foreign_invoice(client, token, 100.0)
    start = await _totals(client, token)
    await _history(session, inv, [10.0], rate=34.0)
    await _history(session, inv, [33.33], rate=36.7)
    await _history(session, inv, [(D, len(carried))])
    assert await _totals(client, token) == (round(start[0] + 1223.21, 2), round(start[1] - 1223.21, 2))
    await _give_back(client, token, inv, len(carried), "void", 33.33)
    assert await _totals(client, token) == start


@pytest.mark.parametrize("action", ["void", "refund"])
@pytest.mark.parametrize("history, says", [("start", True), ("number_still_held", True), ("moved_up", False),
                                           ("never_deleted", False)])
async def test_the_document_says_when_a_payment_had_no_entry_of_its_own(client, session, monkeypatch, history, says, action):
    import celerp.main
    import ui.api_client as api
    from ui.app import app as ui_app

    def local(token=None, *, timeout=10.0, follow_redirects=True, bulk=False, headers=None):
        return httpx.AsyncClient(base_url="http://api", transport=httpx.ASGITransport(app=celerp.main.app),
                                 headers={**(headers or {}), **(_h(token) if token else {})},
                                 follow_redirects=follow_redirects, timeout=timeout)
    monkeypatch.setattr(api, "_local_client", local)
    steps, place, amount, _bank = HISTORIES[history]
    token = await _register(client)
    inv = await _create_and_finalize_invoice(client, token, 300.0)
    await _history(session, inv, steps)
    await _give_back(client, token, inv, place, action, amount)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ui_app), base_url="http://localhost",
                                 cookies={"celerp_token": token}) as page:
        r = await page.get(f"/docs/{inv}")
    assert r.status_code == 200 and "payments" in r.text.lower(), r.text[:300]
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(re.sub(
        r"<(script|style)\b.*?</\1>", "", r.text, flags=re.S))))
    assert bool(NO_ENTRY.search(text)) is says
