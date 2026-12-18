# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A Stripe balance move whose source another import posts (a refund and its failure, a
payout and its failure or cancellation, a dispute's withdrawal or reinstatement) moves the
Stripe balance by its net: the source posts the move's amount, and the fee Stripe takes or
gives back in the same move (a dispute fee, an instant payout fee) posts through the balance
sync against Online payment fees. Either way the Stripe balance bank moves exactly as Stripe's
balance did, and a move whose amount its source has not posted is listed."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from company_backup_support import token
from migration_support import auth, code_config, maker, real_client, real_engine  # noqa: F401
from test_company_reset_payments import BOOKS, _add_account, _company_settings, _harbor, _invoice, _paid
from test_payment_disputes import BANK, PAID_AT, _at, _DisputeCloud
from test_system_recovery_exact import _migration_history  # noqa: F401

pytestmark = pytest.mark.asyncio

PAYOUT_BANK = "1115"


async def _stripe_books(engine, client, monkeypatch):
    """An invoice of 1,070.00 USD paid online into the Stripe balance bank (BANK), with a bank
    payouts arrive in."""
    from celerp_accounting.models import BankAccount
    boss, a, _b = await _harbor(engine)
    invoice = await _invoice(client, engine, boss, a)
    cloud = _DisputeCloud(monkeypatch, engine)
    cloud.pay(a, invoice, "pi_1", paid_at=PAID_AT, books=BOOKS)
    await cloud.deliver()
    assert await _paid(engine, invoice) == [("pi_1", 1070.0)]
    async with maker(engine)() as s:
        s.add(BankAccount(id=uuid.uuid4(), company_id=a, chart_account_code=BANK, bank_name="Stripe balance",
                          account_number="", bank_type="checking", currency="USD", opening_balance=0.0))
        await s.commit()
    await _add_account(engine, a, PAYOUT_BANK)
    await _company_settings(engine, a, stripe_deposit_account=BANK, stripe_payout_bank=PAYOUT_BANK)
    return auth(await token(engine, boss, a)), a, invoice, cloud


async def _balance(client, headers, code: str) -> Decimal:
    r = await client.get(f"/accounting/ledger/{code}", headers=headers)
    assert r.status_code == 200, r.text
    return Decimal(str(r.json()["closing_balance"]))


async def _fees(engine, company_id) -> str:
    from celerp.accounting_roles import R
    from celerp.services.account_roles import resolve
    async with maker(engine)() as s:
        return await resolve(s, company_id, R.ONLINE_PAYMENT_FEES)


def _move(tid: str, kind: str, source: str, amount: int, fee: int, days: int) -> dict:
    return {"id": tid, "object": "balance_transaction", "type": kind, "source": source, "amount": amount,
            "fee": fee, "net": amount - fee, "currency": "usd", "created": int(_at(days).timestamp())}


def _payout(status: str) -> dict:
    """Payout po_1 made on day 5; one failed or canceled was returned to the balance on day 6
    (its failure balance transaction, expanded as the relay serves it)."""
    returned = {} if status == "paid" else {"failure_balance_transaction": {
        "id": "txn_back", "object": "balance_transaction", "created": int(_at(6).timestamp())}}
    return {"id": "po_1", "object": "payout", "amount": 50000, "currency": "usd", "status": status,
            "created": int(_at(5).timestamp()), **returned}


async def _pay_out(company_id, cloud, invoice, *, status: str) -> None:
    from celerp_accounting.stripe_payouts import record_stripe_payout
    assert await record_stripe_payout(str(company_id), _payout("paid")) == "created"
    if status != "paid":
        assert await record_stripe_payout(str(company_id), _payout(status)) == "created"


async def _refund(company_id, cloud, invoice, *, refund_id: str, reversed_: bool = False) -> None:
    cloud.refund(company_id, invoice, refund_id, 20000, _at(5))
    if reversed_:
        cloud.refund(company_id, invoice, refund_id, 20000, _at(6), transition="reversed")
    await cloud.deliver()


async def _dispute(company_id, cloud, invoice, *, reinstated: bool = False) -> None:
    cloud.dispute(company_id, invoice, "funds_withdrawn", _at(4))
    if reinstated:
        cloud.dispute(company_id, invoice, "funds_reinstated", _at(9))
    await cloud.deliver()


