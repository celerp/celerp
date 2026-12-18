# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A customer disputes a card payment with their bank. Celerp Connect delivers each step of
the dispute (opened, the money taken from the account, the money given back, Stripe's
decision) as an invoice.dispute delivery, in order, after the payment. Each step is
recorded on the payment it disputes; the payment event is never deleted, so the invoice
stays paid. The money taken moves from the deposit account to Disputed payments, a won
dispute moves it back, and a lost one moves it to Payment dispute losses, each once, as an
automatic journal entry the company is told about. A delivery that names another company,
an invoice that is not there or does not hold the payment, another currency or more than
the payment posts nothing."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from migration_support import auth, code_config, maker, real_client, real_engine  # noqa: F401
from test_company_reset_payments import BOOKS, _harbor, _invoice, _paid
from test_stripe_refunds import _RefundCloud, _deliver_one, _doc, _ledger, _payment
from test_system_recovery_exact import _migration_history  # noqa: F401

pytestmark = pytest.mark.asyncio

PAID_AT = datetime(2026, 9, 1, 9, 0, tzinfo=timezone.utc)
_DISPUTE = ("company_id", "entity_id", "reference", "dispute_id", "state", "outcome", "amount_minor",
            "currency", "occurred_at", "context", "delivery_id")
DISPUTED, LOSSES, BANK = "1170", "6945", "1111"


def _at(days: int) -> datetime:
    return PAID_AT + timedelta(days=days)


class _DisputeCloud(_RefundCloud):
    def dispute(self, company_id, entity_id: str, state: str, occurred_at: datetime | None, *,
                outcome: str | None = None, amount_minor: int = 107000, currency: str = "usd",
                dispute_id: str = "dp_1", reference: str = "pi_1") -> None:
        self.deliveries.append({"kind": "dispute", "company_id": str(company_id), "entity_id": entity_id,
                                "reference": reference, "dispute_id": dispute_id, "state": state,
                                "outcome": outcome, "amount_minor": amount_minor, "currency": currency,
                                "occurred_at": occurred_at.isoformat() if occurred_at else None,
                                "context": BOOKS, "delivery_id": str(uuid.uuid4()), "acked": False})

    async def deliver(self) -> None:
        for d in [d for d in self.deliveries if not d["acked"]]:
            d["acked"] = await (_deliver_dispute(d) if d.get("kind") == "dispute" else _deliver_one(d))


async def _deliver_dispute(d: dict) -> bool:
    from celerp.gateway.client import GatewayClient
    gateway = GatewayClient(gateway_token="t", instance_id="i", gateway_url="wss://relay.invalid/ws")
    gateway._ws = object()
    acked = []

    async def send(ws, message):
        acked.append(message["payload"]["delivery_id"])
    gateway._send = send
    await gateway._handle_invoice_dispute({k: v for k, v in d.items() if k in _DISPUTE})
    return acked == [d["delivery_id"]]


async def _paid_invoice(engine, client, monkeypatch):
    """A company whose invoice of 1,070.00 USD a customer paid online."""
    boss, a, b = await _harbor(engine)
    invoice = await _invoice(client, engine, boss, a)
    cloud = _DisputeCloud(monkeypatch, engine)
    cloud.pay(a, invoice, "pi_1", paid_at=PAID_AT, books=BOOKS)
    await cloud.deliver()
    assert await _paid(engine, invoice) == [("pi_1", 1070.0)]
    return a, invoice, cloud


async def _dispute_entries(engine, entity_id) -> list[tuple[str, str, dict]]:
    """(journal entry, day, net debit per account) of each posted dispute entry of the invoice."""
    async with maker(engine)() as s:
        rows = (await s.execute(text("SELECT entity_id, state FROM projections WHERE entity_id LIKE :j"),
                                {"j": f"je:auto:{entity_id}:dispute:%"})).all()
    out = []
    for entity, je in sorted(rows):
        if je.get("status") != "posted":
            continue
        net: dict[str, Decimal] = {}
        for line in je["entries"]:
            net[line["account"]] = (net.get(line["account"], Decimal(0)) + Decimal(str(line.get("debit") or 0))
                                    - Decimal(str(line.get("credit") or 0)))
        out.append((entity.rsplit(":", 1)[-1], str(je.get("ts"))[:10], {k: v for k, v in net.items() if v}))
    return out


