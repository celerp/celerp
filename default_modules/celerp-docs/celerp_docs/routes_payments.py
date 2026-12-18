# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Online invoice payment - Stripe checkout for a shared invoice, brokered by
Celerp Connect.

Public: /pay/{token} (start), /pay/{token}/return (back to the invoice). A payment
is recorded only when Celerp Connect delivers it (``payments.receive_payment``), on
the books its payment page opened with. Authed: the merchant's payment connection
status + connect/disconnect. The instance stores no Stripe credentials; all money
records through the same path as a manual payment.
"""
from __future__ import annotations

import datetime
import logging
import uuid
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import AccountRole, Refused, catalog_refusal, refusal, refusal_detail
from celerp.db import get_session
from celerp.models.accounting import UserCompany
from celerp.models.company import Company
from celerp.models.projections import Projection
from celerp.schemas.numbers import Count
from celerp.services import payments as pay
from celerp.services.payments import ONLINE_DEPOSIT_ACCOUNT_KEY, stripe_refund_key, DELETED, STRIPE
from celerp.services.account_roles import resolve
from celerp.services.auth import get_current_company_id, get_current_user, require_install_owner
from celerp.services.business_time import business_date_at, business_timezone
from celerp.services.doc_balance import is_awaiting_payment, outstanding_balance
from celerp.services.journal_accounts import require_settlement_account
from celerp.services.money import books_currency, checked_exchange_rate, figure_text, money_text, require_doc_rate, round_money, to_decimal, to_stored_float, CURRENCY
from celerp.services.permissions import require_permission
from ui.i18n import t
from celerp.agent_markers import agent_excluded

log = logging.getLogger(__name__)

public_router = APIRouter()
router = APIRouter(dependencies=[Depends(get_current_user)])

# Only these can be paid online (a bill/PO is money you owe, not money owed to you).
_PAYABLE_TYPES = frozenset({"invoice", "proforma"})


async def _doc_for_token(session: AsyncSession, token: str):
    """Resolve a live share link to its document (a revoked or expired link must not
    take money)."""
    from celerp_docs.routes_share import _active_share_row
    share = await _active_share_row(session, token)
    if share is None:
        return None, None, None
    row = await session.get(Projection, (share.company_id, share.entity_id))
    if row is None:
        return None, None, None
    return share.company_id, share.entity_id, dict(row.state)


def _outstanding(state: dict) -> Decimal:
    """What the document still owes (``outstanding_balance``); 0, so not payable, when the
    recorded balance is not a number."""
    return outstanding_balance(state) or Decimal(0)


async def _company_owner_id(session: AsyncSession, company_id):
    return (await session.execute(
        select(UserCompany.user_id).where(
            UserCompany.company_id == company_id, UserCompany.role == "owner")
    )).scalars().first()


async def deposit_account(
    session: AsyncSession, company_id, *, override_key: str | None = None
) -> str:
    """GL account a received online payment clears to: the channel's own
    setting when one is chosen, else the company's online-payments default,
    else the default deposit account."""
    company = await session.get(Company, company_id)
    settings = (company.settings or {}) if company else {}
    return (
        (settings.get(override_key) if override_key else None)
        or settings.get(ONLINE_DEPOSIT_ACCOUNT_KEY)
        or await resolve(session, company_id, AccountRole.DEFAULT_DEPOSIT)
    )


async def require_online_deposit_account(session: AsyncSession, company_id, code: str) -> None:
    """422 unless online payments may be deposited to *code*: an active asset account of
    the company that is its default deposit account or behind one of its active bank
    accounts. The bank account is read FOR SHARE and the chart account under the company
    lock, so neither can be archived or retyped while a payment posts to them."""
    from celerp_accounting.models import BankAccount
    default = await resolve(session, company_id, AccountRole.DEFAULT_DEPOSIT)
    if code != default and (await session.execute(select(BankAccount.id).where(
            BankAccount.company_id == company_id, BankAccount.chart_account_code == code,
            BankAccount.is_active.is_(True)).with_for_update(read=True))).first() is None:
        raise HTTPException(status_code=422, detail=refusal(
            "documents.err_deposit_account_refused",
            f"Account {code} can't receive online payments because it isn't the default deposit "
            f"account ({default}) or an active bank account. Choose one of your bank accounts, or "
            "the default deposit account.", code=code, default=default))
    await require_settlement_account(session, company_id, code)


_BOOKS = ("deposit_account", "timezone", "base_currency", "rate")


async def payment_books(session: AsyncSession, company_id, state: dict | None) -> dict:
    """The books an online payment on *state* is recorded on, fixed when its payment
    page opens: the deposit account, the business timezone that dates it, the company
    currency and the document's rate. Refused when the document cannot be paid in
    the company's books (no usable timezone or rate). With no document (*state* None)
    the payment can only wait among the unmatched payments, so its books carry no rate:
    a person records it on an invoice's own books (record_unmatched_payment)."""
    company = await session.get(Company, company_id)
    settings = (company.settings or {}) if company else {}
    base = books_currency(settings)
    return {"deposit_account": await deposit_account(session, company_id),
            "timezone": business_timezone(settings.get("timezone")).key,
            "base_currency": base, "rate": None if state is None else format(require_doc_rate(state, base), "f")}