# Every type whose amount another import posts: (type, source, the move's amount in cents,
# what posts its source). The fee is Stripe's: taken when the money leaves, given back when it
# returns.
CARRIED = {
    "refund": ("re_1", -20000, lambda a, c, i: _refund(a, c, i, refund_id="re_1")),
    "payment_refund": ("pyr_1", -20000, lambda a, c, i: _refund(a, c, i, refund_id="pyr_1")),
    "refund_failure": ("re_1", 20000, lambda a, c, i: _refund(a, c, i, refund_id="re_1", reversed_=True)),
    "payout": ("po_1", -50000, lambda a, c, i: _pay_out(a, c, i, status="paid")),
    "payout_failure": ("po_1", 50000, lambda a, c, i: _pay_out(a, c, i, status="failed")),
    "payout_cancel": ("po_1", 50000, lambda a, c, i: _pay_out(a, c, i, status="canceled")),
    "adjustment": ("dp_1", -107000, lambda a, c, i: _dispute(a, c, i)),
    "adjustment_reinstated": ("dp_1", 107000, lambda a, c, i: _dispute(a, c, i, reinstated=True)),
}


@pytest.mark.parametrize("status", ["paid", "failed"])
@pytest.mark.parametrize("minor", [50000, -10000])
async def test_a_payout_moves_the_stripe_bank_as_stripe_moved_its_balance(minor, status, real_engine, real_client,
                                                                          monkeypatch):
    """Stripe bank equals Stripe balance after a payout in either direction: a payout takes
    its amount off the balance into the payout bank, a negative one (Stripe debits the payout
    bank to cover a negative balance) puts it on the balance from the payout bank, and one
    that failed leaves both banks where they were."""
    from celerp_accounting.stripe_payouts import record_stripe_payout
    headers, a, _invoice, _cloud = await _stripe_books(real_engine, real_client, monkeypatch)
    before = {code: await _balance(real_client, headers, code) for code in (BANK, PAYOUT_BANK)}
    assert await record_stripe_payout(str(a), {**_payout("paid"), "amount": minor}) == "created"
    if status == "failed":
        assert await record_stripe_payout(str(a), {**_payout("failed"), "amount": minor}) == "created"
    left_stripe = Decimal(minor) / 100 if status == "paid" else Decimal(0)
    moved = {code: await _balance(real_client, headers, code) - before[code] for code in (BANK, PAYOUT_BANK)}
    assert moved == {BANK: -left_stripe, PAYOUT_BANK: left_stripe}


async def test_a_payout_of_zero_posts_no_transfer(real_engine, real_client, monkeypatch):
    """A payout Stripe made for 0 moved no money: nothing is posted under its key and both
    banks stay where they were."""
    from celerp_accounting.routes import posted_transfer
    from celerp_accounting.stripe_payouts import record_stripe_payout
    headers, a, _invoice, _cloud = await _stripe_books(real_engine, real_client, monkeypatch)
    before = {code: await _balance(real_client, headers, code) for code in (BANK, PAYOUT_BANK)}
    assert await record_stripe_payout(str(a), {**_payout("paid"), "amount": 0}) == "noop"
    async with maker(real_engine)() as s:
        assert await posted_transfer(s, a, "stripe-payout:po_1", provider=True) is None
    assert {code: await _balance(real_client, headers, code) for code in (BANK, PAYOUT_BANK)} == before


@pytest.mark.parametrize("status", ["failed", "canceled"])
async def test_a_returned_payout_moves_back_on_the_day_stripe_returned_it(status, real_engine, real_client,
                                                                          monkeypatch):
    """Stripe bank equals Stripe balance on every date: the return posts on the day of its
    failure balance transaction (day 6), not on the day the sync runs; one whose return
    Stripe has not dated is refused, never dated today."""
    from celerp.accounting_roles import Refused
    from celerp.db import SessionLocal
    from celerp_accounting.routes import posted_transfer
    from celerp_accounting.stripe_payouts import record_stripe_payout
    headers, a, invoice, cloud = await _stripe_books(real_engine, real_client, monkeypatch)
    assert await record_stripe_payout(str(a), _payout("paid")) == "created"
    undated = {**_payout(status), "failure_balance_transaction": "txn_back"}
    with pytest.raises(Refused) as refused:
        await record_stripe_payout(str(a), undated)
    assert refused.value.detail["message_key"] == "connectors.stripe_payout_return_unread"
    assert await record_stripe_payout(str(a), _payout(status)) == "created"
    async with SessionLocal() as session:
        back = await posted_transfer(session, a, "stripe-payout:po_1:reversed", provider=True)
    assert str(back.data["ts"])[:10] == _at(6).date().isoformat() != _at(30).date().isoformat()


