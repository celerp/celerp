# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Stripe payouts as transfers between the Stripe balance bank account and the bank account
payouts arrive in, both chosen in the books (stripe_deposit_account, stripe_payout_bank), and
the Stripe balance on the opening balance date as that bank's opening figure."""

from __future__ import annotations

import uuid
from datetime import date
from celerp.services.money import CURRENCY
from celerp.services.payments import CREATED_FIELD, ONLINE_DEPOSIT_ACCOUNT_KEY, STRIPE
from celerp.services.recognition import MANUAL_PREFIX

_TAKEN = ("pending", "in_transit", "paid")
_FAILED = "failed"
_REVERSED = (_FAILED, "canceled")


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
    post): Stripe takes a payout off its balance when it creates it, so a payout moves its
    amount from the Stripe balance bank to the payout bank on the company's day it was created
    (key stripe-payout:{id}), which keeps the Stripe bank's books equal to Stripe's balance on
    every date. A payout with a negative amount is Stripe debiting the payout bank to cover a
    negative balance: the same transfer the other way, from the payout bank to the Stripe
    balance bank. A payout created on or before the opening balance date is already outside the
    Stripe opening figure and posts nothing. One that failed or was canceled is moved back,
    between the banks it was posted between, on the company's day Stripe returned the amount to
    the balance, its failure balance transaction's (key stripe-payout:{id}:reversed): after the
    transfer when it was read before it failed, with the transfer when it is first read after.
    Each posts on its Stripe day, or on the open day a correction posts on when that day is in a
    locked period (posting_dates.correction_day), as every Stripe posting on the bank does. The
    bank statement shows the deposit on its arrival date, which the reconciliation matcher pairs
    with the transfer within its date window. Banks not chosen, a payout currency a bank does
    not hold, a return Stripe has not dated, or a refusal of a transfer raise Refused with the
    reason the sync lists; nothing is written then."""
    from celerp.accounting_roles import Refused, refusals_as
    from celerp.db import SessionLocal
    from celerp.models.company import Company
    from celerp.services.business_time import company_timezone
    from celerp.services.money import to_stored_float
    from celerp.services.payments import signed_stripe_amount, stripe_day
    from celerp.services.posting_dates import correction_day
    from celerp_accounting.models import BankAccount
    from celerp_accounting.routes import TransferCreate, post_transfer, posted_transfer

    cid = uuid.UUID(str(company_id))
    po = str(payout["id"])
    status = payout.get("status")
    paid_key, reversed_key = f"stripe-payout:{po}", f"stripe-payout:{po}:reversed"
    if status not in _TAKEN + _REVERSED:
        return "noop"
    with refusals_as(Refused):
        async with SessionLocal() as session:
            if await posted_transfer(session, cid, reversed_key, provider=True) is not None:
                return "noop"
            tz = await company_timezone(session, cid)
            paid = await posted_transfer(session, cid, paid_key, provider=True)
            moves = []  # (key, Stripe's day) of the transfer, then of its return
            if paid is None:
                # The banks chosen in the books when the payout is posted.
                settings = (await session.get(Company, cid)).settings or {}
                day = stripe_day(int(payout[CREATED_FIELD]), tz)
                opening = settings.get("opening_balance_date")
                if opening and day.isoformat() <= opening:
                    return "noop"
                source = await _bank(session, cid, settings.get(ONLINE_DEPOSIT_ACCOUNT_KEY))
                target = await _bank(session, cid, settings.get("stripe_payout_bank"))
                moves.append((paid_key, day))
            else:
                source = await session.get(BankAccount, uuid.UUID(paid.data["from_bank_account_id"]))
                target = await session.get(BankAccount, uuid.UUID(paid.data["to_bank_account_id"]))
            if status in _REVERSED:
                returned = payout.get("failure_balance_transaction")
                if not isinstance(returned, dict) or returned.get(CREATED_FIELD) is None:
                    raise Refused("connectors.stripe_payout_return_unread")
                moves.append((reversed_key, stripe_day(int(returned[CREATED_FIELD]), tz)))
            if not moves:
                return "noop"
            if source is None or target is None:
                raise Refused("connectors.stripe_payout_banks")
            currency = str(payout.get(CURRENCY) or "").upper()
            for bank in (source, target):
                if bank.currency != currency:
                    raise Refused("connectors.stripe_payout_currency", currency=currency, bank_currency=bank.currency)
            amount = signed_stripe_amount(int(payout["amount"]), currency)
            if not amount:
                return "noop"
            if amount < 0 and paid is None:
                source, target = target, source
            amount = abs(amount)
            for key, day in moves:
                out, to = (target, source) if key == reversed_key else (source, target)
                when = await correction_day(session, cid, day.isoformat())
                await post_transfer(session, cid, None, TransferCreate(
                    from_bank_id=out.id, to_bank_id=to.id, amount=to_stored_float(amount),
                    date=date.fromisoformat(when) if when else day,
                    description=f"Stripe payout {po}", reference=po, idempotency_key=key), provider=True)
            await session.commit()
            return CREATED_FIELD



# Stripe balance_transaction types that are Stripe's own charges to the account (processing,
# Billing, Radar and Connect fees, currency conversion, tax on fees) or Connect application
# fees and their refunds: record_stripe_balance_move posts them against Online payment fees.
FEE_TYPES = frozenset({"stripe_fee", "stripe_fx_fee", "tax_fee", "application_fee",
                       "application_fee_refund"})

# Balance moves another import posts to the Stripe balance bank, by type, and where Celerp
# keeps the posting of the move's amount: a charge (the payment Celerp Connect delivers or a
# person records, by its payment intent), a refund and its failure (receive_refund, applied or
# reversed on its payment or applied by a person, payments.refund_postings), a payout
# and its failure or cancellation (record_stripe_payout, the transfer and its reversal) and a
# dispute's withdrawal or reinstatement (receive_dispute).
_CHARGES = frozenset({"charge", "payment"})
_REFUNDS = {"refund": "applied", "payment_refund": "applied", "refund_failure": "reversed"}
_PAYOUTS = {"payout": "", "payout_cancel": ":reversed", "payout_failure": ":reversed"}
_DISPUTE_PREFIX = "dp_"


async def _source_entries(session, cid: uuid.UUID, move: dict) -> list[str] | None:
    """The journal entries in which the import of a balance move's source posted the move's
    amount: none for a fee (FEE_TYPES), which has no source; None when its source has not
    posted it here (not delivered yet, a refund of a payment inside the opening figure or kept
    with the unmatched payments and not applied by a person, the failure of a payout made before the opening date, a
    deleted payment) or the move is of a type no import posts."""
    from sqlalchemy import select

    from celerp.events.engine import find_event_by_idempotency
    from celerp.models.ledger import PAYMENT_REFERENCE, LedgerEntry, ledger_field
    from celerp.models.projections import Projection
    from celerp.services.auto_je import payment_entry_ids
    from celerp.services.je_keys import je_idempotency_key
    from celerp.services.payments import records_receipt, refund_postings
    from celerp_accounting.routes import posted_transfer

    kind, source = move.get("type"), str(move.get("source") or "")
    if kind in FEE_TYPES:
        return []
    found = None
    if kind in _CHARGES:
        # Every active posting of the payment: a payment split over invoices, or a share of
        # it a person recorded on another invoice, is posted once per share.
        reference = str(move.get("payment_intent") or source)
        entries = []
        for doc_id in (await session.execute(select(LedgerEntry.entity_id).distinct().where(
                LedgerEntry.company_id == cid, LedgerEntry.event_type == "doc.payment.received",
                ledger_field(PAYMENT_REFERENCE) == reference).order_by(LedgerEntry.entity_id))).scalars():
            row = await session.get(Projection, {"company_id": cid, "entity_id": doc_id})
            ids = (await payment_entry_ids(session, cid, row) if row else None) or {}
            entries += [ids.get(p["index"])
                        for p in ((row.state or {}) if row else {}).get("payments", [])
                        if records_receipt(p, reference) and p.get("status") == "active"]
        return None if None in entries else entries or None
    if not source:
        return None
    if kind in _PAYOUTS:
        key = f"stripe-payout:{source}{_PAYOUTS[kind]}"
        posted = await posted_transfer(session, cid, key, provider=True)
        return [posted.entity_id] if posted is not None else None
    if kind == "adjustment" and source.startswith(_DISPUTE_PREFIX):
        step = "funds_reinstated" if int(move["amount"]) > 0 else "funds_withdrawn"
        found = await find_event_by_idempotency(
            session, cid, je_idempotency_key("dispute", f"{source}:{step}", "c"))
    elif kind in _REFUNDS:
        # Every entry that holds the refund (or its failure) now: each piece, without an
        # application a person undid (payments.refund_postings).
        return [p.entry_id for p in await refund_postings(session, cid, source, _REFUNDS[kind])] or None
    return [found.entity_id] if found is not None else None


async def _held(session, cid: uuid.UUID, bank, entry_ids: list[str], currency: str) -> int | None:
    """What the entries *entry_ids* put on the Stripe balance bank, in Stripe's minor units of
    *currency* (the bank's), or None when an entry's amount in it is unknown."""
    from celerp.services.money import money_total
    from celerp.services.payments import to_stripe_amount
    from celerp_accounting.routes import _je_entries_for_account

    rows = await _je_entries_for_account(session, cid, bank, entry_ids=entry_ids) if entry_ids else []
    if any(r["amount"] is None for r in rows):
        return None
    total = money_total(r["amount"] for r in rows)
    if not total:
        return 0
    return to_stripe_amount(abs(total), currency) * (-1 if total < 0 else 1)


async def balance_marks(session, cid: uuid.UUID) -> dict[str, dict]:
    """What a person's marks hold for each Stripe balance move they marked
    (reconciled_marks.marks): {transaction id: {"recorded": the amount the marks that count
    recorded by hand (minor units, signed as the bank moved), "latest": the newest mark that
    counts, else None}}."""
    from celerp.services import reconciled_marks

    return {tid: {"recorded": sum(int(m["missing"]) for m in m_["live"]), "latest": m_["latest"]}
            for tid, m_ in (await reconciled_marks.marks(session, cid, STRIPE)).items()}


async def mark_balance_move(session, cid: uuid.UUID, entry: dict) -> None:
    """Record a person's mark on the listed Stripe balance move *entry* (its attention entry),
    naming the hand journal entries it rests on, so a mark never stands for money the books do
    not hold: one for the amount the listing asked them to record (entry["to_record"]) and one
    for the fee a notice asked them to record (the rest of entry["missing"]), each where it is
    not zero. Each is a posted manual entry on the Stripe balance bank that moved it by exactly
    that amount and that no other mark that counts names, the newest first. No such entry
    raises Refused naming the amount and the way out. The caller commits."""
    from celerp.accounting_roles import Refused
    from celerp.models.company import Company
    from celerp.services import reconciled_marks
    from celerp.services.payments import signed_stripe_amount
    from celerp_accounting.routes import _je_entries_for_account

    tid, move = str(entry["id"]), entry.get("move") or {}
    missing, to_record = int(entry["missing"]), int(entry["to_record"])
    currency = str(move.get(CURRENCY) or "").upper()
    entries = {}
    if missing or to_record:
        bank = await _bank(session, cid, ((await session.get(Company, cid)).settings or {}).get(ONLINE_DEPOSIT_ACCOUNT_KEY))
        named = {je for m_ in (await reconciled_marks.marks(session, cid, STRIPE)).values()
                 for m in m_["live"] for je in reconciled_marks.hand_entries(m)}
        by_hand = [r for r in (await _je_entries_for_account(session, cid, bank) if bank else [])
                   if r["je_id"].startswith(MANUAL_PREFIX) and r["je_id"] not in named]
        for name, amount in (("je_id", to_record), ("fee_je_id", missing - to_record)):
            if not amount:
                continue
            rows = [r for r in by_hand if r["je_id"] not in entries.values()
                    and await _held(session, cid, bank, [r["je_id"]], currency) == amount]
            if not rows:
                raise Refused("connectors.stripe_balance_no_hand_entry", kind=str(move.get("type") or ""),
                              amount=str(signed_stripe_amount(amount, currency)),
                              currency=currency)
            entries[name] = max(rows, key=lambda r: (r["ts"], r["je_id"]))["je_id"]
    await reconciled_marks.mark(session, cid, STRIPE, tid, je_id=entries.get("je_id"),
                                fee_je_id=entries.get("fee_je_id"), missing=missing, entry=entry)


async def record_stripe_balance_move(company_id: str, move: dict,
                                     recorded: int = 0) -> tuple[str, str, int | None, int]:
    """One Stripe balance transaction as (outcome, day, missing, fee) with day the company's date
    Stripe created it, judged by what the books already hold for it so that the Stripe balance
    bank (stripe_deposit_account) moves by its net once. Created on or before the opening
    balance date it is inside the Stripe opening figure: ("noop", day, None, 0). Otherwise the
    books hold what its source import posted on the bank (_source_entries) and what Celerp
    Connect's fee report posted for the transaction (create_for_online_fees) or this posted
    before (key stripe-balance:{id}), and the rest of its net (the fee Stripe takes or gives
    back with it: a charge's or refund's fee, a dispute fee, an instant payout fee, a fee move
    of FEE_TYPES) is what is missing. It posts once on that day between the bank and Online
    payment fees, taken from the bank when negative and back when positive ("created";
    "noop" when nothing is missing), when its source posted exactly Stripe's amount or it has
    no source. When the source has not posted, posted another amount (a payment in another
    currency settled at Stripe's rate, not the books'), the books already moved by this
    move's part, or a person was asked to record its fee by hand (auto_je.ask_about_fee), the
    missing amount is never guessed into an account: ("listed", day, missing, fee) for a person
    to record, with missing in minor units signed as the bank should move and fee the part of it
    that is the move's fee not yet in the books (0 for none). A listed fee whose source is in the
    books, with nothing recorded by hand for the move yet, is asked of the person once
    (auto_je.ask_about_fee), so no notice asks for it again; one whose source has not posted
    is not asked here (fee 0 unless someone asked already), so its fee report can still book
    it, and is asked when a person marks the whole listed amount recorded; ("told", day, missing, fee)
    when a notice asked for it first, so the listing names the fee as the notice's. *recorded* (minor
    units, signed the same way) is what a person already recorded by hand for it when they
    marked it reconciled: the books hold that too, and with it nothing posts, so a source
    that posts after the mark lists the amount the books then hold twice. Bank not chosen,
    or a currency the bank does not hold, raise Refused with the reason the sync lists;
    nothing is written then. Otherwise the outcome is (outcome, day, None, 0)."""
    from celerp.accounting_roles import R, Refused, refusals_as
    from celerp.db import SessionLocal
    from celerp.events.engine import find_event_by_idempotency
    from celerp.models.company import Company
    from celerp.services.account_roles import resolve
    from celerp.services.auto_je import (
        _emit_auto_posted_je, ask_about_fee, fee_asked, online_fees_key, stripe_balance_key)
    from celerp.services.business_time import company_timezone
    from celerp.services.company_lock import lock_company
    from celerp.services.payments import from_stripe_amount, stripe_day
    from celerp.services.posting_dates import correction_day
    from celerp_accounting.routes import _bank_entries, _bank_rate, _base_currency, require_destinations

    cid = uuid.UUID(str(company_id))
    tid = str(move["id"])
    with refusals_as(Refused):
        async with SessionLocal() as session:
            # Celerp Connect's fee report for the same transaction posts under this lock.
            if not await lock_company(session, cid):
                return "noop", "", None, 0
            settings = (await session.get(Company, cid)).settings or {}
            day = stripe_day(int(move[CREATED_FIELD]), await company_timezone(session, cid)).isoformat()
            opening = settings.get("opening_balance_date")
            if opening and day <= opening:
                return "noop", day, None, 0
            bank = await _bank(session, cid, settings.get(ONLINE_DEPOSIT_ACCOUNT_KEY))
            if bank is None:
                raise Refused("connectors.stripe_payout_banks")
            currency = str(move.get(CURRENCY) or "").upper()
            if bank.currency != currency:
                raise Refused("connectors.stripe_balance_currency", currency=currency, bank_currency=bank.currency)
            create_key = stripe_balance_key(tid)
            posted = await find_event_by_idempotency(session, cid, create_key) is not None
            fee_report = await find_event_by_idempotency(session, cid, online_fees_key(tid))
            fee = 0 if posted or fee_report is not None else -int(move.get("fee") or 0)
            asked = await fee_asked(session, cid, tid) if fee else None

            async def listed(missing: int) -> tuple[str, str, int, int]:
                # The fee is asked here only when the listing shows it as a line of its own:
                # the source is in the books and the person has recorded nothing for the move
                # yet. A move whose source is not in the books lists its whole amount, so its
                # fee report may still book the fee once the source posts; a person asked for
                # that whole is asked the fee when they mark it (ask_about_fee from the mark).
                # Otherwise the listing names only a fee someone already asked about.
                by = (await ask_about_fee(session, cid, tid, "listing") if sources is not None and not recorded
                      else asked) if fee else None
                await session.commit()
                return ("told" if by == "notice" else "listed"), day, missing, fee if by else 0

            sources = await _source_entries(session, cid, move)
            source = None if sources is None else await _held(session, cid, bank, sources, currency)
            keyed = await _held(session, cid, bank, [
                *([fee_report.entity_id] if fee_report is not None else []),
                *([f"je:auto:stripe-balance:{tid}"] if posted else [])], currency)
            if keyed is None or (sources is not None and source is None):
                return await listed(int(move["net"]) - recorded)
            missing = int(move["net"]) - keyed - (source or 0) - recorded
            if not missing:
                return "noop", day, None, 0
            if (sources is None or posted or asked or recorded
                    or source != (int(move["amount"]) if sources else 0)):
                return await listed(missing)
            expense = await resolve(session, cid, R.ONLINE_PAYMENT_FEES)
            fields = dict(account=expense, account_roles=[str(R.ONLINE_PAYMENT_FEES)])
            await require_destinations(session, cid, {bank.chart_account_code, expense})
            base = await _base_currency(session, cid)
            rate = _bank_rate(bank, base, None)
            when = await correction_day(session, cid, day) or day
            await _emit_auto_posted_je(
                session, company_id=cid, user_id=None, je_id=f"je:auto:stripe-balance:{tid}", record_id=None,
                idem_create=create_key, idem_posted=stripe_balance_key(tid, "p"),
                memo=f"Stripe {move['type']} {tid}", ts=when, currency=base,
                entries=_bank_entries(bank, base, rate, [(fields, from_stripe_amount(abs(missing), currency))],
                                      inflow=missing > 0),
                metadata_={"trigger": "connectors.stripe_balance_move", "transaction_id": tid,
                           "type": move["type"]})
            await session.commit()
            return CREATED_FIELD, day, None, 0


def balance_reading(day: str, read: int) -> dict:
    """The refusal for an opening figure whose Stripe history is still being read: how many
    balance moves the read got through so far (stripe_opening_balance answers ``read``)."""
    from celerp.accounting_roles import catalog_refusal

    return catalog_refusal("connectors.stripe_balance_reading", date=day, count=read)


async def stripe_opening_balance(company_id: str) -> dict:
    """The Stripe balance at the end of the day before amounts Stripe settles become records
    (first_sync.settled_from: the day the Stripe connection imports from, for a first import
    the day after the company's opening balance date or a later import-from date; the day
    after the opening balance date when that is set later) beside the books on that day, per
    currency Stripe holds: {date, balances} with each balance {currency, figure} and, for the
    currency of the Stripe balance bank account (stripe_deposit_account), its bank_id,
    bank_name, opening (its opening figure now), books (its ledger balance on that date, None
    when an entry's amount in its currency is unknown) and amount: the opening figure that
    makes the books equal Stripe from that date on, counting what the bank already holds
    (None when books is). ``balances`` is None when Stripe cannot say (also while the account
    connected is not the one the connection is bound to), with the ``reason``
    (balance_reading) when Stripe's history back to that date is still being read, and with
    the ``reason`` (relay_token.account_shared) while card payments for another company go
    to the account; with no opening balance date there is nothing to compare, so none."""
    from datetime import timedelta

    import httpx

    from celerp.connectors.relay_token import RelayUnavailable, account_context, account_shared, import_not_before
    from celerp.connectors.ownership import bound_store
    from celerp.connectors.stripe import BalanceReadUnfinished, balance_at
    from celerp.db import SessionLocal
    from celerp.models.company import Company
    import sqlalchemy as sa

    from celerp.connectors.first_sync import import_start, settled_from
    from celerp.models.connector_config import ConnectorConfig
    from celerp.services.money import money_total, round_money, to_decimal
    from celerp.services.payments import stripe_amount
    from celerp_accounting.routes import _je_entries_for_account, _opening_je_id

    cid = uuid.UUID(str(company_id))
    async with SessionLocal() as session:
        settings = (await session.get(Company, cid)).settings or {}
        if not settings.get("opening_balance_date"):
            return {"date": None, "balances": []}
        bound = await bound_store(session, cid, STRIPE)
        try:
            account = await account_context(STRIPE) or {}
        except (httpx.HTTPError, RelayUnavailable):
            account = None
        if bound is None or (account or {}).get("store_handle") != bound:
            account = None  # only the account the connection is bound to is read
        # The figure holds what Stripe settled before settled_from, so each settled amount is
        # counted once: in the figure, or as a record. On an opening balance date set after the
        # connection imported, the records already in the books up to it are taken off below.
        config = await session.scalar(sa.select(ConnectorConfig).where(
            ConnectorConfig.company_id == str(cid), ConnectorConfig.connector == STRIPE))
        start = await settled_from(session, cid, await import_start(
            session, cid, config, not_before=import_not_before(account)))
        day = (start.date() - timedelta(days=1)).isoformat()
        bank = await _bank(session, cid, settings.get(ONLINE_DEPOSIT_ACCOUNT_KEY))
        if account is None:
            return {"date": day, "balances": None}
        # The account's balance holds every company's card payments, so it is no
        # company's opening figure while another company takes them there.
        if (shared := await account_shared(str(cid), STRIPE, account)) is not None:
            return {"date": day, "balances": None, "reason": shared}
        try:
            held = await balance_at(start, bound)
        except (httpx.HTTPError, RelayUnavailable):
            return {"date": day, "balances": None}
        except BalanceReadUnfinished as e:
            return {"date": day, "balances": None, "reason": balance_reading(day, e.read)}
        balances = []
        for currency, minor in sorted(held.items()):
            figure = stripe_amount(minor, currency)
            row: dict = {CURRENCY: currency, "figure": str(figure)}
            if bank is not None and bank.currency == currency:
                # The opening entry and its adjustments are what the opening figure sets.
                opening_ids = (_opening_je_id(bank.id), f"je:opening-adj:{bank.id}:")
                entries = [e for e in await _je_entries_for_account(session, cid, bank) if str(e["ts"])[:10] <= day]
                known = all(e["amount"] is not None for e in entries)
                books = money_total(e["amount"] for e in entries if known)
                carried = money_total(e["amount"] for e in entries
                                      if known and not str(e["je_id"]).startswith(opening_ids))
                row.update(bank_id=str(bank.id), bank_name=bank.bank_name,
                           opening=str(round_money(to_decimal(bank.opening_balance or 0), currency)),
                           books=str(round_money(books, currency)) if known else None,
                           amount=str(round_money(figure - carried, currency)) if known else None)
            balances.append(row)
    return {"date": day, "balances": balances}