async def _checked_books(session: AsyncSession, company_id, books) -> tuple[str, str, str, Decimal]:
    """(deposit account, timezone, base currency, rate) from the books a payment page
    opened with, or 422 when they are missing or unusable. Whether they still describe
    the company's ledger, and whether the deposit account may still take online
    payments, is judged when the payment is recorded, under the document's lock
    (apply_doc_payment)."""
    if not (isinstance(books, dict) and all(isinstance(books.get(k), str) and books[k] for k in _BOOKS)):
        raise HTTPException(status_code=422, detail=refusal(
            "pay.err_no_books", "The payment carries no books to record it on."))
    try:
        timezone = business_timezone(books["timezone"]).key
    except Refused as exc:
        raise HTTPException(status_code=422, detail=refusal_detail(exc)) from exc
    try:
        rate = checked_exchange_rate(books["rate"])
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=refusal(
            "pay.err_books_bad_rate", "The payment's books carry an unusable exchange rate.")) from exc
    return books["deposit_account"], timezone, books["base_currency"].upper(), rate


async def record_stripe_payment(session, company_id, entity_id, doc_state, *,
                                reference: str, amount_minor: int, currency: str,
                                paid_at: datetime.datetime | None, context, managed: bool,
                                allocation: str | None = None, idempotency_key: str | None = None,
                                request_key: str | None = None):
    """Record a confirmed online charge as a payment on its invoice. Only
    ``payments.receive_payment`` calls it, and ``payments.record_unmatched_payment``
    for one a person records on an invoice from the unmatched payments, under an
    *idempotency_key* of its own (each recording is one). *reference* is the charge,
    the payment's identity for good; *allocation* is the part of it this payment
    records (``allocation_of``): a share of a split payment, or the unmatched payment
    a person records, kept under its key. None records the whole charge.
    *request_key* is the collection attempt's own key that Cloud delivers with a card
    charge it collected; a page payment and a person's recording carry none.

    A *managed* payment is Stripe's to manage (``stripe_receipt_references``): it is
    recorded on *context*, the books its payment page opened with
    (``payment_books``), and dated their business day at *paid_at*, when Stripe
    reported it paid, so a payment recorded again after a System Recovery posts
    exactly as it first did. Without usable books or *paid_at* it is refused (422),
    never recorded on today's settings. A payment taken on a page opened before
    pages carried their books is the company's to manage: it is recorded on the
    books the invoice is paid on now, dated when Stripe reported it paid. Either
    kind without *paid_at* is refused (422): the day a payment counts from is never
    invented. One paid on or before the opening balance date is refused (409,
    ``pay.refuse_in_opening``): the opening balances hold it already, so every door
    that posts a Stripe payment keeps it off the books.

    The same allocation of a charge recorded again is a quiet None. A charge
    the invoice cannot take whole (it is already paid, or owes less than the charge)
    raises the invoice's 409: apply_doc_payment decides that under the document's
    row lock, against what it owes at that moment. The caller commits, so the refunds
    Stripe reported before the payment could be recorded apply with it."""
    if not reference:
        return None
    from celerp.services.payments import STRIPE, holds_allocation
    allocation = allocation or reference
    if holds_allocation(doc_state, allocation):
        return None  # already recorded - a repeated delivery
    if not managed:
        try:
            context = await payment_books(session, company_id, doc_state)
        except Refused as exc:
            raise HTTPException(status_code=422, detail=refusal_detail(exc)) from exc
    account, timezone, base, rate = await _checked_books(session, company_id, context)
    if paid_at is None:
        raise HTTPException(status_code=422, detail=refusal(
            "pay.err_no_paid_time", "The payment carries no time it was paid."))
    try:
        await pay.refuse_in_opening(session, company_id, paid_at)
    except pay.UnmatchedRefused as exc:
        raise _unmatched_refused(exc) from None
    try:
        amount = pay.from_stripe_amount(amount_minor, currency)
    except Refused as exc:
        raise HTTPException(status_code=422, detail=refusal_detail(exc)) from exc
    from celerp_docs.routes import _get_doc, apply_doc_payment
    body = {"amount": to_stored_float(amount), "payment_date": business_date_at(paid_at, timezone),
            "currency": currency.upper(), "bank_account": account, "conversion_rate": float(rate),
            "method": STRIPE, "reference": reference}
    if managed:
        body["stripe_managed"] = True
    if allocation != reference:
        body["allocation"] = allocation
    # Stripe can attach a share again after detaching it (record_stripe_detach): each
    # attachment is a recording of its own, keyed by how many were taken off before it.
    detached = sum(1 for p in doc_state.get("payments", [])
                   if p.get("method") == STRIPE and pay.allocation_of(p) == allocation and p.get("status") == "deleted")
    try:
        entry, _amount = await apply_doc_payment(
            session, company_id, entity_id, body,
            source=STRIPE, actor_id=await _company_owner_id(session, company_id),
            idempotency_key=idempotency_key or (f"{allocation}:attached:{detached}" if detached else allocation),
            books=(base, rate), commit=False,
        )
    except HTTPException as exc:
        if exc.status_code == 409 and exc.detail == t("documents.err_payment_recorded"):
            return None
        raise
    if getattr(entry, "was_deduped", False):
        return None
    from celerp.services.collection import charge_recorded
    await charge_recorded(session, company_id, await _get_doc(session, company_id, entity_id, for_update=True),
                          reference, request_key)
    return entry


