# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Lifecycle oracle for one provider receipt: after EVERY step of a sequence (a receipt, a
change of the provider's allocation, a person's allocation, a release, a refund piece, its
reversal or undo, a company reset with its orphaned shares recorded in other companies, a
fee, a dispute step, and the redelivery of any of them) four invariants hold:

I1  the active postings of the receipt, in every company, plus what is still unmatched,
    equal the amount received;
I2  the refund the Stripe balance reconciler finds for a provider refund equals the active
    net refund postings of that refund, every piece counted, reversed pieces not;
I3  every follow-on (late posting, refund, release) lands on the receipt's current
    allocation, however the payment arrived;
I4  a provider fee or dispute has one posting owner across redeliveries.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import text

from migration_support import maker, real_client, real_engine  # noqa: F401
from stripe_connector_support import (  # noqa: F401  (fixtures)
    doc_of, invoice, stripe_company, stripe_relay, sync, turned_on,
)
from test_split_payment_import import (
    PAID, _apply, _dispute, _refund, _reset, _second_company, _split, _two_open_invoices, _unmatched,
)

pytestmark = pytest.mark.asyncio

FEE = {"version": 1, "currency": "usd", "transaction_id": "txn_split", "total_minor": 320,
       "processor_minor": 320, "platform_minor": 0, "other_minor": 0}


async def _postings(co) -> list[tuple[str, dict]]:
    """Every active payment entry of pi_split on any document of any company: (company, entry)."""
    from celerp.services.payments import allocation_of, receipt_of
    async with maker(co.engine)() as s:
        rows = (await s.execute(text(
            "SELECT company_id, state FROM projections WHERE entity_type = 'doc'"))).all()
    return [(str(c), p) for c, state in rows for p in (state or {}).get("payments") or []
            if p.get("status") != "deleted" and receipt_of(allocation_of(p) or "") == "pi_split"]


async def _unmatched_minor(co) -> int:
    async with maker(co.engine)() as s:
        return int(await s.scalar(text(
            "SELECT COALESCE(SUM(amount_minor), 0) FROM unmatched_payments "
            "WHERE (reference = 'pi_split' OR reference LIKE 'pi_split:%') AND recorded_company IS NULL")))


async def _reconciled_refund(co, refund_id: str, kind: str = "refund") -> float:
    """What the Stripe balance reconciler finds posted for the refund *refund_id* (or, kind
    "refund_failure", its failure), in every company: the total of the journal entries it
    resolves (stripe_payouts._source_entries)."""
    from celerp.models.projections import Projection
    from celerp_accounting.stripe_payouts import _source_entries
    import uuid
    total = 0.0
    async with maker(co.engine)() as s:
        companies = (await s.execute(text("SELECT id FROM companies"))).scalars().all()
        for cid in companies:
            for je_id in await _source_entries(s, uuid.UUID(str(cid)), {"type": kind, "source": refund_id}) or []:
                je = await s.get(Projection, {"company_id": cid, "entity_id": je_id})
                total += sum(float(line.get("debit") or 0) for line in ((je.state or {}) if je else {}).get("entries") or [])
    return round(total, 2)


async def _owners(co, pattern: str) -> set[str]:
    async with maker(co.engine)() as s:
        return {str(c) for c in (await s.execute(text(
            "SELECT company_id FROM projections WHERE entity_id LIKE :e AND (state->>'status') = 'posted'"),
            {"e": pattern})).scalars()}


async def _count(co, pattern: str) -> int:
    async with maker(co.engine)() as s:
        return int(await s.scalar(text(
            "SELECT COUNT(*) FROM projections WHERE entity_id LIKE :e AND (state->>'status') = 'posted'"),
            {"e": pattern}))


