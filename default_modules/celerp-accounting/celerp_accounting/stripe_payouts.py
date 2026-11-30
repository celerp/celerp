# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Stripe payouts as transfers from the Stripe balance bank account to the bank account
payouts arrive in, both chosen in the books (stripe_deposit_account, stripe_payout_bank), and
the Stripe balance on the opening balance date as that bank's opening figure."""

from __future__ import annotations

import uuid
from datetime import datetime

_TAKEN = ("pending", "in_transit", "paid")
_REVERSED = ("failed", "canceled")


async def _bank(session, company_id: uuid.UUID, code: str | None):
    """The company's active bank account behind chart account ``code``, or None."""
    from sqlalchemy import select

    from celerp_accounting.models import BankAccount

    if not code:
        return None
    return (await session.execute(select(BankAccount).where(
        BankAccount.company_id == company_id, BankAccount.chart_account_code == code,
        BankAccount.is_active.is_(True)))).scalars().first()


async def record_stripe_payout(company_id: str, payout: dict) -> str:
    """Post one Stripe payout once ("created", or "noop" when already posted or nothing to
    post): Stripe takes a payout off its balance when it creates it, so a pending, in-transit
    or paid payout moves its amount from the Stripe balance bank to the payout bank on the
    company's day it was created (key stripe-payout:{id}), which keeps the Stripe bank's books
    equal to Stripe's balance on every date. A payout created on or before the opening balance
    date is already outside the Stripe opening figure and posts nothing. One that fails or is
    canceled after it posted is moved back on the company's business day (key
    stripe-payout:{id}:reversed). The bank statement shows the deposit on its arrival date,
    which the reconciliation matcher pairs with the transfer within its date window. Banks not
    chosen, a payout currency a bank does not hold, or a refusal of the transfer raise Refused with
    the reason the sync lists; nothing is written then."""
    from celerp.accounting_roles import Refused, refusals_as
    from celerp.db import SessionLocal
    from celerp.models.company import Company
    from celerp.services.business_time import company_timezone, company_today
    from celerp.services.payments import from_stripe_amount
    from celerp_accounting.models import BankAccount
    from celerp_accounting.routes import TransferCreate, post_transfer, posted_transfer

    cid = uuid.UUID(str(company_id))
    po = str(payout["id"])
    status = payout.get("status")
    paid_key, reversed_key = f"stripe-payout:{po}", f"stripe-payout:{po}:reversed"
    with refusals_as(Refused):
        async with SessionLocal() as session:
            if await posted_transfer(session, cid, reversed_key) is not None:
                return "noop"
            paid = await posted_transfer(session, cid, paid_key)
            if status in _TAKEN and paid is None:
                # The banks chosen in the books when the payout is posted.
                settings = (await session.get(Company, cid)).settings or {}
                day = datetime.fromtimestamp(int(payout["created"]), await company_timezone(session, cid)).date()
                opening = settings.get("opening_balance_date")
                if opening and day.isoformat() <= opening:
                    return "noop"
                source = await _bank(session, cid, settings.get("stripe_deposit_account"))
                target = await _bank(session, cid, settings.get("stripe_payout_bank"))
                key = paid_key
            elif status in _REVERSED and paid is not None:
                # Moved back between the banks the payout was posted between.
                source = await session.get(BankAccount, uuid.UUID(paid.data["to_bank_account_id"]))
                target = await session.get(BankAccount, uuid.UUID(paid.data["from_bank_account_id"]))
                key = reversed_key
                day = await company_today(session, cid)
            else:
                return "noop"
            if source is None or target is None:
                raise Refused("connectors.stripe_payout_banks")
            currency = str(payout.get("currency") or "").upper()
            for bank in (source, target):
                if bank.currency != currency:
                    raise Refused("connectors.stripe_payout_currency", currency=currency, bank_currency=bank.currency)
            amount = from_stripe_amount(int(payout["amount"]), currency)
            await post_transfer(session, cid, None, TransferCreate(
                from_bank_id=source.id, to_bank_id=target.id, amount=float(amount), date=day,
                description=f"Stripe payout {po}", reference=po, idempotency_key=key))
            await session.commit()
            return "created"


# Stripe balance_transaction types that are Stripe's own charges to the account (processing,
# Billing, Radar and Connect fees, currency conversion, tax on fees) or Connect application
# fees and their refunds: record_stripe_balance_move posts them against Online payment fees.
FEE_TYPES = frozenset({"stripe_fee", "stripe_fx_fee", "tax_fee", "application_fee",
                       "application_fee_refund"})