async def record_stripe_detach(session, company_id, row: Projection, allocation: str) -> bool:
    """Take the share *allocation* of a split online payment off the document *row* (locked
    by the caller): Stripe detached it from this invoice, so the invoice owes it again and
    the books no longer hold it there (remove_doc_payment). Only payments._receive_split
    calls it, after taking the refunds and dispute steps on the share off it. False, with
    nothing changed, when the document holds no active payment of that share or a refund
    or dispute step still stands on it. An online fee of the payment does not hold it:
    Stripe still holds the payment, so the fee stays posted where ``payments.receive_fees``
    put it (a person deleting a payment is another rule, payments.unfollowed_payments)."""
    from celerp_docs.routes import remove_doc_payment
    payment = _online_payment(row.state, pay.receipt_of(allocation), allocation)
    if payment is None or payment.get("refunded") or payment.get("disputes"):
        return False
    await remove_doc_payment(session, company_id, row.entity_id, row, payment,
                             actor_id=await _company_owner_id(session, company_id),
                             reason="Stripe detached the payment from this invoice.",
                             key=f"{allocation}:detached:{payment['index']}", digest=None, source=STRIPE)
    return True


def _online_payment(state: dict, reference: str, allocation: str | None, *, live: bool = True) -> dict | None:
    """The payment entry on a document holding the online payment *reference*: the one
    holding its *allocation* (``allocation_of``: the whole payment, or one share of a
    split payment) when named, else the first holding any part of it; active or, with
    *live* off, any not deleted. None when the document holds none."""
    from celerp.services.payments import allocation_of, records_receipt
    return next((p for p in state.get("payments", [])
                 if records_receipt(p, reference) and allocation in (None, allocation_of(p))
                 and (p.get("status") == "active" if live else p.get("status") != DELETED)), None)


async def recorded_payment_books(session, company_id, row: Projection, reference: str,
                                 allocation: str | None = None) -> dict | None:
    """The books the online payment *reference* (the entry holding its *allocation*
    when named, ``_online_payment``) was recorded on, on the document *row*, as a
    payment page carries them (``payment_books``): the books a refund of it gives the
    money back on. None when the payment is not on the document."""
    payment = _online_payment(row.state, reference, allocation)
    if payment is None:
        return None
    company = await session.get(Company, company_id)
    settings = (company.settings or {}) if company else {}
    return {"deposit_account": payment.get("bank_account"),
            "timezone": business_timezone(settings.get("timezone")).key,
            "base_currency": (payment.get("books") or {}).get("base_currency") or books_currency(settings),
            "rate": format(to_decimal(payment.get("conversion_rate")), "f")}


def unmatched_refusal(state: dict, amount: Decimal, currency: str, awaited: Decimal = Decimal(0)) -> str | None:
    """Why the document *state* cannot take a whole payment of *amount* in *currency*
    (``pay.unmatched_refused_<reason>``), or None when it can: the checks
    apply_doc_payment makes, so the unmatched payments offer only invoices that take
    the payment and refuse the others with the reason. *awaited* is what the document's
    credit notes settled for refunds that have not reached it, the room they leave it
    beyond what it owes (``refund_credit_awaited``)."""
    from celerp_docs.routes import PAYABLE_STATUSES
    if state.get("doc_type") not in _PAYABLE_TYPES:
        return "not_invoice"
    if state.get("status") not in PAYABLE_STATUSES:
        return "status"
    if str(state.get("currency") or "USD").upper() != currency.upper():
        return "currency"
    outstanding = round_money(_outstanding(state) + awaited, currency.upper())
    if outstanding <= 0:
        return "paid"
    return "too_small" if outstanding < amount else None


async def _awaited(session, company_id, row: Projection) -> Decimal:
    """``refund_credit_awaited`` of the document *row*: only a document a credit note settled
    something on (``credited``) can await a refund, so no other is looked up."""
    from celerp_docs.routes import refund_credit_awaited
    if not to_decimal(row.state.get("credited") or 0):
        return Decimal(0)
    return await refund_credit_awaited(session, company_id, row.entity_id, row.state)


REFUND_TRANSITIONS = ("applied", "reversed")