async def _notices(engine, company_id) -> list[str]:
    async with maker(engine)() as s:
        return list((await s.scalars(text(
            "SELECT title FROM notifications WHERE company_id = :c AND title LIKE '%dispute%' ORDER BY created_at"),
            {"c": str(company_id)})).all())


async def test_dispute_delivery_posts_auditable_adjustment(real_engine, real_client, monkeypatch):
    """Opened, the dispute is shown on the payment and posts nothing; the money taken moves from
    the deposit account to Disputed payments, once however often it is delivered. The payment
    stays on the invoice, which stays paid, and the company is told."""
    a, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.dispute(a, invoice, "created", _at(3))
    await cloud.deliver()
    payment = _payment(await _doc(real_engine, invoice))
    assert payment["disputes"]["dp_1"]["state"] == "created"
    assert await _dispute_entries(real_engine, invoice) == []

    cloud.dispute(a, invoice, "funds_withdrawn", _at(4))
    await cloud.deliver()
    cloud.deliveries[-1]["acked"] = False  # the acknowledgement was lost
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    assert await _dispute_entries(real_engine, invoice) == [
        ("funds_withdrawn", "2026-09-05", {DISPUTED: Decimal("1070"), BANK: Decimal("-1070")})]
    doc = await _doc(real_engine, invoice)
    assert doc["status"] == "paid" and _payment(doc)["status"] == "active"
    assert _payment(doc)["disputes"]["dp_1"]["state"] == "funds_withdrawn"
    ledger = await _ledger(real_engine, invoice)
    assert ledger.count("doc.payment.received") == 1 and ledger.count("doc.payment.disputed") == 2
    assert len(await _notices(real_engine, a)) == 2


async def test_dispute_won_reinstates(real_engine, real_client, monkeypatch):
    """A won dispute gives the money back: the reinstatement mirrors the withdrawal and the
    decision posts nothing more."""
    a, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.dispute(a, invoice, "created", _at(3))
    cloud.dispute(a, invoice, "funds_withdrawn", _at(3))
    cloud.dispute(a, invoice, "funds_reinstated", _at(40))
    cloud.dispute(a, invoice, "closed", None, outcome="won")
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    assert await _dispute_entries(real_engine, invoice) == [
        ("funds_reinstated", "2026-10-11", {DISPUTED: Decimal("-1070"), BANK: Decimal("1070")}),
        ("funds_withdrawn", "2026-09-04", {DISPUTED: Decimal("1070"), BANK: Decimal("-1070")})]
    dispute = _payment(await _doc(real_engine, invoice))["disputes"]["dp_1"]
    assert (dispute["state"], dispute["outcome"]) == ("closed", "won")


async def test_dispute_lost_moves_the_money_to_dispute_losses(real_engine, real_client, monkeypatch):
    a, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.dispute(a, invoice, "created", _at(3))
    cloud.dispute(a, invoice, "funds_withdrawn", _at(3))
    cloud.dispute(a, invoice, "closed", _at(60), outcome="lost")
    await cloud.deliver()

    assert await _dispute_entries(real_engine, invoice) == [
        ("funds_withdrawn", "2026-09-04", {DISPUTED: Decimal("1070"), BANK: Decimal("-1070")}),
        ("lost", "2026-10-31", {LOSSES: Decimal("1070"), DISPUTED: Decimal("-1070")})]
    doc = await _doc(real_engine, invoice)
    assert doc["status"] == "paid" and _payment(doc)["disputes"]["dp_1"]["outcome"] == "lost"