# Balance moves another import posts to the Stripe balance bank, by type, and where Celerp
# keeps the posting of the move's amount: a refund and its failure (receive_refund, applied or
# reversed on its payment; one kept with the unmatched payments is not in the books), a payout
# and its failure or cancellation (record_stripe_payout, the transfer and its reversal) and a
# dispute's withdrawal or reinstatement (receive_dispute).
_REFUNDS = {"refund": "applied", "payment_refund": "applied", "refund_failure": "reversed"}
_PAYOUTS = {"payout": "", "payout_cancel": ":reversed", "payout_failure": ":reversed"}
_DISPUTE_PREFIX = "dp_"


async def _source_in_celerp(session, cid: uuid.UUID, move: dict) -> bool:
    """Whether the import of a balance move's source has posted the move's amount to Celerp.
    It posts the amount only, never the fee Stripe takes or gives back in the same move. Any
    other move, or one whose source has not posted this amount here (a refund of a payment
    inside the opening figure, the failure of a payout made before the opening date, a dispute
    step that moves no money), is not."""
    from sqlalchemy import select

    from celerp.events.engine import find_event_by_idempotency
    from celerp.models.ledger import LedgerEntry
    from celerp.services.je_keys import je_idempotency_key
    from celerp_accounting.routes import posted_transfer

    kind, source = move.get("type"), str(move.get("source") or "")
    if not source:
        return False
    if kind in _PAYOUTS:
        return await posted_transfer(session, cid, f"stripe-payout:{source}{_PAYOUTS[kind]}") is not None
    if kind == "adjustment" and source.startswith(_DISPUTE_PREFIX):
        step = "funds_reinstated" if int(move["amount"]) > 0 else "funds_withdrawn"
        return await find_event_by_idempotency(
            session, cid, je_idempotency_key("dispute", f"{source}:{step}", "c")) is not None
    if kind not in _REFUNDS:
        return False
    key = LedgerEntry.idempotency_key
    matches = key.startswith(f"stripe-refund:{source}:", autoescape=True) & key.endswith(f":{_REFUNDS[kind]}")
    return await session.scalar(select(LedgerEntry.id).where(
        LedgerEntry.company_id == cid, matches).limit(1)) is not None


async def record_stripe_balance_move(company_id: str, move: dict) -> tuple[str, str]:
    """One Stripe balance transaction as (outcome, day) with day the company's date Stripe
    created it, posted so that the books move by its net. Created on or before the opening
    balance date it is inside the Stripe opening figure: ("noop", day). The amount of one whose
    source import posted it (_source_in_celerp) is carried; the rest of its net (the fee Stripe
    takes or gives back with it: a dispute fee, an instant payout fee) posts like a fee. A fee
    (FEE_TYPES) posts its whole net. What posts goes once on that day between the Stripe
    balance bank (stripe_deposit_account) and Online payment fees, taken from the bank when
    negative and back when positive ("created", or "noop" when already posted or nothing is
    left to post; key stripe-balance:{id}). Any other move is never guessed into an account:
    ("listed", day) for a person to record. Bank not chosen, or a currency the bank does not
    hold, raise Refused with the reason the sync lists; nothing is written then."""
    from celerp.accounting_roles import R, Refused, refusals_as
    from celerp.db import SessionLocal
    from celerp.events.engine import find_event_by_idempotency
    from celerp.models.company import Company
    from celerp.services.account_roles import resolve
    from celerp.services.auto_je import _emit_auto_posted_je
    from celerp.services.business_time import company_timezone
    from celerp.services.je_keys import je_idempotency_key
    from celerp.services.payments import from_stripe_amount
    from celerp.services.posting_dates import correction_day
    from celerp_accounting.routes import _bank_entries, _bank_rate, _base_currency, require_destinations

    cid = uuid.UUID(str(company_id))
    tid = str(move["id"])
    with refusals_as(Refused):
        async with SessionLocal() as session:
            settings = (await session.get(Company, cid)).settings or {}
            day = datetime.fromtimestamp(int(move["created"]), await company_timezone(session, cid)).date().isoformat()
            opening = settings.get("opening_balance_date")
            if opening and day <= opening:
                return "noop", day
            if await _source_in_celerp(session, cid, move):
                net = int(move["net"]) - int(move["amount"])
            elif move.get("type") in FEE_TYPES:
                net = int(move["net"])
            else:
                return "listed", day
            create_key = je_idempotency_key("stripe-balance", tid, "c")
            if not net or await find_event_by_idempotency(session, cid, create_key) is not None:
                return "noop", day
            bank = await _bank(session, cid, settings.get("stripe_deposit_account"))
            if bank is None:
                raise Refused("connectors.stripe_payout_banks")
            currency = str(move.get("currency") or "").upper()
            if bank.currency != currency:
                raise Refused("connectors.stripe_balance_currency", currency=currency, bank_currency=bank.currency)
            expense = await resolve(session, cid, R.ONLINE_PAYMENT_FEES)
            fields = {"account": expense, "account_roles": [str(R.ONLINE_PAYMENT_FEES)]}
            await require_destinations(session, cid, {bank.chart_account_code, fields["account"]})
            base = await _base_currency(session, cid)
            rate = _bank_rate(bank, base, None)
            when = await correction_day(session, cid, day) or day
            await _emit_auto_posted_je(
                session, company_id=cid, user_id=None, je_id=f"je:auto:stripe-balance:{tid}", record_id=None,
                idem_create=create_key, idem_posted=je_idempotency_key("stripe-balance", tid, "p"),
                memo=f"Stripe {move['type']} {tid}", ts=when, currency=base,
                entries=_bank_entries(bank, base, rate, [(fields, from_stripe_amount(abs(net), currency))],
                                      inflow=net > 0),
                metadata_={"trigger": "connectors.stripe_balance_move", "transaction_id": tid,
                           "type": move["type"]})
            await session.commit()
            return "created", day