async def record_stripe_refund(session, company_id, row: Projection, *, refund_id: str, cycle: int,
                               transition: str, reference: str, amount_minor: int, currency: str,
                               occurred_at: datetime.datetime | None, context, allocation: str | None = None,
                               allocation_seq: int | None = None):
    """Apply a change Stripe reported to a refund of the online payment *reference* on
    the locked document *row*, to the payment entry holding its *allocation* (a share
    of a split payment; the whole payment when None), routed by the payment's allocation
    *allocation_seq* (None when the delivery names none). Only ``payments.receive_refund``,
    the drain of parked refunds and a Stripe move's take-back call it; the caller commits.

    "applied" gives the money back from the payment (``apply_payment_refund``) on
    *context*, the books the payment was recorded on, dated their business day at
    *occurred_at*. "reversed" undoes the refund applied in the same *cycle* with one
    entry on the same books; a refund Stripe puts through again is applied again in
    its next cycle. "moved" takes the refund back the same way when Stripe moves the
    share under it off the invoice (``payments._take_back_refunds``); booked again
    after that, it lands under a ledger name of its own (``pay.stripe_refund_landing``).
    The same change recorded again is a quiet None. A change that
    cannot be applied raises a 4xx and is kept for later: the payment is not on the
    invoice or is no longer linked to Stripe, the refund was never applied in that
    cycle, it gives back more than is left of the payment (never cut down to fit),
    the company now keeps its books in another currency, or it carries no usable
    books, currency or time. A change Stripe made before the payment stopped being
    linked to it applies whenever it arrives; one made after is never applied
    here."""
    from celerp.events.engine import find_event_by_idempotency, stripe_receipt_references
    from celerp_docs.routes import PaymentBooks, apply_payment_refund, books_currency_still, reverse_payment_refund
    entity_id = row.entity_id
    landed = await pay.stripe_refund_landing(session, company_id, refund_id, cycle)
    key = stripe_refund_key(landed, cycle, transition)
    if await find_event_by_idempotency(session, company_id, key) is not None:
        return None
    account, timezone, base, rate = await _checked_books(session, company_id, context)
    if occurred_at is None:
        raise HTTPException(status_code=422, detail=refusal(
            "pay.err_refund_no_time", "The refund carries no time it happened."))
    doc_currency = str(row.state.get("currency") or "USD").upper()
    if currency.upper() != doc_currency:
        raise HTTPException(status_code=422, detail=refusal(
            "pay.err_refund_currency_mismatch",
            f"Refund currency {currency.upper()} does not match document currency {doc_currency}.",
            refund_currency=currency.upper(), doc_currency=doc_currency))
    payment = _online_payment(row.state, reference, allocation)
    if payment is None or payment.get("method") != STRIPE:
        raise HTTPException(status_code=409, detail=refusal(
            "pay.err_refund_not_on_document", "The refunded payment is not on this document."))
    released_at = payment.get("stripe_released_at")
    if (reference not in await stripe_receipt_references(session, company_id, entity_id, managed=True)
            or (released_at and occurred_at >= datetime.datetime.fromisoformat(released_at))):
        raise HTTPException(status_code=409, detail=t("pay.err_refund_not_linked_to_stripe"))
    if payment.get("bank_account") != account or Decimal(str(payment.get("conversion_rate"))) != rate:
        raise HTTPException(status_code=422, detail=refusal(
            "pay.err_refund_books_mismatch",
            "The refund carries other books than its payment was recorded on."))
    try:
        amount = pay.from_stripe_amount(amount_minor, currency)
    except Refused as exc:
        raise HTTPException(status_code=422, detail=refusal_detail(exc)) from exc
    await books_currency_still(session, company_id, base)
    day = business_date_at(occurred_at, timezone)
    actor = await _company_owner_id(session, company_id)
    books = PaymentBooks(bank_account=account, base_currency=base, doc_rate=float(rate), settlement_rate=float(rate))
    if transition == "applied":
        return await apply_payment_refund(
            session, company_id, entity_id, row, payment, amount=amount, refund_date=day, books=books,
            data={"method": STRIPE, "reference": reference, "refund_id": refund_id,
                  **({"allocation_seq": allocation_seq} if allocation_seq is not None else {})},
            actor_id=actor, source=STRIPE, idempotency_key=key)
    applied = await find_event_by_idempotency(session, company_id, stripe_refund_key(landed, cycle, "applied"))
    if applied is None:
        raise HTTPException(status_code=409, detail=refusal(
            "pay.err_reversal_not_applied", "The refund being reversed was never applied."))
    refund = dict(applied.data or {})
    if refund.get("reference") != reference or to_decimal(refund.get("amount")) != amount:
        raise HTTPException(status_code=422, detail=refusal(
            "pay.err_reversal_mismatch", "The reversal does not match the refund it reverses."))
    return await reverse_payment_refund(session, company_id, entity_id, row, payment, refund,
                                        reversal_date=day, books=books, actor_id=actor, source=STRIPE,
                                        idempotency_key=key)


async def record_stripe_release(session, company_id, row: Projection, *, reference: str,
                                released_at: datetime.datetime, allocation: str | None = None) -> bool:
    """Record on the document *row* that the payment entry holding the *allocation*
    of the online payment *reference* (a share of a split payment; the whole payment
    when None) is no longer linked to Stripe: Stripe was disconnected, so it is
    refunded or voided here from now on, for good. Each share is released on its own
    entry, once (a share Stripe moves is a new entry, released again). Only ``payments.receive_release`` and the payment intake call it;
    the caller commits. The owner is told, once. False when the payment is not on the
    document; recording it again is a quiet True."""
    from celerp.events.engine import emit_event
    from celerp.notifications import service as notif_service
    allocation = allocation or reference
    payment = _online_payment(row.state, reference, allocation, live=False)
    if payment is None or payment.get("method") != STRIPE:
        return False
    if payment.get("stripe_released_at"):
        return True
    entry = await emit_event(
        session, company_id=company_id, entity_id=row.entity_id, entity_type="doc",
        event_type="doc.payment.stripe_released",
        data={"payment_index": payment["index"], "reference": reference, "released_at": released_at.isoformat()},
        actor_id=await _company_owner_id(session, company_id), location_id=None, source=STRIPE,
        idempotency_key=f"stripe-release:{allocation}:{payment['index']}")
    if not getattr(entry, "was_deduped", False):
        ref = _doc_ref(row.state) or row.entity_id
        await notif_service.create(
            session, company_id, "connector", "A payment is no longer linked to Stripe",
            f"Stripe is disconnected, so the online payment on {ref} is no longer linked to it. "
            "Record any refund of it here in Celerp.",
            action_url=f"/docs/{row.entity_id}", priority="high")
    return True