async def test_dispute_deliveries_validated_at_app(real_engine, real_client, monkeypatch):
    """Another company, an invoice that is not there, another currency or more than the payment:
    acknowledged and logged, nothing posted or recorded on the payment. One without its fields is
    not taken."""
    a, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.dispute(uuid.uuid4(), invoice, "funds_withdrawn", _at(3))
    cloud.dispute(a, "doc:not-there", "funds_withdrawn", _at(3))
    cloud.dispute(a, invoice, "funds_withdrawn", _at(3), currency="eur", dispute_id="dp_eur")
    cloud.dispute(a, invoice, "funds_withdrawn", _at(3), amount_minor=107001, dispute_id="dp_big")
    await cloud.deliver()
    assert all(d["acked"] for d in cloud.deliveries)
    assert await _dispute_entries(real_engine, invoice) == []
    assert not _payment(await _doc(real_engine, invoice)).get("disputes")

    from celerp.services.payments import receive_dispute
    assert await receive_dispute({"company_id": str(a), "entity_id": invoice, "reference": "pi_1"}) is False
    assert await receive_dispute({"company_id": str(a), "entity_id": invoice, "reference": "pi_1",
                                  "dispute_id": "dp_1", "state": "bogus", "amount_minor": 1,
                                  "currency": "usd"}) is False


async def test_an_inquiry_closed_with_a_warning_posts_nothing(real_engine, real_client, monkeypatch):
    """An inquiry opened and closed with a warning takes no money: both steps are shown, the
    company is told of each, and nothing moves."""
    a, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.dispute(a, invoice, "created", _at(5), dispute_id="dp_2")
    cloud.dispute(a, invoice, "closed", _at(31), outcome="warning_closed", dispute_id="dp_2")
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    assert await _dispute_entries(real_engine, invoice) == []
    assert _payment(await _doc(real_engine, invoice))["disputes"]["dp_2"]["outcome"] == "warning_closed"
    assert len(await _notices(real_engine, a)) == 2


async def test_a_dispute_delivered_before_its_payment_is_kept_until_it_arrives(real_engine, real_client, monkeypatch):
    """A step of a dispute that arrives before the payment it disputes is kept on the payment
    and taken; once the payment is recorded, the step posts on the day Stripe reported it and
    is told once."""
    boss, a, b = await _harbor(real_engine)
    invoice = await _invoice(real_client, real_engine, boss, a)
    cloud = _DisputeCloud(monkeypatch, real_engine)
    cloud.dispute(a, invoice, "funds_withdrawn", _at(3))
    await cloud.deliver()
    assert cloud.deliveries[0]["acked"]
    assert await _dispute_entries(real_engine, invoice) == [] and await _notices(real_engine, a) == []

    cloud.pay(a, invoice, "pi_1", paid_at=PAID_AT, books=BOOKS)
    await cloud.deliver()
    assert all(d["acked"] for d in cloud.deliveries)
    assert await _dispute_entries(real_engine, invoice) == [("funds_withdrawn", "2026-09-04", WITHDRAWN)]
    assert len(await _notices(real_engine, a)) == 1



async def test_a_dispute_on_an_invoice_that_is_gone_is_kept_and_told_as_waiting(real_engine, real_client,
                                                                               monkeypatch):
    """A step of a dispute naming an invoice no longer here is kept on its payment, as
    reported, and taken: the company is told it waits for an invoice holding the payment,
    and nothing is posted."""
    a, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.dispute(a, "doc:gone", "funds_withdrawn", _at(3), reference="pi_gone", dispute_id="dp_gone")
    await cloud.deliver()
    assert all(d["acked"] for d in cloud.deliveries)
    async with maker(real_engine)() as s:
        kept = await s.scalar(text("SELECT disputes FROM receipt_allocations WHERE reference = 'pi_gone'"))
    assert [st["state"] for st in kept["dp_gone"]["pending"]] == ["funds_withdrawn"]
    assert await _dispute_entries(real_engine, "doc:gone") == []
    assert await _notices(real_engine, a) == ["Card payment dispute dp_gone waiting for its invoice"]

WITHDRAWN = {DISPUTED: Decimal("1070"), BANK: Decimal("-1070")}
LOST = {LOSSES: Decimal("1070"), DISPUTED: Decimal("-1070")}
REINSTATED = {DISPUTED: Decimal("-1070"), BANK: Decimal("1070")}