@pytest.mark.parametrize("status", ["weird", None])
async def test_a_payout_in_a_status_the_books_do_not_know_posts_nothing(status, real_engine, real_client,
                                                                       monkeypatch):
    """Stripe bank equals Stripe balance on every date: a payout whose status says neither that
    Stripe took the amount off its balance nor that it returned it moves no money, out or back."""
    from celerp.db import SessionLocal
    from celerp_accounting.routes import posted_transfer
    from celerp_accounting.stripe_payouts import record_stripe_payout
    headers, a, invoice, cloud = await _stripe_books(real_engine, real_client, monkeypatch)
    before = await _balance(real_client, headers, BANK), await _balance(real_client, headers, PAYOUT_BANK)
    assert await record_stripe_payout(str(a), {**_payout("paid"), "status": status}) == "noop"
    async with SessionLocal() as session:
        for key in ("stripe-payout:po_1", "stripe-payout:po_1:reversed"):
            assert await posted_transfer(session, a, key, provider=True) is None, key
    assert (await _balance(real_client, headers, BANK), await _balance(real_client, headers, PAYOUT_BANK)) == before


@pytest.mark.parametrize("status", ["failed", "canceled"])
async def test_a_payout_first_read_already_returned_moves_out_and_back_on_stripes_days(status, real_engine,
                                                                                    real_client, monkeypatch):
    """Stripe bank equals Stripe balance on every date, whichever state the payout is first read
    in: one first read after it failed or was canceled moves out on the day it was made (day 5)
    and back on the day Stripe returned it (day 6), so both of its balance moves are carried and
    nothing is listed for a person. One whose return Stripe has not dated posts neither half."""
    from celerp.accounting_roles import Refused
    from celerp.db import SessionLocal
    from celerp_accounting.routes import posted_transfer
    from celerp_accounting.stripe_payouts import record_stripe_balance_move, record_stripe_payout
    headers, a, invoice, cloud = await _stripe_books(real_engine, real_client, monkeypatch)
    before = await _balance(real_client, headers, BANK), await _balance(real_client, headers, PAYOUT_BANK)
    with pytest.raises(Refused) as refused:
        await record_stripe_payout(str(a), {**_payout(status), "failure_balance_transaction": "txn_back"})
    assert refused.value.detail["message_key"] == "connectors.stripe_payout_return_unread"
    async with SessionLocal() as session:
        assert await posted_transfer(session, a, "stripe-payout:po_1", provider=True) is None
    assert await record_stripe_payout(str(a), _payout(status)) == "created"
    async with SessionLocal() as session:
        days = [str((await posted_transfer(session, a, key, provider=True)).data["ts"])[:10]
                for key in ("stripe-payout:po_1", "stripe-payout:po_1:reversed")]
    assert days == [_at(5).date().isoformat(), _at(6).date().isoformat()]
    r = await real_client.get(f"/accounting/ledger/{BANK}", headers=headers, params={"date_to": days[0]})
    assert r.status_code == 200, r.text
    assert Decimal(str(r.json()["closing_balance"])) == before[0] - Decimal("500.00")
    assert (await _balance(real_client, headers, BANK), await _balance(real_client, headers, PAYOUT_BANK)) == before
    back = "payout_failure" if status == "failed" else "payout_cancel"
    moves = [await record_stripe_balance_move(str(a), _move("txn_out", "payout", "po_1", -50000, 0, 5)),
             await record_stripe_balance_move(str(a), _move("txn_back", back, "po_1", 50000, 0, 6))]
    assert [m[0] for m in moves] == ["noop", "noop"], moves
    assert await record_stripe_payout(str(a), _payout(status)) == "noop"
    assert (await _balance(real_client, headers, BANK), await _balance(real_client, headers, PAYOUT_BANK)) == before