async def invariants(co, received: float, *, refunds: dict[str, float] | None = None) -> None:
    """I1, I2 and I4 at this point of a sequence (I3 is each scenario's own assertion)."""
    posted = sum(float(p["amount"]) for _, p in await _postings(co))
    kept = await _unmatched_minor(co) / 100
    assert round(posted + kept, 2) == received, ("I1", posted, kept, received)
    for refund_id, net in (refunds or {}).items():
        assert await _reconciled_refund(co, refund_id) == net, ("I2", refund_id, net)
    assert await _count(co, "je:auto:%:online-fees:%") <= 1, "I4 fee"
    assert len(await _owners(co, "je:auto:%:dispute:dp_split:%")) <= 1, "I4 dispute"


async def _record(co, headers, reference: str, entity_id: str):
    r = await co.api.post("/payments/unmatched/record", headers=headers,
                          json={"reference": reference, "entity_id": entity_id})
    assert r.status_code == 200, r.text


# -- P1.1 receipt conservation --------------------------------------------------------------

async def test_a_changed_allocation_conserves_the_receipt(stripe_company):
    """$1,000: $600 on in_a and $400 unmatched; Stripe changes the allocation to $500 on in_a.
    After every step the postings plus what is unmatched are the $1,000 received, never $1,100."""
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _two_open_invoices(co, second=False)
    for shares in ((("in_a", 60000),), (("in_a", 50000),), (("in_a", 50000),), (("in_a", 60000),)):
        assert await receive_payment(_split(co, 100000, shares)) is True
        await invariants(co, 1000.0)


async def test_a_provider_allocation_after_a_manual_one_conserves_the_receipt(stripe_company):
    """$900: $600 on in_a, $300 left on the balance, which a person records on in_b. Stripe then
    allocates $300 to in_b as well: the receipt still holds $900, the person's record stays."""
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co, 90000, (("in_a", 60000),))) is True
    await invariants(co, 900.0)
    await _record(co, co.headers, "pi_split:balance", "doc:stripe:invoice:in_b")
    await invariants(co, 900.0)
    for _ in range(2):
        assert await receive_payment(_split(co, 90000, (("in_a", 60000), ("in_b", 30000)))) is True
        await invariants(co, 900.0)
    held = {p.get("allocation") for _, p in await _postings(co)}
    assert "pi_split:balance" in held, held


@pytest.mark.parametrize("moved, kept", [
    ((("in_a", 60000), ("in_b", 30000)), [("pi_split:in_a", 500.0)]),
    ((("in_a", 40000), ("in_b", 30000)), [("pi_split:balance:2", 100.0)]),
], ids=["onto_the_invoice_it_was_recorded_on", "more_onto_the_balance"])
async def test_what_stripe_takes_off_an_invoice_after_a_person_recorded_the_balance_stays_held(
        stripe_company, monkeypatch, moved, kept):
    """$900: $500 on in_a, $300 on in_b, $100 on the balance, which a person records on in_a. Stripe
    then moves in_a's share to $600 (the balance it had) or to $400 (more on the balance): the share
    taken off in_a is held again, on in_a or unmatched (for in_a when it no longer fits there, beside
    the person's balance record when it is more balance), never lost; back and forth, and again after
    a reset, the receipt holds the $900 at every step."""
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    first = _split(co, 90000, (("in_a", 50000), ("in_b", 30000)))
    assert await receive_payment(first) is True
    await _record(co, co.headers, "pi_split:balance", "doc:stripe:invoice:in_a")
    await invariants(co, 900.0)
    for step, payload in enumerate((_split(co, 90000, moved), _split(co, 90000, moved), first,
                                    _split(co, 90000, moved))):
        assert await receive_payment(payload) is True
        await invariants(co, 900.0)
        if step != 2:
            assert [(p["reference"], float(p["amount"])) for p in (await _unmatched(co))["items"]] == kept
    held = {p.get("allocation") for _, p in await _postings(co)}
    assert "pi_split:balance" in held, held
    await _reset(co, monkeypatch)
    for payload in (first, _split(co, 90000, moved)):
        assert await receive_payment(payload) is True
        await invariants(co, 900.0)


# -- P1.2 refund pieces -----------------------------------------------------------------------