@pytest.mark.parametrize("steps, expected", [
    # A lost dispute took the money whether or not its withdrawal was reported, and in any order.
    ([("created", 3, None), ("closed", 30, "lost")],
     [("funds_withdrawn", "2026-10-01", WITHDRAWN), ("lost", "2026-10-01", LOST)]),
    ([("created", 3, None), ("closed", 30, "lost"), ("funds_withdrawn", 4, None)],
     [("funds_withdrawn", "2026-10-01", WITHDRAWN), ("lost", "2026-10-01", LOST)]),
    ([("closed", 30, "lost"), ("created", 3, None), ("funds_withdrawn", 4, None), ("closed", 30, "lost")],
     [("funds_withdrawn", "2026-10-01", WITHDRAWN), ("lost", "2026-10-01", LOST)]),
    # Given back before its withdrawal arrived: taken and given back, Disputed payments clears.
    ([("created", 3, None), ("funds_reinstated", 40, None), ("funds_withdrawn", 4, None), ("closed", 60, "won")],
     [("funds_reinstated", "2026-10-11", REINSTATED), ("funds_withdrawn", "2026-10-11", WITHDRAWN)]),
    # Won after its withdrawal with no reinstatement reported: the win gives the money back.
    ([("created", 3, None), ("funds_withdrawn", 4, None), ("closed", 60, "won")],
     [("funds_reinstated", "2026-10-31", REINSTATED), ("funds_withdrawn", "2026-09-05", WITHDRAWN)]),
    # Won with no withdrawal: nothing was taken, nothing moves, then or when it arrives late.
    ([("created", 3, None), ("closed", 60, "won")], []),
    ([("created", 3, None), ("closed", 60, "won"), ("funds_withdrawn", 4, None)],
     [("funds_reinstated", "2026-09-05", REINSTATED), ("funds_withdrawn", "2026-09-05", WITHDRAWN)]),
], ids=["lost-no-withdrawal", "lost-before-withdrawal", "closed-first", "reinstated-before-withdrawal",
        "won-no-reinstatement", "won-nothing-taken", "won-then-late-withdrawal"])
async def test_a_dispute_posts_from_where_it_stands_in_any_order(steps, expected, real_engine, real_client,
                                                                  monkeypatch):
    """What a dispute has moved follows from every step reported so far, whatever order they
    arrive in or whichever are missing: each delivery posts only what its step adds, a replay
    posts nothing, Disputed payments clears once it is decided, and each step is told once."""
    a, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    for state, day, outcome in steps:
        cloud.dispute(a, invoice, state, _at(day), outcome=outcome)
        await cloud.deliver()
    cloud.deliveries[-1]["acked"] = False  # the acknowledgement was lost
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    assert await _dispute_entries(real_engine, invoice) == sorted(expected)
    assert len(await _notices(real_engine, a)) == len({state for state, _, _ in steps})


@pytest.mark.parametrize("outcome", ["lost", "won"])
async def test_a_dispute_of_the_whole_charge_after_a_partial_refund_is_recorded(outcome, real_engine, real_client,
                                                                                monkeypatch):
    """The cardholder may dispute the whole charge after part of it was refunded, and Stripe takes
    the whole disputed amount: it is recorded and posted in full."""
    a, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.refund(a, invoice, "re_1", 50000, _at(1))
    await cloud.deliver()
    cloud.dispute(a, invoice, "created", _at(3))
    cloud.dispute(a, invoice, "funds_withdrawn", _at(3))
    if outcome == "won":
        cloud.dispute(a, invoice, "funds_reinstated", _at(40))
    cloud.dispute(a, invoice, "closed", _at(60), outcome=outcome)
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    pay = _payment(await _doc(real_engine, invoice))
    assert (pay["refunded"], pay["disputes"]["dp_1"]["outcome"]) == (500.0, outcome)
    assert await _dispute_entries(real_engine, invoice) == sorted([
        ("funds_withdrawn", "2026-09-04", WITHDRAWN),
        ("lost", "2026-10-31", LOST) if outcome == "lost" else ("funds_reinstated", "2026-10-11", REINSTATED)])
    assert len(await _notices(real_engine, a)) == (4 if outcome == "won" else 3)