@pytest.mark.parametrize("first", ["paid", "failed"])
async def test_a_payout_dated_in_a_locked_period_posts_on_the_day_its_sibling_moves_do(first, real_engine,
                                                                                    real_client, monkeypatch):
    """One dating rule for everything Stripe posts on its bank: with the period locked over a
    payout's days, its transfer and its return post on the first open day, the day a fee move
    of the same Stripe day posts on, whether the lock came before the payout was first read
    (``first`` its state then) or between its transfer and its return."""
    from celerp.db import SessionLocal
    from celerp.events.engine import find_event_by_idempotency
    from celerp.services.auto_je import stripe_balance_key
    from celerp.services.business_time import company_today
    from celerp_accounting.routes import posted_transfer
    from celerp_accounting.stripe_payouts import record_stripe_balance_move, record_stripe_payout
    headers, a, invoice, cloud = await _stripe_books(real_engine, real_client, monkeypatch)
    before = await _balance(real_client, headers, BANK)
    assert await record_stripe_payout(str(a), _payout("paid")) == "created"
    lock = _at(8).date().isoformat()
    await _company_settings(real_engine, a, lock_date=lock)
    fee = await record_stripe_balance_move(str(a), _move("txn_fee", "stripe_fee", "", -300, 0, 6))
    assert fee[0] == "created", fee
    assert await record_stripe_payout(str(a), _payout("failed")) == "created"
    late = {**_payout(first), "id": "po_2"}
    assert await record_stripe_payout(str(a), late) == "created"
    async with SessionLocal() as session:
        today = (await company_today(session, a)).isoformat()
        keys = ["stripe-payout:po_1:reversed", "stripe-payout:po_2"] + (
            ["stripe-payout:po_2:reversed"] if first == "failed" else [])
        days = {key: str((await posted_transfer(session, a, key, provider=True)).data["ts"])[:10] for key in keys}
        fee_day = str((await find_event_by_idempotency(session, a, stripe_balance_key("txn_fee"))).data["ts"])[:10]
        made = str((await posted_transfer(session, a, "stripe-payout:po_1", provider=True)).data["ts"])[:10]
    assert today > lock and fee_day == today
    assert days == dict.fromkeys(keys, today)
    assert made == _at(5).date().isoformat()
    gone = Decimal("3.00") + (Decimal(0) if first == "failed" else Decimal("500.00"))
    assert await _balance(real_client, headers, BANK) == before - gone


@pytest.mark.parametrize("case", sorted(CARRIED))
async def test_a_carried_move_with_a_fee_moves_the_stripe_bank_by_its_net(case, real_engine, real_client,
                                                                         monkeypatch):
    from celerp_accounting.stripe_payouts import record_stripe_balance_move
    headers, a, invoice, cloud = await _stripe_books(real_engine, real_client, monkeypatch)
    source, amount, post_source = CARRIED[case]
    fee = 150 if amount < 0 else -150
    move = _move("txn_1", case.split("_reinstated")[0], source, amount, fee, 10)
    before = await _balance(real_client, headers, BANK)
    fees_before = await _balance(real_client, headers, await _fees(real_engine, a))

    await post_source(a, cloud, invoice)
    sourced = await _balance(real_client, headers, BANK)
    if case in ("payout_failure", "payout_cancel"):
        before -= Decimal("500")  # the payout's own move took this out first
    elif case == "refund_failure":
        before -= Decimal("200")  # and the refund's
    elif case == "adjustment_reinstated":
        before -= Decimal("1070")  # and the withdrawal's
    assert sourced - before == Decimal(amount) / 100

    assert await record_stripe_balance_move(str(a), move) == ("created", "2026-09-11", None, 0)
    assert await record_stripe_balance_move(str(a), move) == ("noop", "2026-09-11", None, 0)
    assert await _balance(real_client, headers, BANK) - before == Decimal(move["net"]) / 100
    assert await _balance(real_client, headers, await _fees(real_engine, a)) - fees_before == Decimal(fee) / 100


async def test_a_carried_move_without_a_fee_neither_posts_nor_lists(real_engine, real_client, monkeypatch):
    from celerp_accounting.stripe_payouts import record_stripe_balance_move
    headers, a, invoice, cloud = await _stripe_books(real_engine, real_client, monkeypatch)
    move = _move("txn_1", "refund", "re_1", -20000, 0, 10)
    await _refund(a, cloud, invoice, refund_id="re_1")
    refunded = await _balance(real_client, headers, BANK)
    for _ in range(2):
        assert await record_stripe_balance_move(str(a), move) == ("noop", "2026-09-11", None, 0)
    assert await _balance(real_client, headers, BANK) == refunded


async def test_each_dispute_step_is_carried_only_once_it_posted_its_own_amount(real_engine, real_client,
                                                                              monkeypatch):
    # The dispute opened and took the money; its reinstatement is still to come, so the move
    # that gives the money back (with its fee) is listed, not carried by the earlier steps.
    # While a step's source is not in the books its fee is not asked of anyone, so once the
    # source posts the sync posts the fee.
    from celerp_accounting.stripe_payouts import record_stripe_balance_move
    headers, a, invoice, cloud = await _stripe_books(real_engine, real_client, monkeypatch)
    withdrawn = _move("txn_w", "adjustment", "dp_1", -107000, 1500, 4)
    reinstated = _move("txn_r", "adjustment", "dp_1", 107000, -1500, 9)
    before = await _balance(real_client, headers, BANK)
    assert await record_stripe_balance_move(str(a), withdrawn) == ("listed", "2026-09-05", -108500, 0)

    cloud.dispute(a, invoice, "created", _at(3))
    await cloud.deliver()
    assert await record_stripe_balance_move(str(a), withdrawn) == ("listed", "2026-09-05", -108500, 0)
    await _dispute(a, cloud, invoice)
    assert await record_stripe_balance_move(str(a), withdrawn) == ("created", "2026-09-05", None, 0)
    assert await record_stripe_balance_move(str(a), reinstated) == ("listed", "2026-09-10", 108500, 0)
    assert await _balance(real_client, headers, BANK) - before == Decimal("-1085")

    cloud.dispute(a, invoice, "funds_reinstated", _at(9))
    await cloud.deliver()
    assert await record_stripe_balance_move(str(a), reinstated) == ("created", "2026-09-10", None, 0)
    assert await _balance(real_client, headers, BANK) == before