async def test_a_refund_given_back_from_two_parts_is_reconciled_whole(stripe_company):
    """A kept $250 refund applied to in_b is given back from its $200 share and the $100 balance
    part a person recorded there: the balance reconciler finds $250, not one piece; undone it
    finds nothing, applied again it finds $250 once."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    delivery = _split(co, 90000, (("in_a", 60000), ("in_b", 20000)))
    assert await receive_payment(delivery) is True
    await _record(co, co.headers, "pi_split:balance", "doc:stripe:invoice:in_b")
    refund = {**_refund(co, "re_open", None), "amount_minor": 25000, "shares": delivery["shares"]}
    assert await receive_refund(refund) is True
    await invariants(co, 900.0, refunds={"re_open": 0.0})
    assert (await _apply(co, "re_open", "doc:stripe:invoice:in_b")).status_code == 200
    await invariants(co, 900.0, refunds={"re_open": 250.0})
    assert (await _apply(co, "re_open", None)).status_code == 200
    await invariants(co, 900.0, refunds={"re_open": 0.0})
    assert (await _apply(co, "re_open", "doc:stripe:invoice:in_b")).status_code == 200
    await invariants(co, 900.0, refunds={"re_open": 250.0})


async def test_a_failure_of_a_refund_a_person_applied_is_reconciled_as_the_failure(stripe_company):
    """A kept $250 refund a person applied to in_b, undone and applied again, then fails: the
    reconciler finds the standing $250 for the refund and the failure's $250 taking it back for
    the failure, never the person's undo as the failure."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    delivery = _split(co, 90000, (("in_a", 60000), ("in_b", 20000)))
    assert await receive_payment(delivery) is True
    await _record(co, co.headers, "pi_split:balance", "doc:stripe:invoice:in_b")
    refund = {**_refund(co, "re_open", None), "amount_minor": 25000, "shares": delivery["shares"]}
    assert await receive_refund(refund) is True
    for invoice in ("doc:stripe:invoice:in_b", None, "doc:stripe:invoice:in_b"):
        assert (await _apply(co, "re_open", invoice)).status_code == 200
    assert await _reconciled_refund(co, "re_open", "refund_failure") == 0.0
    assert await receive_refund({**refund, "transition": "reversed", "occurred_at": "2026-03-07T10:00:00+00:00"}) is True
    await invariants(co, 900.0, refunds={"re_open": 250.0})
    assert await _reconciled_refund(co, "re_open", "refund_failure") == 250.0


# -- P1.3 follow-ons on the current allocation -------------------------------------------------

async def _import_in_b(co) -> None:
    co.relay.change("invoice.finalized", invoice("in_b", number="EX-B", status="open", amount=30000))
    assert (await sync(co)).ok