async def test_a_dispute_past_the_charge_or_in_another_currency_is_told_at_every_step(real_engine, real_client,
                                                                                      monkeypatch):
    """A dispute that cannot be recorded tells the company at each step, so a later withdrawal,
    reinstatement or close is never silent."""
    a, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    for state, day, outcome in (("created", 3, None), ("funds_withdrawn", 4, None), ("closed", 60, "lost")):
        cloud.dispute(a, invoice, state, _at(day), outcome=outcome, currency="eur")
    await cloud.deliver()
    cloud.deliveries[-1]["acked"] = False
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    assert await _dispute_entries(real_engine, invoice) == []
    assert len(await _notices(real_engine, a)) == 3


async def test_a_dispute_whose_account_is_not_chosen_waits_and_posts_once_it_is(
        real_engine, real_client, monkeypatch):
    """A company whose Disputed payments account is not chosen: the delivery is not taken and
    nothing is recorded, the company is told to choose it, and the next delivery after it is
    chosen records and posts the step once."""
    from celerp.accounting_roles import ROLES_KEY
    from celerp.services.company_lock import locked_company
    a, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    async with maker(real_engine)() as s:
        company = await locked_company(s, a)
        roles = dict(company.settings[ROLES_KEY])
        roles.pop("disputed_payments")
        company.settings = {**company.settings, ROLES_KEY: roles}
        await s.commit()

    cloud.dispute(a, invoice, "funds_withdrawn", _at(3))
    await cloud.deliver()
    assert cloud.deliveries[-1]["acked"] is False
    assert await _dispute_entries(real_engine, invoice) == []
    assert not _payment(await _doc(real_engine, invoice)).get("disputes")
    async with maker(real_engine)() as s:
        unmapped = (await s.scalars(text(
            "SELECT body FROM notifications WHERE company_id = :c AND priority = 'high'"),
            {"c": str(a)})).all()
    assert any("Disputed payments" in body for body in unmapped)

    async with maker(real_engine)() as s:
        company = await locked_company(s, a)
        company.settings = {**company.settings, ROLES_KEY: {**company.settings[ROLES_KEY],
                                                            "disputed_payments": DISPUTED}}
        await s.commit()
    await cloud.deliver()
    await cloud.deliver()
    assert all(d["acked"] for d in cloud.deliveries)
    assert await _dispute_entries(real_engine, invoice) == [
        ("funds_withdrawn", "2026-09-04", {DISPUTED: Decimal("1070"), BANK: Decimal("-1070")})]


async def test_a_dispute_after_stripe_was_disconnected_is_still_recorded(real_engine, real_client, monkeypatch):
    """Stripe disconnected after the payment: the bank can still take the money back, so a
    dispute delivered later is recorded and posted on the payment as before."""
    a, invoice, cloud = await _paid_invoice(real_engine, real_client, monkeypatch)
    cloud.release(a, invoice, _at(1))
    cloud.dispute(a, invoice, "funds_withdrawn", _at(3))
    await cloud.deliver()

    assert all(d["acked"] for d in cloud.deliveries)
    payment = _payment(await _doc(real_engine, invoice))
    assert payment.get("stripe_released_at") and payment["disputes"]["dp_1"]["state"] == "funds_withdrawn"
    assert await _dispute_entries(real_engine, invoice) == [
        ("funds_withdrawn", "2026-09-04", {DISPUTED: Decimal("1070"), BANK: Decimal("-1070")})]


# --- Lifecycle through a company reset (keep_company_disputes, _place_receipt_disputes) ---
# A split payment pi_split of 1000.00 (stripe_connector_support); its dispute dp_split.

from company_backup_support import _data_dir  # noqa: E402,F401  (fixture)
from stripe_connector_support import ledger_count, stripe_company, stripe_relay  # noqa: E402,F401  (fixtures)
from test_split_payment_import import (  # noqa: E402
    _dispute, _journal, _other_doc, _reset, _second_company, _split, _two_open_invoices,
)