@pytest.mark.parametrize("journals", [None, "off", "inbound"])
async def test_a_charge_fee_the_books_cannot_take_is_told_and_then_listed_never_posted(journals, real_engine,
                                                                                      real_client, monkeypatch):
    # Celerp Connect reports the charge's fee in a currency the payment's books cannot convert.
    # Whatever the Stripe connection (none, payouts off or on) the person is told to journal
    # it; when the balance sync judges the charge it lists the fee's exact amount and posts
    # nothing, so the fee is recorded once.
    from celerp.models.notification import Notification
    from celerp.services.payments import receive_fees
    from celerp_accounting.stripe_payouts import record_stripe_balance_move
    from connector_test_support import connected
    from sqlalchemy import select
    headers, a, invoice, cloud = await _stripe_books(real_engine, real_client, monkeypatch)
    if journals:
        await connected(str(a), "stripe", {"payouts": journals})
    report = {"reference": "pi_1", "entity_id": invoice, "company_id": str(a), "occurred_at": _at(0).isoformat(),
              "fees": {"version": 1, "transaction_id": "txn_1", "currency": "gbp", "processor_minor": 3133,
                       "platform_minor": 0, "other_minor": 0, "total_minor": 3133}}
    before = await _balance(real_client, headers, BANK)
    fees_before = await _balance(real_client, headers, await _fees(real_engine, a))

    assert await receive_fees(report) is True
    async with maker(real_engine)() as s:
        told = [(n.i18n or {}).get("params", {}).get("reason", {}).get("message_key")
                for n in (await s.execute(select(Notification).where(Notification.company_id == a))).scalars()
                if (n.i18n or {}).get("title") == "notice.online_fee_failed.title"]
    assert told == ["notice.online_fee_failed.currency"]
    charge = {**_move("txn_1", "charge", "ch_1", 107000, 3133, 0), "payment_intent": "pi_1"}
    assert await record_stripe_balance_move(str(a), charge) == ("told", "2026-09-01", -3133, -3133)
    assert await _balance(real_client, headers, BANK) == before
    assert await _balance(real_client, headers, await _fees(real_engine, a)) == fees_before


async def test_a_fee_report_after_the_balance_sync_posted_the_fee_posts_nothing(real_engine, real_client,
                                                                                monkeypatch):
    # The balance sync reads the charge before Celerp Connect reports its fee: the sync posts
    # the fee. The report, delivered afterwards (and again), finds the bank already moved by
    # the charge's net and posts nothing.
    from celerp.services.payments import receive_fees
    from celerp_accounting.stripe_payouts import record_stripe_balance_move
    headers, a, invoice, cloud = await _stripe_books(real_engine, real_client, monkeypatch)
    before = await _balance(real_client, headers, BANK)
    fees_before = await _balance(real_client, headers, await _fees(real_engine, a))
    charge = {**_move("txn_1", "charge", "ch_1", 107000, 3133, 0), "payment_intent": "pi_1"}
    assert await record_stripe_balance_move(str(a), charge) == ("created", "2026-09-01", None, 0)

    report = {"reference": "pi_1", "entity_id": invoice, "company_id": str(a), "occurred_at": _at(0).isoformat(),
              "fees": {"version": 1, "transaction_id": "txn_1", "currency": "usd", "processor_minor": 3133,
                       "platform_minor": 0, "other_minor": 0, "total_minor": 3133}}
    for _ in range(2):
        assert await receive_fees(report) is True
    assert await record_stripe_balance_move(str(a), charge) == ("noop", "2026-09-01", None, 0)
    assert await _balance(real_client, headers, BANK) - before == Decimal("-31.33")
    assert await _balance(real_client, headers, await _fees(real_engine, a)) - fees_before == Decimal("31.33")