async def test_a_refund_kept_before_its_invoice_was_imported_lands_on_that_share(stripe_company):
    """Stripe's credit note names in_b, not imported yet, so the refund waits. Once in_b is
    imported and the payment delivered again, the refund comes off in_b's share, never in_a's."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co, second=False)
    delivery = _split(co, 90000)
    assert await receive_payment(delivery) is True
    assert await receive_refund(_refund(co, "re_b", "in_b")) is True
    await invariants(co, 900.0)
    await _import_in_b(co)
    for _ in range(2):
        assert await receive_payment({**delivery, "entity_id": "doc:stripe:invoice:in_b"}) is True
        await invariants(co, 900.0)
    refunded = {p.get("allocation"): float(p.get("refunded") or 0) for _, p in await _postings(co)}
    assert refunded == {"pi_split:in_a": 0.0, "pi_split:in_b": 100.0}, refunded


async def test_a_share_released_while_unmatched_stays_released_once_posted(stripe_company):
    """Stripe is disconnected while in_b's share waits for its invoice; once in_b is imported and
    the payment delivered again, the share it posts is no longer linked to Stripe either."""
    from celerp.services.payments import receive_payment, receive_release
    co = stripe_company
    await _two_open_invoices(co, second=False)
    delivery = _split(co, 90000)
    assert await receive_payment(delivery) is True
    assert await receive_release({**delivery, "released_at": "2026-03-07T10:00:00+00:00"}) is True
    await invariants(co, 900.0)
    await _import_in_b(co)
    assert await receive_payment({**delivery, "entity_id": "doc:stripe:invoice:in_b"}) is True
    await invariants(co, 900.0)
    marks = {p.get("allocation"): p.get("stripe_released_at") for _, p in await _postings(co)}
    assert all(marks.values()), marks


async def test_a_split_payment_kept_whole_after_reset_is_released_whole(stripe_company, monkeypatch):
    """The company is reset and the payment delivered again: what it received is kept as one
    whole unmatched payment. Stripe's release then marks that whole payment, not only the
    share keys of the first allocation."""
    from celerp.services.payments import receive_payment, receive_release
    co = stripe_company
    await _two_open_invoices(co, second=False)
    delivery = _split(co, 90000, (("in_a", 60000), ("in_c", 30000)))
    assert await receive_payment(delivery) is True
    await _reset(co, monkeypatch)
    assert await receive_payment(delivery) is True
    await invariants(co, 900.0)
    assert await receive_release({**delivery, "released_at": "2026-03-07T10:00:00+00:00"}) is True
    async with maker(co.engine)() as s:
        rows = (await s.execute(text(
            "SELECT reference, released_at IS NOT NULL FROM unmatched_payments "
            "WHERE reference = 'pi_split' OR reference LIKE 'pi_split:%' ORDER BY reference"))).all()
    assert rows and all(released for _, released in rows), rows


# -- P1.4 one posting owner ---------------------------------------------------------------------

async def _third_company(co):
    """A third company holding a finalized invoice, made as the second is."""
    from company_backup_support import company, token
    from celerp_accounting.routes import seed_chart_of_accounts_hook
    cid = await company(co.engine, co.user, "Third Studio", "third-marker", settings={"currency": "USD"})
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


async def _orphan_shares_in_two_companies(co, monkeypatch):
    """The 900.00 split (in_a imported, in_c kept); the company is reset; a person of a second
    company records the in_c share and the payment is delivered again, the rest kept whole."""
    from celerp.services.payments import receive_payment
    await _two_open_invoices(co, second=False)
    delivery = _split(co, 90000, (("in_a", 60000), ("in_c", 30000)))
    assert await receive_payment(delivery) is True
    second = await _second_company(co)
    await _reset(co, monkeypatch)
    await _record(co, second.headers, "pi_split:in_c", second.invoice)
    # A company closure is settled by the relay delivering the payment again (the rest is kept whole).
    assert await receive_payment(delivery) is True
    await invariants(co, 900.0)
    return delivery, second


async def test_a_fee_keeps_its_one_posting_owner_after_another_company_records_a_share(stripe_company, monkeypatch):
    from celerp.services.payments import receive_fees
    co = stripe_company
    delivery, second = await _orphan_shares_in_two_companies(co, monkeypatch)
    fee = {"company_id": co.cid, "entity_id": "doc:stripe:invoice:in_a", "reference": "pi_split",
           "occurred_at": PAID, "fees": FEE}
    assert await receive_fees(fee) is True
    await invariants(co, 900.0)
    assert await _owners(co, "je:auto:%:online-fees:%") == {second.cid}
    third = await _third_company(co)
    await _record(co, third.headers, "pi_split", third.invoice)
    await invariants(co, 900.0)
    for _ in range(2):
        assert await receive_fees(fee) is True
        await invariants(co, 900.0)
    assert await _owners(co, "je:auto:%:online-fees:%") == {second.cid}


async def test_a_dispute_reinstatement_posts_where_its_withdrawal_did(stripe_company, monkeypatch):
    from celerp.services.payments import receive_dispute
    co = stripe_company
    delivery, second = await _orphan_shares_in_two_companies(co, monkeypatch)
    shares = (("in_a", 60000), ("in_c", 30000))

    def step(state, outcome=None):
        return _dispute(co, state, outcome=outcome, amount_minor=90000, received=90000, shares=shares)
    for state in ("created", "funds_withdrawn"):
        assert await receive_dispute(step(state)) is True
        await invariants(co, 900.0)
    assert await _owners(co, "je:auto:%:dispute:dp_split:%") == {second.cid}
    third = await _third_company(co)
    await _record(co, third.headers, "pi_split", third.invoice)
    for state, outcome in (("funds_reinstated", None), ("closed", "won"), ("funds_withdrawn", None)):
        assert await receive_dispute(step(state, outcome)) is True
        await invariants(co, 900.0)
    assert await _owners(co, "je:auto:%:dispute:dp_split:%") == {second.cid}
    assert await _count(co, "je:auto:%:dispute:dp_split:%") == 2


# -- Opening balances: one boundary for every door posting a provider payment -------------

async def test_a_split_paid_inside_the_opening_balances_is_kept_whole_off_the_books(stripe_company):
    """The opening balances already hold a payment made on or before their date (as Stripe's
    balance), so a split delivery posts no share of it: the receipt is kept unmatched whole,
    and I1 still holds with nothing posted."""
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _two_open_invoices(co, second=False)
    r = await co.api.patch("/companies/me/books", headers=co.headers,
                           json={"opening_balance_date": "2026-07-20"})
    assert r.status_code == 200, r.text
    assert await receive_payment(_split(co, 90000, (("in_a", 60000), ("in_c", 30000)))) is True
    await invariants(co, 900.0)
    assert await _postings(co) == []


async def test_a_refund_failure_naming_no_invoice_takes_back_its_original_application(stripe_company):
    """A refund Stripe's credit note applied to in_b fails, and the failure's delivery names no
    invoice any more: it still takes back the refund on in_b, where it was applied, never kept
    as a new refund nobody applied. Delivered again it changes nothing."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    applied = _refund(co, "re_b", "in_b")
    assert await receive_refund(applied) is True
    await invariants(co, 1000.0, refunds={"re_b": 100.0})
    failed = {**applied, "transition": "reversed", "stripe_invoice": None,
              "occurred_at": "2026-03-07T10:00:00+00:00"}
    for _ in range(2):
        assert await receive_refund(failed) is True
        await invariants(co, 1000.0, refunds={"re_b": 100.0})
        assert await _reconciled_refund(co, "re_b", "refund_failure") == 100.0
        refunded = {p.get("allocation"): float(p.get("refunded") or 0) for _, p in await _postings(co)}
        assert refunded == {"pi_split:in_a": 0.0, "pi_split:in_b": 0.0}, refunded
    async with maker(co.engine)() as s:
        kept = await s.scalar(text("SELECT count(*) FROM unmatched_refunds WHERE refund_id = 're_b'"))
    assert kept == 0