_HELD_OFF = (("in_c", 90000),)  # Stripe's allocation giving the payment to an invoice not imported here


async def _dispute_history(engine, company_id, dispute_id: str = "dp_split") -> list[tuple]:
    """The company's ledger of a dispute's steps, in order, with the facts each was checked on."""
    async with maker(engine)() as s:
        rows = (await s.execute(text(
            "SELECT data FROM ledger WHERE company_id = :c AND event_type = 'doc.payment.disputed' "
            "ORDER BY id"), {"c": str(company_id)})).scalars().all()
    return [(d["state"], d.get("outcome"), d["amount_minor"], d["currency"], d.get("occurred_at"),
             d.get("limit_minor")) for d in rows if d.get("dispute_id") == dispute_id]


async def _moved_off_with_a_later_step_kept(co):
    """Funds withdrawn while in_a holds its share; Stripe then gives the payment to in_c (not
    imported here), so the dispute is kept on the payment as recorded; Stripe then closes it
    lost, kept on the payment after the move."""
    from celerp.services.payments import receive_dispute, receive_payment
    await _two_open_invoices(co, second=False)
    assert await receive_payment(_split(co, 90000, shares=(("in_a", 60000), ("in_c", 30000)))) is True
    assert await receive_dispute(_dispute(co, "funds_withdrawn", amount_minor=90000, received=90000,
                                          shares=(("in_a", 60000), ("in_c", 30000)))) is True
    assert await receive_payment(_split(co, 90000, shares=_HELD_OFF)) is True
    lost = {**_dispute(co, "closed", outcome="lost", amount_minor=90000, received=90000, shares=_HELD_OFF),
            "occurred_at": "2026-03-20T10:00:00+00:00"}
    assert await receive_dispute(lost) is True
    return lost


async def test_reset_rebuilds_dispute_lifecycle_without_loss(stripe_company, monkeypatch):
    """A dispute moved off with its share, a later step kept on the payment after the move, then
    the company that posted the withdrawal is reset and another company records the share: every
    step is posted there once, in order, on its original facts, and delivering it again adds none."""
    from celerp.services.payments import receive_dispute
    co = stripe_company
    lost = await _moved_off_with_a_later_step_kept(co)
    before = await _dispute_history(co.engine, co.cid)
    assert [s for s, *_ in before] == ["funds_withdrawn"], "precondition: the withdrawal is posted here"
    other = await _second_company(co)
    await _reset(co, monkeypatch)
    r = await co.api.post("/payments/unmatched/record", headers=other.headers,
                          json={"reference": "pi_split:in_c", "entity_id": other.invoice})
    assert r.status_code == 200, r.text

    history = await _dispute_history(co.engine, other.cid)
    assert history == [
        before[0],
        ("closed", "lost", 90000, "usd", lost["occurred_at"], 90000),
    ], "the step kept on the payment after the move was lost by the reset"
    journals = await _journal(SimpleNamespace(engine=co.engine, cid=other.cid), other.invoice, "dispute")
    assert len(journals) == 2, "the withdrawal and the loss are each posted once in the books that hold them"

    assert await receive_dispute(lost) is True  # delivered again: nothing new
    assert await _dispute_history(co.engine, other.cid) == history


async def test_a_kept_step_is_posted_whatever_another_receipt_named_the_same(stripe_company):
    """A dispute delivered before its payment is kept on the payment. An unrelated ledger entry
    of another company carries the same step name (a different payment, not a dispute): the step
    is still posted once the payment's invoice holds it."""
    from celerp.services.payments import dispute_step_key, receive_dispute, receive_payment
    co = stripe_company
    await _two_open_invoices(co)
    other = await _second_company(co)
    async with maker(co.engine)() as s:
        await s.execute(text(
            "INSERT INTO ledger (company_id, entity_id, entity_type, event_type, data, actor_id, "
            "location_id, source, idempotency_key, ts) SELECT :c, :e, 'doc', 'doc.note_added', "
            "CAST(:d AS JSON), actor_id, NULL, 'stripe', :k, ts FROM ledger WHERE company_id = :c "
            "ORDER BY id LIMIT 1"),
            {"c": other.cid, "e": other.invoice, "d": '{"reference": "pi_other"}',
             "k": dispute_step_key("dp_split", "created")})
        await s.commit()
    assert await receive_dispute(_dispute(co, "created")) is True
    assert await receive_payment(_split(co)) is True
    assert [s for s, *_ in await _dispute_history(co.engine, co.cid)] == ["created"], (
        "a kept step was dropped because an unrelated entry carries its name")