def _dispute_postings(steps, outcome: str | None, posted) -> list[str]:
    """The DISPUTE_STEPS postings a dispute still owes, from where it stands after the
    *steps* reported so far (any order, any missing) and its *outcome*, less those already
    *posted*: the money is taken once Stripe withdrew, reinstated or decided it lost; given
    back when it is reinstated or won (unless lost); lost when it is lost. A posting is never
    undone, so a step contradicting one already posted adds nothing."""
    lost = outcome == "lost"
    back = not lost and (outcome == "won" or "funds_reinstated" in steps)
    taken = lost or bool({"funds_withdrawn", "funds_reinstated"} & set(steps))
    owed = [p for p, holds in (("funds_withdrawn", taken), ("funds_reinstated", taken and back),
                               ("lost", taken and lost)) if holds]
    settled = {"funds_reinstated", "lost"} & set(posted)
    return [p for p in owed if p not in posted and not (p in ("funds_reinstated", "lost") and settled)]


async def record_stripe_dispute(session, company_id, row: Projection, payment: dict, *, dispute_id: str,
                                state: str, outcome: str | None, amount_minor: int, currency: str,
                                limit_minor: int, occurred_at: datetime.datetime | None) -> bool:
    """Record one step of a card dispute on the online *payment* of the locked document
    *row*, and post what it adds to the money the dispute has moved (``_dispute_postings``):
    the amount taken is the amount given back or lost, so Disputed payments always clears. The
    payment and the invoice stay as they are. The company is told of each step, once.
    Only ``payments.receive_dispute`` calls it, after checking the dispute belongs to
    *payment* (no more than *limit_minor*, kept with the step); the caller commits. False
    when the step was already recorded."""
    from celerp.events.engine import emit_event
    from celerp.notifications import service as notif_service
    from celerp.services import auto_je

    before = (payment.get("disputes") or {}).get(dispute_id) or {}
    postings = _dispute_postings([*before.get("steps", ()), state], before.get("outcome") or outcome,
                                 before.get("posted", ()))
    entry = await emit_event(
        session, company_id=company_id, entity_id=row.entity_id, entity_type="doc",
        event_type="doc.payment.disputed",
        data={"payment_index": payment["index"], "reference": payment["reference"], "dispute_id": dispute_id,
              "state": state, "outcome": outcome, "amount_minor": amount_minor, "currency": currency.lower(),
              "occurred_at": occurred_at.isoformat() if occurred_at else None, "limit_minor": limit_minor,
              "posted": postings},
        actor_id=await _company_owner_id(session, company_id), location_id=None, source=STRIPE,
        idempotency_key=pay.dispute_step_key(dispute_id, state))
    if getattr(entry, "was_deduped", False):
        return False
    moved = before.get("withdrawn_minor") or amount_minor
    for posting in postings:
        await auto_je.post_dispute_adjustment(
            session, company_id=company_id, user_id=await _company_owner_id(session, company_id),
            doc_id=row.entity_id, payment=payment, dispute_id=dispute_id, step=posting,
            amount_minor=moved, currency=currency, occurred_at=occurred_at)
    await notif_service.create_keyed(
        session, company_id, "accounting", "notice.payment_dispute",
        {"document": _doc_ref(row.state) or row.entity_id, "amount": pay.dispute_amount(amount_minor, currency),
         "status": {"key": pay.dispute_status_key({"state": state, "outcome": outcome})}},
        action_url=f"/docs/{row.entity_id}", priority="high")
    return True


# ── Public: pay, and the customer's return ───────────────────────────────────

_NOT_SET_UP = "Online payment is not set up for this invoice. Please contact the business that sent it."


@public_router.get("/pay/{token}", openapi_extra=agent_excluded("public"))
async def start_payment(token: str, session: AsyncSession = Depends(get_session)):
    company_id, entity_id, state = await _doc_for_token(session, token)
    if state is None:
        raise HTTPException(status_code=404, detail=t("documents.err_pay_link_unknown"))
    if not pay.payments_enabled():
        raise HTTPException(status_code=503, detail=t("documents.err_pay_unavailable"))
    if (state.get("doc_type") not in _PAYABLE_TYPES or _outstanding(state) <= 0
            or not is_awaiting_payment(state.get("doc_type"), state.get("status"))):
        raise HTTPException(status_code=409, detail=refusal(
            "pay.not_awaiting_payment", "This document is not awaiting payment, so it cannot be paid online."))
    currency = state.get("currency", "USD")
    ref = _doc_ref(state) or entity_id.split(":")[-1][:8]
    try:
        books = await payment_books(session, company_id, state)
    except ValueError:
        raise HTTPException(status_code=409, detail=t("documents.err_pay_not_payable"))
    try:
        amount = pay.to_stripe_amount(_outstanding(state), currency)
    except Refused as exc:
        raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc
    try:
        await require_online_deposit_account(session, company_id, books["deposit_account"])
    except HTTPException as exc:
        log.warning("Online payment refused for %s: %s", entity_id, exc.detail)
        raise HTTPException(status_code=409, detail=_NOT_SET_UP) from exc
    try:
        result = await pay.create_checkout(
            amount_minor=amount, currency=currency,
            description=f"Invoice {ref}",
            company_id=str(company_id), entity_id=entity_id, share_token=token,
            generation=await pay.checkout_generation(), context=books,
        )
    except pay.CheckoutPaused:
        raise HTTPException(status_code=409, detail=t("documents.err_pay_paused"))
    if not _stripe_url(result):
        raise HTTPException(status_code=502, detail=t("documents.err_pay_start_failed"))
    await pay.tell_stripe_sync_parked(session, company_id)
    return RedirectResponse(result["url"], status_code=303)