# -- Runtime: PostgreSQL concurrency, ledger rebuild, backup and restore ---------------------

async def _kept_and_posted(co, cid: str) -> tuple[list[tuple[str, str, float]], list[tuple[str, int]]]:
    """Company *cid*'s active pi_split postings (document, part, amount) and the pi_split rows
    still unmatched from it (reference, amount_minor), each sorted."""
    from celerp.services.payments import allocation_of, receipt_of
    async with maker(co.engine)() as s:
        docs = (await s.execute(text(
            "SELECT entity_id, state FROM projections WHERE company_id = :c AND entity_type = 'doc'"),
            {"c": cid})).all()
        kept = (await s.execute(text(
            "SELECT reference, amount_minor FROM unmatched_payments WHERE former_company = :c "
            "AND (reference = 'pi_split' OR reference LIKE 'pi_split:%') AND recorded_company IS NULL"),
            {"c": cid})).all()
    posted = [(eid, allocation_of(p), float(p["amount"])) for eid, state in docs
              for p in (state or {}).get("payments") or []
              if p.get("status") != "deleted" and receipt_of(allocation_of(p) or "") == "pi_split"]
    return sorted(posted), sorted((r, int(a)) for r, a in kept)


async def _books(co, cid: str) -> dict:
    """Company *cid*'s records: entity_id -> state."""
    async with co.engine.connect() as conn:
        rows = (await conn.execute(text(
            "SELECT entity_id, state::text FROM projections WHERE company_id = :c"), {"c": cid})).all()
    return {eid: state for eid, state in rows}