async def test_a_reset_refuses_a_kept_step_whose_facts_conflict_with_the_posted_one(stripe_company, monkeypatch):
    """The payment keeps a step of the dispute whose amount differs from the one the company's
    books posted for the same step: the reset never overwrites either; it is refused whole."""
    from celerp.services.payments import Refused, keep_company_disputes
    from celerp.models.payment_closure import ReceiptAllocation
    from sqlalchemy import select
    co = stripe_company
    await _moved_off_with_a_later_step_kept(co)
    async with maker(co.engine)() as s:
        row = await s.scalar(select(ReceiptAllocation).where(ReceiptAllocation.reference == "pi_split"))
        disputes = {k: dict(v) for k, v in (row.disputes or {}).items()}
        posted = (await _dispute_history(co.engine, co.cid))[0]
        conflicting = {"state": "funds_withdrawn", "outcome": None, "amount_minor": posted[2] - 1,
                       "currency": posted[3], "occurred_at": posted[4], "limit_minor": posted[5]}
        disputes["dp_split"]["pending"] = [conflicting, *disputes["dp_split"].get("pending", [])]
        row.disputes = disputes
        await s.commit()
    async with maker(co.engine)() as s:
        with pytest.raises(Refused):
            await keep_company_disputes(s, uuid.UUID(co.cid))


async def _kept_steps(engine) -> dict[str, list[tuple]]:
    """The steps pi_split keeps of each dispute, as _dispute_history reads a posted one."""
    async with maker(engine)() as s:
        disputes = (await s.execute(text(
            "SELECT disputes FROM receipt_allocations WHERE reference = 'pi_split'"))).scalar() or {}
    return {i: [(p["state"], p.get("outcome"), p["amount_minor"], p["currency"], p.get("occurred_at"),
                 p.get("limit_minor")) for p in d.get("pending") or []] for i, d in disputes.items()}


async def test_repeated_resets_keep_every_step_and_leave_other_disputes(stripe_company, monkeypatch):
    """Two steps of one dispute (one posted, one kept after the move) and another dispute the
    payment kept before any invoice held it: a reset keeps all of them, as checked; a person of
    another company records the share and each is posted there once; delivered again, nothing
    new; that company reset in turn keeps the same steps on the same facts."""
    from celerp.services.payments import receive_dispute
    co = stripe_company
    lost = await _moved_off_with_a_later_step_kept(co)
    unrelated = {**_dispute(co, "created", amount_minor=5000, received=90000, shares=_HELD_OFF),
                 "dispute_id": "dp_other"}
    assert await receive_dispute(unrelated) is True
    withdrawn = (await _dispute_history(co.engine, co.cid))[0]
    closed = ("closed", "lost", 90000, "usd", lost["occurred_at"], 90000)
    created = ("created", None, 5000, "usd", unrelated["occurred_at"], 90000)
    other = await _second_company(co)
    await _reset(co, monkeypatch)
    assert await _kept_steps(co.engine) == {"dp_split": [withdrawn, closed], "dp_other": [created]}

    r = await co.api.post("/payments/unmatched/record", headers=other.headers,
                          json={"reference": "pi_split:in_c", "entity_id": other.invoice})
    assert r.status_code == 200, r.text
    posted = {"dp_split": [withdrawn, closed], "dp_other": [created]}
    assert {d: await _dispute_history(co.engine, other.cid, d) for d in posted} == posted
    for delivery in (lost, unrelated):
        assert await receive_dispute(delivery) is True
    assert {d: await _dispute_history(co.engine, other.cid, d) for d in posted} == posted
    journals = await _journal(SimpleNamespace(engine=co.engine, cid=other.cid), other.invoice, "dispute")
    assert len(journals) == 2, "the withdrawal and the loss are posted once; the inquiry posts nothing"

    r = await co.api.post("/companies/me/reset", json={"company_name": "Second Studio"}, headers=other.headers)
    assert r.status_code == 200, r.text
    assert await _kept_steps(co.engine) == posted, "a second reset lost or changed a kept step"