async def stripe_opening_balance(company_id: str) -> dict:
    """The Stripe balance on the company's opening balance date beside the books, per
    currency Stripe holds: {date, balances} with each balance {currency, figure} and, for the
    currency of the Stripe balance bank account (stripe_deposit_account), its bank_id,
    bank_name, opening (its opening figure now), books (its ledger balance on that date, None
    when an entry's amount in its currency is unknown) and amount: the opening figure that
    makes the books equal Stripe from that date on, counting what the bank already holds
    (None when books is). ``balances`` is None when Stripe cannot say; with no opening
    balance date there is nothing to compare, so none."""
    from datetime import date, time, timedelta
    from decimal import Decimal

    import httpx

    from celerp.connectors.stripe import balance_at
    from celerp.db import SessionLocal
    from celerp.models.company import Company
    from celerp.services.business_time import company_timezone
    from celerp.services.money import round_money, to_decimal
    from celerp.services.payments import stripe_amount
    from celerp_accounting.routes import _je_entries_for_account, _opening_je_id

    cid = uuid.UUID(str(company_id))
    async with SessionLocal() as session:
        settings = (await session.get(Company, cid)).settings or {}
        day = settings.get("opening_balance_date") or None
        if not day:
            return {"date": None, "balances": []}
        bank = await _bank(session, cid, settings.get("stripe_deposit_account"))
        tz = await company_timezone(session, cid)
        try:
            held = await balance_at(datetime.combine(date.fromisoformat(day) + timedelta(days=1), time(), tz))
        except httpx.HTTPError:
            return {"date": day, "balances": None}
        balances = []
        for currency, minor in sorted(held.items()):
            figure = stripe_amount(minor, currency)
            row: dict = {"currency": currency, "figure": str(figure)}
            if bank is not None and bank.currency == currency:
                # The opening entry and its adjustments are what the opening figure sets.
                opening_ids = (_opening_je_id(bank.id), f"je:opening-adj:{bank.id}:")
                entries = [e for e in await _je_entries_for_account(session, cid, bank) if str(e["ts"])[:10] <= day]
                known = all(e["amount"] is not None for e in entries)
                books = sum((to_decimal(e["amount"]) for e in entries if known), Decimal(0))
                carried = sum((to_decimal(e["amount"]) for e in entries
                               if known and not str(e["je_id"]).startswith(opening_ids)), Decimal(0))
                row.update(bank_id=str(bank.id), bank_name=bank.bank_name,
                           opening=str(round_money(to_decimal(bank.opening_balance or 0), currency)),
                           books=str(round_money(books, currency)) if known else None,
                           amount=str(round_money(figure - carried, currency)) if known else None)
            balances.append(row)
    return {"date": day, "balances": balances}