@public_router.get("/pay/{token}/return", openapi_extra=agent_excluded("public"))
async def return_from_payment(token: str):
    """Customer's return from Stripe: back to the invoice. Nothing is recorded here;
    Celerp Connect delivers the payment once Stripe reports it paid."""
    return RedirectResponse(f"/share/{token}", status_code=303)


# ── Authed: merchant Connect status + one-click connect/disconnect ───────────

@router.get("/payments/enabled", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Show whether online card payments on invoices are turned on.")
async def payments_enabled_flag(user=Depends(get_current_user)) -> dict:
    """Cached feature flag, in-memory: cheap enough for per-page-render gates
    (the settings page uses /payments/status for the authoritative answer)."""
    return {"enabled": pay.payments_enabled()}


def _stripe_url(result) -> bool:
    """Cloud answered with an https address to send the user to."""
    url = result.get("url") if isinstance(result, dict) else None
    return isinstance(url, str) and url.startswith("https://")


@router.get("/payments/status", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Show the state of the company's online payments account.")
async def payments_status(user=Depends(get_current_user)) -> dict:
    return await pay.connect_status()


@router.post("/payments/connect", dependencies=[Depends(require_install_owner)], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/payments"}, summary="Get the link that connects an online payments account so customers can pay invoices by card.")
async def payments_connect() -> dict:
    """Begin Connect OAuth via Cloud; returns {url} for the UI to redirect to."""
    result = await pay.connect_start()
    if not _stripe_url(result):
        raise HTTPException(status_code=502, detail=t("documents.err_stripe_connect_failed"))
    return {"url": result["url"]}


@router.post("/payments/disconnect", dependencies=[Depends(require_install_owner)], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/payments"}, summary="Disconnect the company's online payments account.")
async def payments_disconnect() -> dict:
    """What Cloud did: disconnected, or disconnecting while existing payments finish."""
    result = await pay.disconnect()
    if result is None:
        raise HTTPException(status_code=502, detail=t("error.stripe_disconnect_failed"))
    return result


@router.get("/payments/unmatched", dependencies=[Depends(require_install_owner)], openapi_extra={"x-celerp-agent": True}, summary="List online payments received that are not matched to an invoice of this company.")
async def payments_unmatched(company_id=Depends(get_current_company_id),
                             session: AsyncSession = Depends(get_session)) -> dict:
    """Online payments received for a company or invoice that no longer exists, or
    that the invoice refused, and the refunds of online payments kept until their
    payment is on its invoice, each newest first. Each date is a business day in the
    timezone of the company the row books in: its own company while that exists,
    else this one, which recording it from here books it on; none when that
    timezone is not usable. A payment Stripe never dated says so ("action":
    "set_paid_date"): a person sets the day it was paid before recording it, and a day
    a person set is marked as theirs. The card disputes a payment keeps while no invoice
    holds it ("disputes", where each stands, as a payment entry holds them) show on its first
    part listed."""
    payments, refunds = await pay.unmatched_payments(session), await pay.unmatched_refunds(session)
    disputes = await pay.kept_disputes(session, [p.reference for p in payments])
    names, applied, books_company = await _names_still_here(session, [*payments, *refunds])
    here = await session.get(Company, company_id)

    def day(row, instant: datetime.datetime | None) -> str | None:
        company = books_company(row) or here
        try:
            timezone = business_timezone(((company.settings or {}) if company else {}).get("timezone")).key
        except ValueError:
            return None
        return business_date_at(instant, timezone) if instant else None

    return {"items": [{
        "reference": p.reference, "amount": figure_text(pay.stripe_amount(p.amount_minor, p.currency)),
        "currency": p.currency, **names(p), "received_on": day(p, p.received_at), "paid_on": day(p, p.paid_at),
        "paid_on_set_by_person": p.paid_at_set_by is not None, "disputes": disputes.get(p.reference) or {},
        "action": "set_paid_date" if p.paid_at is None else None,
    } for p in payments], "refunds": [{
        "refund_id": r.refund_id, "cycle": r.cycle, "transition": r.transition, "reference": r.reference,
        "amount": figure_text(pay.stripe_amount(r.amount_minor, r.currency)), "currency": r.currency,
        **names(r), "received_on": day(r, r.received_at), "refunded_on": day(r, r.occurred_at),
        **applied(r),
    } for r in refunds]}


# Why an unmatched payment was not recorded on the chosen invoice
# (``pay.UnmatchedRefused``), each reason's catalog key.
UNMATCHED_REFUSALS = {
    "gone": "pay.unmatched_refused_gone",
    "other_company": "pay.unmatched_refused_other_company",
    "missing": "pay.unmatched_refused_missing",
    "not_invoice": "pay.unmatched_refused_not_invoice",
    "status": "pay.unmatched_refused_status",
    "currency": "pay.unmatched_refused_currency",
    "paid": "pay.unmatched_refused_paid",
    "too_small": "pay.unmatched_refused_too_small",
    "no_paid_time": "pay.unmatched_refused_no_paid_time",
    "paid_time_reported": "pay.unmatched_refused_paid_time_reported",
    "paid_in_future": "pay.unmatched_refused_paid_in_future",
    "paid_in_opening": "pay.unmatched_refused_paid_in_opening",
    "refused": "pay.unmatched_refused_refused",
    "not_held": "pay.unmatched_refund_not_held",
    "refund_refused": "pay.unmatched_refund_refused",
    "short": "pay.unmatched_refund_short",
    "reversed": "pay.unmatched_refund_reversed",
    "released": "pay.unmatched_refund_released",
}


class UnmatchedRecordBody(BaseModel):
    reference: str
    entity_id: str


_UNMATCHED_RECORDERS = [Depends(require_install_owner), require_permission("record_payments")]


def _unmatched_refused(refused: pay.UnmatchedRefused) -> HTTPException:
    """The answer to ``refused``: the invoice's own refusal when it names a way out, else the
    unmatched list's message for its reason."""
    named = refused.detail or catalog_refusal(UNMATCHED_REFUSALS[refused.reason])
    return HTTPException(status_code=409, detail={**named, "reason": refused.reason})


@router.get("/payments/unmatched/invoices", dependencies=_UNMATCHED_RECORDERS, openapi_extra={"x-celerp-agent": True}, summary="List the invoices an unmatched online payment can be recorded on.")
async def payments_unmatched_invoices(reference: str, company_id=Depends(get_current_company_id),
                                      session: AsyncSession = Depends(get_session)) -> dict:
    """The invoices of the current company the unmatched payment *reference* can be
    recorded on: open, in its currency, owing at least the whole payment
    (``unmatched_refusal``), by reference."""
    kept = await pay.unmatched_payment(session, reference)
    if kept is None:
        raise _unmatched_refused(pay.UnmatchedRefused("gone"))
    try:
        await pay.refuse_other_company(session, kept, company_id)
    except pay.UnmatchedRefused as refused:
        raise _unmatched_refused(refused) from None
    amount = pay.unmatched_amount(kept)
    rows = (await session.scalars(select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "doc",
        Projection.state["doc_type"].as_string().in_(_PAYABLE_TYPES)))).all()
    items = [{"id": r.entity_id, "ref": _doc_ref(r.state) or r.entity_id,
              "contact_name": r.state.get("contact_name"), "outstanding": money_text(_outstanding(r.state), kept.currency),
              "currency": kept.currency}
             for r in rows if unmatched_refusal(r.state, amount, kept.currency, await _awaited(session, company_id, r)) is None]
    return {"items": sorted(items, key=lambda i: i["ref"])}


@router.post("/payments/unmatched/record", dependencies=_UNMATCHED_RECORDERS, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/payments"}, summary="Record an unmatched online payment on an invoice of this company.")
async def payments_unmatched_record(body: UnmatchedRecordBody, company_id=Depends(get_current_company_id),
                                    session: AsyncSession = Depends(get_session)) -> dict:
    """Record the unmatched payment on an invoice of the current company
    (``payments.record_unmatched_payment``): 409 with the reason when it cannot be,
    and nothing is recorded. Recording it on the same invoice again changes nothing."""
    try:
        await pay.record_unmatched_payment(session, company_id, body.reference, body.entity_id)
    except pay.UnmatchedRefused as refused:
        raise _unmatched_refused(refused) from None
    await session.commit()
    await pay.place_kept_disputes(pay.receipt_of(body.reference))
    return {"reference": body.reference, "entity_id": body.entity_id}


class UnmatchedPaidDateBody(BaseModel):
    reference: str
    paid_on: datetime.date | None


@router.post("/payments/unmatched/paid-date", dependencies=_UNMATCHED_RECORDERS, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/payments"}, summary="Set the day an unmatched online payment Stripe never dated was paid.")
async def payments_unmatched_paid_date(body: UnmatchedPaidDateBody, company_id=Depends(get_current_company_id),
                                       user=Depends(get_current_user),
                                       session: AsyncSession = Depends(get_session)) -> dict:
    """Set, or clear with null, the day an unmatched payment Stripe never dated was
    paid (``payments.set_unmatched_paid_date``), so it can be recorded on an invoice:
    409 with the reason when it cannot be, and nothing changes."""
    try:
        await pay.set_unmatched_paid_date(session, company_id, body.reference, body.paid_on, str(user.id))
    except pay.UnmatchedRefused as refused:
        raise _unmatched_refused(refused) from None
    await session.commit()
    return {"reference": body.reference, "paid_on": body.paid_on.isoformat() if body.paid_on else None}


class UnmatchedRefundBody(BaseModel):
    # A field it does not take (an invoice named to undo) is refused by name, never ignored.
    model_config = ConfigDict(extra="forbid")
    refund_id: str
    cycle: Count


class UnmatchedRefundApplyBody(UnmatchedRefundBody):
    entity_id: str


@router.get("/payments/unmatched/refunds/invoices", dependencies=_UNMATCHED_RECORDERS, openapi_extra={"x-celerp-agent": True}, summary="List the invoices of this company an unmatched refund can be applied to.")
async def payments_unmatched_refund_invoices(refund_id: str, cycle: Count, company_id=Depends(get_current_company_id),
                                             session: AsyncSession = Depends(get_session)) -> dict:
    """The invoices of the current company holding the payment the kept refund
    (*refund_id*, *cycle*) gives money back from, by reference: the ones a person can
    apply it to (``payments.apply_unmatched_refund``)."""
    try:
        kept = await pay.unmatched_refund(session, company_id, refund_id, cycle)
    except pay.UnmatchedRefused as refused:
        raise _unmatched_refused(refused) from None
    items = [{"id": r.entity_id, "ref": _doc_ref(r.state) or r.entity_id,
              "contact_name": r.state.get("contact_name"), CURRENCY: kept.currency}
             for r in await payment_holders(session, company_id, kept.reference)]
    return {"items": sorted(items, key=lambda i: i["ref"])}


async def payment_holders(session, company_id, reference: str) -> list[Projection]:
    """The invoices of *company_id* holding the online payment *reference*
    (holds_online_payment): the ones a kept refund of it can be applied to, and the ones a
    person's application gives it back from (``payments._person_refund_pieces``)."""
    from celerp_docs.routes import holds_online_payment
    rows = (await session.scalars(select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "doc",
        Projection.state["doc_type"].as_string().in_(_PAYABLE_TYPES)))).all()
    return [r for r in rows if holds_online_payment(r.state or {}, reference)]


@router.post("/payments/unmatched/refunds/apply", dependencies=_UNMATCHED_RECORDERS, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/payments"}, summary="Apply an unmatched refund to an invoice of this company holding its payment.")
async def payments_unmatched_refund_apply(body: UnmatchedRefundApplyBody, company_id=Depends(get_current_company_id),
                                          session: AsyncSession = Depends(get_session)) -> dict:
    """Apply the kept refund to an invoice of the current company holding its payment
    (``payments.apply_unmatched_refund``): 409 with the reason when it cannot be, and
    nothing changes. Undone with ``/payments/unmatched/refunds/unapply``."""
    try:
        await pay.apply_unmatched_refund(session, company_id, body.refund_id, body.cycle, body.entity_id)
    except pay.UnmatchedRefused as refused:
        raise _unmatched_refused(refused) from None
    await session.commit()
    return {"refund_id": body.refund_id, "cycle": body.cycle, "entity_id": body.entity_id}


@router.post("/payments/unmatched/refunds/unapply", dependencies=_UNMATCHED_RECORDERS, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/payments"}, summary="Undo applying an unmatched refund to an invoice.")
async def payments_unmatched_refund_unapply(body: UnmatchedRefundBody, company_id=Depends(get_current_company_id),
                                            session: AsyncSession = Depends(get_session)) -> dict:
    """Take the kept refund back from the invoice a person applied it to
    (``payments.unapply_unmatched_refund``): it waits with the unmatched refunds again.
    409 with the reason when it cannot be, and nothing changes."""
    try:
        await pay.unapply_unmatched_refund(session, company_id, body.refund_id, body.cycle)
    except pay.UnmatchedRefused as refused:
        raise _unmatched_refused(refused) from None
    await session.commit()
    return {"refund_id": body.refund_id, "cycle": body.cycle}


def _doc_ref(state: dict) -> str | None:
    """The reference a person knows a document by, when it has one."""
    return state.get("ref_id") or state.get("doc_number")


async def _names_still_here(session: AsyncSession, rows: list):
    """For unmatched *rows*: a function giving each row's company and document ids
    with the company's name and the document's reference, each None once it no
    longer exists here (the rows outlive both), one giving a kept refund's invoice a
    person applied it to with its reference, and one giving the row's Company while
    it exists."""
    ids = {}
    for company_id in {c for row in rows for c in (row.former_company, getattr(row, "applied_company", None)) if c}:
        try:
            ids[company_id] = uuid.UUID(company_id)
        except ValueError:
            pass
    companies, docs = {}, {}
    if ids:
        companies = {c.id: c for c in (await session.scalars(
            select(Company).where(Company.id.in_(ids.values())))).all()}
        docs = {(d.company_id, d.entity_id): _doc_ref(d.state) or d.entity_id for d in (await session.scalars(
            select(Projection).where(Projection.company_id.in_(ids.values()),
                                     Projection.entity_id.in_({d for row in rows for d in (
                                         row.document, getattr(row, "applied_document", None)) if d})))).all()}

    def names(row) -> dict:
        cid = ids.get(row.former_company)
        company = companies.get(cid)
        return {"company_id": row.former_company, "company_name": company.name if company else None,
                "document_id": row.document, "document_ref": docs.get((cid, row.document))}

    def applied(row) -> dict:
        return {"applied_document_id": row.applied_document,
                "applied_document_ref": docs.get((ids.get(row.applied_company), row.applied_document))}
    return names, applied, lambda row: companies.get(ids.get(row.former_company))