async def test_a_kept_step_follows_a_withdrawal_a_restored_copy_still_holds(stripe_company, _data_dir, monkeypatch):
    """A copy restored from a backup still holds the share and the withdrawal posted on it. The
    company is reset and a person of another company records the rest of the payment: the loss
    kept on the payment is posted in the copy, after its withdrawal, with no further delivery,
    and nothing of the dispute is posted in the other company."""
    from celerp.services.payments import receive_dispute, receive_payment
    from company_backup_support import released_backup, restore_as_new
    co = stripe_company
    await _two_open_invoices(co, second=False)
    shares = (("in_a", 60000), ("in_c", 30000))
    assert await receive_payment(_split(co, 90000, shares=shares)) is True
    assert await receive_dispute(_dispute(co, "funds_withdrawn", amount_minor=90000, received=90000,
                                          shares=shares)) is True
    copy = await restore_as_new(co, await released_backup(co))
    withdrawn = (await _dispute_history(co.engine, co.cid))[0]
    assert await receive_payment(_split(co, 90000, shares=_HELD_OFF)) is True
    lost = {**_dispute(co, "closed", outcome="lost", amount_minor=90000, received=90000, shares=_HELD_OFF),
            "occurred_at": "2026-03-20T10:00:00+00:00"}
    assert await receive_dispute(lost) is True
    other = await _second_company(co)
    await _reset(co, monkeypatch)

    r = await co.api.post("/payments/unmatched/record", headers=other.headers,
                          json={"reference": "pi_split:in_c", "entity_id": other.invoice})
    assert r.status_code == 200, r.text
    assert await _dispute_history(co.engine, copy) == [
        withdrawn, ("closed", "lost", 90000, "usd", lost["occurred_at"], 90000)]
    assert await _dispute_history(co.engine, other.cid) == []
    assert await _kept_steps(co.engine) == {}


async def test_a_step_posted_before_limits_were_kept_takes_the_limit_its_payment_keeps(stripe_company, monkeypatch):
    """A posted step written before steps carried the amount they were checked against, and the
    same step kept on the payment with that amount: the reset keeps the step with the kept
    amount and refuses nothing (only facts both sides checked are compared)."""
    co = stripe_company
    await _moved_off_with_a_later_step_kept(co)
    async with maker(co.engine)() as s:
        await s.execute(text(
            "UPDATE ledger SET data = CAST(CAST(data AS JSONB) - 'limit_minor' AS JSON) "
            "WHERE company_id = :c AND event_type = 'doc.payment.disputed'"), {"c": co.cid})
        await s.commit()
    unlimited = (await _dispute_history(co.engine, co.cid))[0]
    assert unlimited[5] is None, "precondition: the posted step carries no limit"
    async with maker(co.engine)() as s:
        disputes = (await s.execute(text(
            "SELECT disputes FROM receipt_allocations WHERE reference = 'pi_split'"))).scalar()
        disputes["dp_split"]["pending"] = [{"state": "funds_withdrawn", "outcome": None, "amount_minor": unlimited[2],
                                            "currency": unlimited[3], "occurred_at": unlimited[4],
                                            "limit_minor": 90000}, *disputes["dp_split"]["pending"]]
        await s.execute(text("UPDATE receipt_allocations SET disputes = CAST(:d AS JSON) WHERE reference = 'pi_split'"),
                        {"d": json.dumps(disputes)})
        await s.commit()
    await _reset(co, monkeypatch)
    assert (await _kept_steps(co.engine))["dp_split"][0] == (*unlimited[:5], 90000)