async def _trial(co, headers) -> dict:
    r = await co.api.get("/accounting/trial-balance", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("second", [((("in_a", 60000),)), ((("in_a", 50000), ("in_b", 30000)))],
                         ids=["same_allocation", "changed_allocation"])
async def test_two_deliveries_of_one_receipt_at_once_conserve_it(stripe_company, second):
    """Two deliveries of one $1,000 receipt arrive at the same moment on PostgreSQL (the same
    allocation twice, or Stripe's first and changed allocation): the receipt lock serializes
    them, so the postings plus what is unmatched are the $1,000 received, each share posted
    once. A delivery refused under the race is delivered again by Cloud and changes nothing."""
    import asyncio
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    payloads = [_split(co, 100000, (("in_a", 60000),)), _split(co, 100000, second)]
    results = await asyncio.gather(*(receive_payment(p) for p in payloads), return_exceptions=True)
    for payload, result in zip(payloads, results):
        if result is not True:
            assert await receive_payment(payload) is True, result
    await invariants(co, 1000.0)
    parts = [part for _, part, _ in (await _kept_and_posted(co, co.cid))[0]]
    assert len(parts) == len(set(parts)), parts
    for payload in payloads:
        assert await receive_payment(payload) is True
        await invariants(co, 1000.0)


async def test_after_the_oracle_sequences_the_ledger_rebuilds_and_the_backup_restores_as_stored(
        stripe_company, monkeypatch, tmp_path):
    """After an allocation Stripe changes and changes back, a person's record of the balance,
    Stripe's allocation of the same balance, a refund and its failure, rebuilding the ledger
    gives back exactly the stored records and trial balance, and the company's backup restored as a new company holds the
    same postings and trial balance. The unmatched payments are not company data (they outlive
    the company they name), so the restored postings plus the source's unmatched rows are still
    the $900 received."""
    from celerp.services.payments import receive_payment, receive_refund
    from company_backup_support import restore, download, token
    from test_helpers import mark_running
    from celerp.config import settings
    mark_running(monkeypatch, "celerp-accounting", "celerp-subscriptions")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    co = stripe_company
    await _two_open_invoices(co)
    for shares in ((("in_a", 60000),), (("in_a", 50000),), (("in_a", 60000),)):
        assert await receive_payment(_split(co, 90000, shares)) is True
    await _record(co, co.headers, "pi_split:balance", "doc:stripe:invoice:in_b")
    assert await receive_payment(_split(co, 90000, (("in_a", 60000), ("in_b", 30000)))) is True
    applied = _refund(co, "re_b", "in_b")
    assert await receive_refund(applied) is True
    assert await receive_refund({**applied, "transition": "reversed",
                                 "occurred_at": "2026-03-07T10:00:00+00:00"}) is True
    await invariants(co, 900.0)

    stored, trial = await _books(co, co.cid), await _trial(co, co.headers)
    r = await co.api.post("/ledger/rebuild", headers=co.headers)
    assert r.status_code == 200, r.text
    assert await _books(co, co.cid) == stored
    assert await _trial(co, co.headers) == trial

    source = await _kept_and_posted(co, co.cid)
    r = await restore(co.api, co.tok, await download(co.api, co.tok), mode="new_company")
    assert r.status_code == 201 and r.json()["outcome"] == "created", r.text
    copy = r.json()["company_id"]
    headers = {"Authorization": f"Bearer {await token(co.engine, co.user, copy)}"}
    restored = await _kept_and_posted(co, copy)
    assert restored[0] == source[0] and restored[1] == []
    assert round(sum(a for _, _, a in restored[0]) + sum(m for _, m in source[1]) / 100, 2) == 900.0
    assert await _trial(co, headers) == trial
