# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Online invoice payment via Stripe, brokered by Celerp Connect.

The instance stores no Stripe credentials: it asks Celerp Connect to create a Checkout
Session on the merchant's connected account. Payment surfaces are gated on a
"payments enabled" flag; Celerp Connect delivers each confirmed payment, which records
through the same path as a manual payment.

A delivery (payment, fees, refund, release) is recorded on invoices, so while the
company it is written to cannot use Documents (turned off, or not started yet) it is
refused before anything is written (``needs_modules``) and not acknowledged.
"""
from __future__ import annotations

import contextlib
import functools
import itertools
from dataclasses import dataclass
from typing import NamedTuple
import logging
import uuid
from datetime import date, datetime, time, timezone
from decimal import Decimal

from sqlalchemy import case, delete, func, select, update

from celerp.models.payment_closure import (REFUND_OPEN, PaymentClosure, PaymentRecovery, ReceiptAllocation,
                                           UnmatchedPayment, UnmatchedRefund)
from celerp.modules.boundary import ModuleRefused, judge_writes, needs_modules, require_company_uses
from celerp.schemas.numbers import BIGINTEGER_MAX, INTEGER_MAX
from celerp.services.money import CURRENCY, figure_text, money_total, round_money, to_decimal
from celerp.services.recognition import PREFIX
from ui.i18n import t
from celerp.accounting_roles import Refused, named_refusal
from celerp.events.types import EventType

log = logging.getLogger(__name__)

# A delivery needs Documents on the company it names. A payment recorded on another
# company's invoice is judged by that company once it is known (_home_uses_documents).
_on_invoices = needs_modules("celerp-docs", company=lambda payload: payload.get("company_id"))


async def _home_uses_documents(session, home: tuple[uuid.UUID, str]) -> None:
    """A payment a person recorded on another company's invoice is written there, not
    to the company its deliveries name: refused the same way, before anything is
    written, while that company has Documents turned off, and judged again by every write
    made there (``judge_writes``)."""
    from celerp.models.company import Company
    company = await session.get(Company, home[0])
    require_company_uses(company.settings if company is not None else None, "celerp-docs")
    judge_writes(home[0], "celerp-docs")

# GL account online payments clear to, per channel and for online payments generally.
# With neither chosen, payments land on the company's default deposit account.
ONLINE_DEPOSIT_ACCOUNT_KEY = "stripe_deposit_account"
WOOCOMMERCE_DEPOSIT_ACCOUNT_KEY = "woocommerce_deposit_account"
# A payment waiting on the unmatched list, recorded on no invoice; a kept refund a person
# applied that waits, applied to none.
_WAITING = UnmatchedPayment.recorded_company.is_(None)
_WAITING_APPLIED = ((UnmatchedRefund.transition == "applied") & UnmatchedRefund.applied_company.is_(None)
                    & REFUND_OPEN)


def payments_enabled() -> bool:
    """Whether online payment is available (cached flag from Celerp Connect).

    Cheap enough for the per-render pay-button gate.
    """
    from celerp.gateway.state import get_feature_flags
    return bool(get_feature_flags().get("payments_enabled"))


async def _cloud_request(method: str, path: str, payload: dict | None = None) -> dict | None:
    """Use durable instance authority; a live WebSocket is not billing authority."""
    from celerp.config import settings
    if settings.cloud_disconnected:
        return None
    from celerp.services.cloud_entitlement import authenticated_request
    try:
        response = await authenticated_request(method, path, total_s=20.0, json=payload)
        if response is None or response.status_code != 200:
            return None
        data = response.json()
        return data if isinstance(data, dict) else None
    except Exception as exc:
        log.warning("cloud %s %s failed: %s", method, path, exc)
        return None


async def _cloud_get(path: str) -> dict | None:
    return await _cloud_request("GET", path)


async def _cloud_post(path: str, payload: dict) -> dict | None:
    return await _cloud_request("POST", path, payload)


# ── Stripe amount units ──────────────────────────────────────────────────────
# Stripe's own unit rules (docs.stripe.com/currencies), which are not the books'
# precision (money.currency_dp): MGA is kept in hundredths but charged in whole
# ariary, and ISK and UGX are counted in hundredths but charged in whole units.
# Every amount sent to or received from Stripe crosses here.

_STRIPE_ZERO_DECIMAL = frozenset(
    "BIF CLP DJF GNF JPY KMF KRW MGA PYG RWF VND VUV XAF XOF XPF".split())
_STRIPE_THREE_DECIMAL = frozenset("BHD JOD KWD OMR TND".split())  # last digit always 0
_STRIPE_WHOLE_UNITS = frozenset({"ISK", "UGX"})  # two decimals in the API, always 00


def _stripe_exponent(currency: str) -> int:
    code = currency.upper()
    if code in _STRIPE_ZERO_DECIMAL:
        return 0
    return 3 if code in _STRIPE_THREE_DECIMAL else 2


def stripe_amount(api_amount: int, currency: str) -> Decimal:
    """*api_amount*, an integer amount in Stripe's units, as an amount of *currency*."""
    return to_decimal(api_amount).scaleb(-_stripe_exponent(currency))


def to_stripe_amount(amount, currency: str) -> int:
    """*amount* of *currency* as the integer Stripe charges. ValueError, never rounding,
    when the books and Stripe cannot both hold it exactly: not positive, finer than the
    books keep *currency* or than Stripe charges it, a fraction of an ISK or UGX, or a
    three-decimal amount not ending in 0."""
    value = to_decimal(amount)
    scaled = value.scaleb(_stripe_exponent(currency))
    code = currency.upper()
    if (value <= 0 or value != round_money(value, code) or scaled != scaled.to_integral_value()
            or (code in _STRIPE_WHOLE_UNITS and value != value.to_integral_value())
            or (code in _STRIPE_THREE_DECIMAL and scaled % 10)):
        raise Refused("error.stripe_amount", value=value, code=code)
    return int(scaled)


def from_stripe_amount(api_amount: int, currency: str) -> Decimal:
    """*api_amount*, as Stripe reports a charge, as an amount of *currency*: the exact
    inverse of ``to_stripe_amount``, and ValueError for any integer it would not produce."""
    value = stripe_amount(api_amount, currency)
    try:
        to_stripe_amount(value, currency)
    except ValueError as exc:
        raise Refused("error.stripe_amount_inexact", value=api_amount, code=currency.upper()) from exc
    return value


def signed_stripe_amount(api_amount: int, currency: str) -> Decimal:
    """*api_amount*, a signed amount as Stripe reports a balance move, a credit note part or
    a total of them, as an amount of *currency*: 0 is 0, and any other size is read by
    ``from_stripe_amount`` with its sign kept."""
    if api_amount == 0:
        return stripe_amount(0, currency)
    value = from_stripe_amount(abs(api_amount), currency)
    return value if api_amount > 0 else -value


def stripe_day(epoch: int, tz) -> date:
    """The company's day, in its timezone *tz*, of a moment Stripe reports (*epoch*, Unix
    seconds): the one reading of a Stripe timestamp as a date of the books."""
    return datetime.fromtimestamp(epoch, tz).date()


# ── Payment (customer-facing, via the hosted invoice view) ───────────────────

# The relay codes of a checkout refused while a System Recovery restore is unconfirmed.
CHECKOUT_PAUSED_CODES = frozenset({"recovery_pending", "generation_stale"})


class CheckoutPaused(Exception):
    """New online payments wait for a System Recovery restore Celerp Connect has not
    confirmed: until it has, a payment the restore lost may not be recorded again yet,
    so an invoice it paid could look unpaid."""


async def checkout_generation() -> int:
    """The installation's current payment generation, which every new payment carries.
    Raises CheckoutPaused while a System Recovery restore is unconfirmed."""
    try:
        async with _own_session() as session:
            generation = await report_recoveries(session)
    except PaymentsNotClosed:
        generation = None
    except Exception:
        log.warning("Checking for unconfirmed System Recovery restores failed", exc_info=True)
        generation = None
    if generation is None:
        raise CheckoutPaused
    return generation


async def create_checkout(*, amount_minor: int, currency: str, description: str,
                          company_id: str, entity_id: str,
                          share_token: str, generation: int, context: dict) -> dict | None:
    """Ask Cloud to open a Checkout Session on the merchant's connected account, for
    the installation's payment *generation*. *context* is the books the payment will
    be recorded on; Cloud keeps it and returns it with every delivery of the payment.

    Returns {"url": <stripe checkout url>} (redirect the customer there), or None on
    failure. Raises CheckoutPaused when Cloud holds new payments for a restore.
    `amount_minor` is the balance due in Stripe's units (``to_stripe_amount``).
    """
    from celerp.config import settings
    if settings.cloud_disconnected:
        return None
    answer = await _cloud_answer("/billing/connect/checkout", {
        "amount_minor": amount_minor, "currency": currency,
        "description": description[:250],
        "company_id": company_id, "entity_id": entity_id,
        "share_token": share_token, "generation": generation, "context": context,
    })
    if answer is not None and answer[0] == 409 and answer[1].get("detail") in CHECKOUT_PAUSED_CODES:
        raise CheckoutPaused
    return answer[1] if answer is not None and answer[0] == 200 else None


class PaymentsNotClosed(Exception):
    """Celerp Connect did not confirm that a company's online payments are closing.

    ``reason`` is "disconnected", "payment_settling", "payment_unrecorded",
    "reconnect_required" (a payment can be checked only once the merchant reconnects
    the Stripe account they withdrew), "update_required" (a refund waits for a
    version of Celerp that can record it), "fees_settling" (a payment's or refund's
    provider fees are not reported or recorded yet) or "unconfirmed".
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_CLOSURE = "/billing/connect/companies/retire"
_RECOVERY = "/billing/connect/recovery"
_PREPARED = ("prepared", "retired")
_REFUSED = ("payment_settling", "payment_unrecorded", "reconnect_required", "update_required",
            "fees_settling")
# Answers after which a step can never succeed: the request is forgotten, and Celerp
# Connect keeps the company's payments closed.
_FINAL = {"finalize": ("generation_stale", "cancelled", "not_prepared"),
          "cancel": ("retired",)}
RECONCILE_INTERVAL_S = 300


def _own_session():
    import celerp.db
    from sqlalchemy.ext.asyncio import AsyncSession
    return AsyncSession(bind=celerp.db.engine, expire_on_commit=False)


async def _cloud_answer(path: str, payload: dict) -> tuple[int, dict] | None:
    """Celerp Connect's status and answer to one payment lifecycle request, or None when
    there is no readable answer."""
    from celerp.services import cloud_entitlement
    try:
        response = await cloud_entitlement.authenticated_request("POST", path, total_s=30.0, json=payload)
        data = response.json() if response is not None else None
    except Exception as exc:
        log.warning("Celerp Connect payment request %s failed: %s", path, type(exc).__name__)
        return None
    return (response.status_code, data) if isinstance(data, dict) else None


async def _closure_step(step: str, closure: PaymentClosure) -> tuple[int, dict] | None:
    return await _cloud_answer(f"{_CLOSURE}/{step}", {
        "company_id": str(closure.target_company), "operation_id": str(closure.operation_id),
        "generation": closure.generation})


def _reached(answer: tuple[int, dict] | None, closure: PaymentClosure, states: tuple[str, ...]) -> bool:
    return answer is not None and answer[0] == 200 and answer[1] in [
        {"company_id": str(closure.target_company), "operation_id": str(closure.operation_id), "state": state}
        for state in states]


class _Moved(Exception):
    """A person recorded the unmatched payment on an invoice, or applied its kept refund,
    while it was being delivered; delivered again, it goes there."""


_MOVED_ATTEMPTS = 3

# The notice param naming the invoice a payments notice is about.
_NOTICE_DOCUMENT = "document"


def _again_when_moved(receive):
    """Take a delivery again at once, re-read under its locks, when a person moved its
    payment or refund while it ran (_Moved), as Cloud would deliver it again; still moving
    after _MOVED_ATTEMPTS, it raises, so Cloud delivers it again."""
    @functools.wraps(receive)
    async def again(payload: dict) -> bool:
        for _ in range(_MOVED_ATTEMPTS - 1):
            try:
                return await receive(payload)
            except _Moved:
                pass
        return await receive(payload)
    return again


def _then_place_kept_disputes(receive):
    """Once a delivery of a payment or a card dispute is recorded and committed, post what
    its payment keeps of a dispute in the books that own it (place_kept_disputes)."""
    @functools.wraps(receive)
    async def placed(payload: dict) -> bool:
        done = await receive(payload)
        named = _delivered_for(payload)
        if done is True and named is not None:
            await place_kept_disputes(named[2])
        return done
    return placed


@_on_invoices
@_then_place_kept_disputes
@_again_when_moved
async def receive_payment(payload: dict) -> bool:
    """Record an online payment delivered by Celerp Connect: on its invoice, on the
    books its payment page opened with and the day it was paid (``managed``: Stripe
    manages it; one paid on a page opened before pages carried their books is the
    company's, see ``record_stripe_payment``), when the invoice can
    take the whole charge, otherwise among the unmatched payments, whole (it names no
    invoice, as a Stripe payment adopted without one does, the company
    or the invoice no longer exists, the invoice is already paid, it owes less than
    the charge, or it refuses it, as it does a delivery without usable books). True once recorded
    either way (Cloud is then told it arrived), False for a delivery that names no
    payment, or no whole positive amount in a named currency (``_counted``), or for a split
    payment whose invoice refuses to let a share Stripe moved go (_receive_split). Raises when nothing could be recorded, so Cloud delivers it again.
    Recording the same payment twice changes nothing.

    Every delivery tries the invoice again, even for a payment already among the
    unmatched: one the invoice now takes, or already holds, leaves the unmatched
    payments in the same transaction that records it, and the refunds of it kept
    until then apply in that transaction too, in the order Stripe reported them. A
    payment kept after it stopped being linked to Stripe stops being linked to
    Stripe with it (``receive_release``). One a person recorded on another invoice
    (``record_unmatched_payment``) stays there."""
    from fastapi import HTTPException
    from celerp.models.projections import Projection
    from celerp_docs.routes_payments import record_stripe_payment
    named = _delivered_for(payload)
    amount_minor, currency = payload.get("amount_minor"), payload.get("currency")
    if not (named and _counted(amount_minor) and isinstance(currency, str) and currency.strip()):
        return False
    company_id, entity_id, reference = named
    managed = payload.get("managed") is True
    currency = currency.strip().upper()
    try:
        paid_at = datetime.fromisoformat(str(payload.get("paid_at")))
    except ValueError:
        paid_at = None
    if paid_at is not None and paid_at.utcoffset() is None:
        paid_at = None  # no zone, so no business day it can be placed on
    cid = _company(company_id)
    if "shares" in payload:
        parts = _split_parts(payload.get("shares"), amount_minor)
        if parts is None:
            return False
        return await _receive_split(payload, cid, reference, parts, amount_minor, currency, paid_at, managed)
    async with _own_session() as session:
        home = await recorded_on(session, reference)
        if home is not None:
            await _home_uses_documents(session, home)
            await _deliver_to_recorded(session, home, reference, origin=(company_id, entity_id))
            await session.commit()
            return True
        # A reset waits for this lock; once it has deleted the company, the payment is unmatched.
        live = bool(cid) and await _lock_company_of(session, cid)
        if not await _admit_allocation(session, reference, payload):
            return True
        row = await session.get(Projection, (cid, entity_id)) if live and entity_id else None
        document = ((row.state or {}).get("ref_id") or (row.state or {}).get("doc_number")) if row is not None else None
        if row is not None:
            rows = await _lock_receipt(session, reference)
            kept = rows.get(reference)
            if kept is not None and kept.recorded_company is not None:
                raise _Moved(reference)
            # A share of the payment posted while Stripe split it is no part of this allocation.
            leaving = await _detached_shares(session, cid, reference, {},
                                             {k for k, r in rows.items() if r.recorded_company is not None},
                                             whole_on=entity_id)
            allowed, _, released = await _allocate(
                session, rows, reference, company_id, amount_minor, currency, paid_at, home=cid,
                posting=[(reference, amount_minor, None)], kept=[], rest=(reference, None),
                leaving=frozenset(leaving))
            await _lock_kept_refunds(session, reference)
            off = await _take_off_leaving(session, cid, reference, leaving, {entity_id})
            if off is None:
                return False
            try:
                if allowed:
                    await record_stripe_payment(session, cid, entity_id, dict(off.docrows[entity_id].state),
                                                reference=reference, amount_minor=amount_minor, currency=currency,
                                                paid_at=paid_at, context=payload.get("context"), managed=managed,
                                                request_key=payload.get("request_key"))
                await _settle_leaving(session, cid, reference, [], entity_id, off)
                await conserve_receipt(session, cid, reference, amount_minor)
                await _follow_holding(session, cid, entity_id, reference, released)
                await session.commit()  # already recorded: only the unmatched row goes
                return True
            except HTTPException as exc:
                if exc.status_code >= 500 or isinstance(exc, ModuleRefused):
                    raise
                await session.rollback()
                log.error("Invoice %s refused online payment %s: %s", entity_id, reference, exc.detail)
                live = await _lock_company_of(session, cid)  # the rollback let the company lock go
                if not await _admit_allocation(session, reference, payload):  # and the payment's order
                    return True
        rows = await _lock_receipt(session, reference)
        # Only a delivery naming an invoice reallocates: one naming none (adopted without one,
        # or the first delivery sent again) leaves the shares posted where they are.
        leaving = await _detached_shares(session, cid, reference, {}, {
            k for k, r in rows.items() if r.recorded_company is not None},
            whole_on=entity_id) if live and entity_id else {}
        await _allocate(session, rows, reference, company_id, amount_minor, currency, paid_at,
                        home=cid if live else None, posting=[], kept=[], rest=(reference, entity_id or None),
                        leaving=frozenset(leaving))
        if leaving:
            await _lock_kept_refunds(session, reference)
            if (off := await _take_off_leaving(session, cid, reference, leaving, set())) is None:
                return False
            await _settle_leaving(session, cid, reference, [], None, off)
        await conserve_receipt(session, cid if live else None, reference, amount_minor)
        if live:
            if row is not None:
                from celerp.services import collection
                await collection.charge_kept(session, cid, entity_id, reference)
            await _notify_unmatched(session, cid, document or entity_id or reference, reference,
                                    dispute_amount(amount_minor, currency))
        await session.commit()
    return True


async def _detached_shares(session, home: uuid.UUID, reference: str, shares: dict[str, int],
                           keep: set[str], whole_on: str | None = None) -> dict[str, str]:
    """The parts of the provider payment *reference* posted on invoices of *home* that
    Stripe's current allocation no longer gives them: a share the split allocation *shares*
    (invoice, amount) does not give that amount (detached from its invoice, or attached again
    for another amount), and the whole payment posted on any document but *whole_on*, the
    one a whole allocation gives it to (None for a split one). By allocation key, the document
    holding each; none of *keep* (recorded by a person, or kept because something followed
    on it)."""
    out = {}
    for doc_id, p in await _receipt_entries(session, home, reference):
        key = allocation_of(p)
        invoice = key.removeprefix(reference + ":")
        if p.get("method") != STRIPE or p.get("status") != "active" or key in keep or invoice == "balance":
            continue
        if (doc_id != whole_on if invoice == key
                else to_stripe_amount(p["amount"], p.get(CURRENCY) or "USD") != shares.get(invoice)):
            out[key] = doc_id
    return out


def _split_parts(shares, amount_minor: int) -> list[tuple[str, int]] | None:
    """Stripe's allocation of a split payment as delivered: (Stripe invoice id, amount
    applied to it) for each invoice, at most the amount received in all; none once Stripe
    has detached it from every invoice (all of it on the customer's balance). None for an
    allocation in another shape, which names no payment."""
    if not isinstance(shares, list):
        return None
    parts = [(s.get("invoice"), s.get("amount_minor")) for s in shares if isinstance(s, dict)]
    if (len(parts) != len(shares) or len({i for i, _ in parts}) != len(parts)
            or not all(isinstance(i, str) and i.startswith("in_") and len(i) <= 128 and _counted(a)
                       for i, a in parts)
            or money_total(a for _, a in parts) > amount_minor):
        return None
    return parts


def _share_key(reference: str, part: str) -> str:
    """The unmatched payment holding the *part* of the split payment *reference* that
    could not be recorded on its invoice: a Stripe invoice id, or "balance" for what
    Stripe left on the customer's balance."""
    return f"{reference}:{part}"


def _parts_of(receipt: str):
    """The clause matching every unmatched payment of the provider payment *receipt*: the
    whole payment and each share of it (_share_key)."""
    return (UnmatchedPayment.reference == receipt) | UnmatchedPayment.reference.startswith(
        _share_key(receipt, ""), autoescape=True)


def receipt_of(key: str) -> str:
    """The provider payment the unmatched payment *key* belongs to: the key itself, or
    the payment its share key (_share_key) splits. Stripe ids hold no colon."""
    return key.split(":", 1)[0]


def refundable(payment: dict, currency: str) -> Decimal:
    """What is left of a payment entry to give back. The tax the payer withheld from it
    (``withheld``: part of its ``amount`` that went to the tax authority) never came through
    the bank, so it is never given back."""
    withheld = money_total(round_money(w.get("amount") or 0, currency) for w in payment.get("withheld") or [])
    return (round_money(payment.get("amount") or 0, currency) - withheld
            - round_money(payment.get("refunded") or 0, currency))


def stripe_refund_key(refund_id: str, cycle: int, transition: str) -> str:
    """The ledger name of one change to a Stripe refund, in the *cycle* Stripe put
    the refund through: the key of the document's refund event and the source key of
    the journal entry it posts (``refund_postings`` reads them back)."""
    return f"stripe-refund:{refund_id}:{cycle}:{transition}"


def _landed_refund_id(refund_id: str, landing: int) -> str:
    """The refund id Stripe's refund *refund_id* is booked under on the *landing*-th payment
    entry its delivery books it on: a Stripe move that takes the refund back off the share
    under it (record_stripe_refund "moved") ends a landing, so each booking, take-back and
    booking again of one refund cycle has a ledger name of its own."""
    return f"{refund_id}:moved:{landing}" if landing else refund_id


async def stripe_refund_landing(session, company_id, refund_id: str, cycle: int) -> str:
    """The refund id (_landed_refund_id) a change Stripe's delivery makes to the refund
    *refund_id* in *cycle* is booked under in *company_id* now: the first landing no Stripe
    move has taken back."""
    from celerp.events.engine import find_event_by_idempotency
    for landing in itertools.count():
        landed = _landed_refund_id(refund_id, landing)
        if await find_event_by_idempotency(session, company_id, stripe_refund_key(landed, cycle, "moved")) is None:
            return landed


def records_receipt(payment: dict, receipt: str | None) -> bool:
    """Whether the payment entry *payment* records part of the provider receipt *receipt*
    (its PaymentIntent or charge id): an online payment entry carrying that id. A payment's
    identity is its provider's id, never the free text a manual payment's reference holds."""
    return bool(receipt) and payment.get("method") == STRIPE and payment.get("reference") == receipt


def allocation_of(payment: dict) -> str | None:
    """The part of its online payment a payment entry on a document records: a share of
    a split payment, or an unmatched payment a person recorded, under its key
    (``allocation``), otherwise the whole payment, its reference. None for an entry of any
    other method: its free-text reference is never part of an online payment."""
    if payment.get("method") != STRIPE:
        return None
    return payment.get("allocation") or payment.get("reference")


# Stripe's name in Celerp: the connector, the payment method, the ledger source and the
# platform of a reconciled mark.
STRIPE = "stripe"
# The field of a Stripe object giving when Stripe made it (epoch seconds).
CREATED_FIELD = "created"
# Statuses of a payment entry on a document that no longer counts.
DELETED = "deleted"
VOIDED = "voided"
# The reason an unmatched payment refusal gives when the refusal names none.
_REFUSED_REASON = "refused"


def holds_allocation(doc_state: dict, allocation: str | None) -> bool:
    """Whether the document holds the part *allocation* of an online payment
    (``allocation_of``): the same part is recorded once, while one payment's other
    shares may sit on the same document. A deleted payment does not hold it."""
    return bool(allocation) and any(
        p.get("method") == STRIPE and allocation_of(p) == allocation and p.get("status") != DELETED
        for p in doc_state.get("payments", []))


def _allocation_seq(payload: dict) -> int | None:
    """The order of the allocation a delivery was read from (allocation_seq), None when it
    names none (a relay before it) or an invalid one (_malformed_seq)."""
    seq = payload.get("allocation_seq")
    return seq if _counted(seq) or (type(seq) is int and seq == 0) else None


def _malformed_seq(payload: dict) -> bool:
    """Whether the delivery *payload* names an allocation_seq that is no order: refused, never
    taken for a delivery from a relay before allocation_seq."""
    return payload.get("allocation_seq") is not None and _allocation_seq(payload) is None


async def _admit_allocation(session, receipt: str, payload: dict) -> bool:
    """Whether the delivery *payload* of the provider payment *receipt* carries an
    allocation no older than the newest one applied, by the order the relay read them from
    Stripe (allocation_seq); taken under the company in every payment delivery's transaction
    that allocates, it locks the payment's order until the transaction ends and records this
    one as the newest. An
    older delivery, sent again after its lease ran out or retried, is False: the newer
    allocation already holds, so it changes nothing and is acknowledged. The same delivery
    again, or a newer one (a return to an earlier allocation is a newer delivery), is True.
    A delivery with no order (a relay version before it) is True and records none while no
    delivery with one was applied, False after (it never overwrites an ordered allocation),
    and one with a malformed order is False. Either way it takes the payment's row
    (_receipt_lifecycle), so every allocating transaction locks it first."""
    seq = _allocation_seq(payload)
    row = await _receipt_lifecycle(session, receipt, lock=True)
    if _malformed_seq(payload):
        return False
    if seq is None:
        return row.seq is None
    if row.seq is not None and row.seq > seq:
        return False
    row.seq = seq
    return True


async def _receipt_lifecycle(session, receipt: str, *, lock: bool) -> ReceiptAllocation:
    """The row keeping what follows on the provider payment *receipt* as a whole (its
    release, the disputes no invoice holds), written when absent. *lock* takes it, after the
    company and before the payment's unmatched payments, as _admit_allocation does; a caller
    past those locks passes False: the company it holds already orders every writer."""
    from sqlalchemy.dialects.postgresql import insert
    await session.execute(insert(ReceiptAllocation).values(reference=receipt).on_conflict_do_nothing())
    query = select(ReceiptAllocation).where(ReceiptAllocation.reference == receipt)
    return await session.scalar((query.with_for_update() if lock else query).execution_options(
        populate_existing=True))


async def _keep_release(session, receipt: str, released_at: datetime, *, lock: bool = True) -> None:
    """Keep on the provider payment *receipt* that Stripe released it at *released_at* (the
    earliest release reported stays): every part of it written from then on, wherever an
    allocation puts it, is released with it (_allocate)."""
    row = await _receipt_lifecycle(session, receipt, lock=lock)
    row.released_at = min(filter(None, [row.released_at, released_at]))


async def _receipt_released(session, home: uuid.UUID | None, receipt: str, rows: dict) -> datetime | None:
    """When Stripe released the provider payment *receipt*, None while it is linked: kept on
    the payment (_keep_release), or carried by a part of it, an unmatched payment of it
    (*rows*) or a payment entry on a document of *home*; the earliest."""
    kept = await session.scalar(select(ReceiptAllocation.released_at).where(ReceiptAllocation.reference == receipt))
    return min(filter(None, [kept, *(r.released_at for r in rows.values()), *(
        _instant(p.get("stripe_released_at")) for _, p in await _receipt_entries(session, home, receipt)
        if p.get("status") == "active")]), default=None)


async def _lock_receipt(session, receipt: str) -> dict:
    """Lock every unmatched payment of the provider payment *receipt* (the whole payment
    and each share of it), in key order, after its company (_lock_company_of): the rows
    _allocate makes match the payment's current allocation."""
    return {r.reference: r for r in (await session.execute(select(
        UnmatchedPayment.reference, UnmatchedPayment.amount_minor, UnmatchedPayment.released_at,
        UnmatchedPayment.recorded_company, UnmatchedPayment.recorded_document).where(
            _parts_of(receipt))
        .order_by(UnmatchedPayment.reference).with_for_update())).all()}


class ReceiptUnconserved(Exception):
    """The postings and unmatched payments of a provider payment would not add up to the
    amount it received: nothing is committed, so Cloud delivers it again."""


async def _receipt_entries(session, home: uuid.UUID | None, receipt: str) -> list[tuple[str, dict]]:
    """Every (document, payment entry) of the provider payment *receipt* on the documents of
    the company *home*, in document order: the one reader of where a company holds it."""
    if home is None:
        return []
    from celerp.models.ledger import PAYMENT_REFERENCE, LedgerEntry, ledger_field
    from celerp.models.projections import Projection
    entries = []
    for doc_id in (await session.execute(select(LedgerEntry.entity_id).distinct().where(
            LedgerEntry.company_id == home, LedgerEntry.event_type == "doc.payment.received",
            ledger_field(PAYMENT_REFERENCE) == receipt).order_by(LedgerEntry.entity_id))).scalars():
        row = await session.get(Projection, (home, doc_id))
        entries += [(doc_id, p) for p in ((row.state or {}) if row is not None else {}).get("payments") or []
                    if records_receipt(p, receipt)]
    return entries


async def _posted_parts(session, home: uuid.UUID | None, receipt: str, recorded: set[str]) -> dict[str, int]:
    """What the provider payment *receipt* holds on the documents of the company *home*
    that received it, by part (allocation_of), in Stripe's minor units: every payment
    entry of it not deleted (holds_allocation), less the parts a person recorded from the
    unmatched payments (*recorded*), which their unmatched payment counts."""
    parts: dict[str, int] = {}
    for _, p in await _receipt_entries(session, home, receipt):
        key = allocation_of(p)
        if p.get("status") != DELETED and key not in recorded:
            parts[key] = parts.get(key, 0) + to_stripe_amount(p["amount"], p.get(CURRENCY) or "USD")
    return parts


@dataclass(frozen=True)
class Holding:
    """Where one part of a provider payment is now, under its allocation *key* (the whole
    payment, or a share, _share_key): on the invoice *document* of *company*, or kept among
    the unmatched payments (both None). *origin* is the company and invoice Stripe delivered
    it for when a person recorded it on another invoice, where its kept refunds wait."""
    key: str
    company: uuid.UUID | None
    document: str | None
    origin: tuple[str, str] | None


async def receipt_holdings(session, receipt: str, home: uuid.UUID | None) -> dict[str, Holding]:
    """Every part of the provider payment *receipt* where it is now, by allocation key: each
    of its unmatched payments, kept or recorded by a person, and each part posted on an
    invoice of *home*, the company that received it. Every later delivery of the payment
    (release, dispute) finds the parts it follows here, never from the payment's reference
    or the allocation Stripe first sent."""
    out = {}
    for r in (await session.execute(select(UnmatchedPayment).where(
            _parts_of(receipt)))).scalars():
        out[r.reference] = (Holding(r.reference, uuid.UUID(r.recorded_company), r.recorded_document,
                                    (r.former_company, r.document or ""))
                            if r.recorded_company is not None else Holding(r.reference, None, None, None))
    for doc_id, p in await _receipt_entries(session, home, receipt):
        key = allocation_of(p)
        if key not in out and p.get("method") == STRIPE and p.get("status") == "active":
            out[key] = Holding(key, home, doc_id, None)
    return out


async def _held_by_receipt(session, home: uuid.UUID | None, receipt: str, rows: dict) -> int:
    """What the provider payment *receipt* holds now: its postings on the documents of
    *home* and every unmatched payment of it, kept or recorded by a person (*rows*)."""
    recorded = {k for k, r in rows.items() if r.recorded_company is not None}
    posted = await _posted_parts(session, home, receipt, recorded)
    return int(money_total([*posted.values(), *(r.amount_minor for r in rows.values())]))


async def conserve_receipt(session, home: uuid.UUID | None, receipt: str, amount_minor: int) -> None:
    """Raise ReceiptUnconserved unless what the provider payment *receipt* holds, posted
    and unmatched (_held_by_receipt), is the *amount_minor* it received. Every writer of
    its postings or unmatched payments calls it, under its lock (_lock_receipt), before it
    commits."""
    held = await _held_by_receipt(session, home, receipt, await _lock_receipt(session, receipt))
    if held != amount_minor:
        raise ReceiptUnconserved(f"Online payment {receipt} would hold {held} of the {amount_minor} received")


async def _allocate(session, rows: dict, receipt: str, former_company: str, amount_minor: int, currency: str,
                    paid_at: datetime | None, *, home: uuid.UUID | None, posting: list[tuple[str, int, str | None]],
                    kept: list[tuple[str, int, str | None]], rest: tuple[str, str | None],
                    leaving: frozenset[str] = frozenset(),
                    ) -> tuple[set[str], list[tuple[str, int, str | None]]]:
    """Allocate what the provider payment *receipt* received (*amount_minor*; its unmatched
    payments *rows*, locked by _lock_receipt) over its current allocation, against what it
    already holds: each part a person recorded on an invoice stays theirs, and each part
    already posted on a document of the company *home* stays at what it posted, except the
    parts *leaving* names, which the caller takes off their invoice. Of what is
    left, in order: each (key, amount, invoice) of *posting* this delivery may record on
    its invoice, each *kept* (key, amount, invoice) part, then the rest under *rest* (key,
    invoice), or under the first of key:2, key:3... no person recorded when one recorded
    the key. A part the allocation names for more than is left gets what is left, kept
    unmatched (a *posting* one too); one with nothing left gets nothing. Returns the keys
    of *posting* the caller records, the unmatched parts written, and when Stripe released
    the payment (_receipt_released), None while it is linked: every part written carries it.

    Every delivery of a payment allocates here, so what is posted plus what is unmatched
    equals the amount received at every step: a share already posted is never posted
    again; a share Stripe detached from its invoice or changed is taken off it and
    allocated anew (_receive_split), with what followed on it; a part
    whose invoice does not exist is kept, never only acknowledged; a part the allocation
    no longer names is taken off. More already held than received raises
    ReceiptUnconserved."""
    from sqlalchemy.dialects.postgresql import insert
    recorded = {k for k, r in rows.items() if r.recorded_company is not None}
    posted = {k: a for k, a in (await _posted_parts(session, home, receipt, recorded)).items() if k not in leaving}
    left = int(money_total([amount_minor, *(-a for a in posted.values()), *(-rows[k].amount_minor for k in recorded)]))
    if left < 0:
        raise ReceiptUnconserved(f"Online payment {receipt} holds {-left} more than the {amount_minor} received")
    allowed: set[str] = set()
    short = []
    for key, amount, document in posting:
        if key in posted or key in recorded:
            continue
        if amount > left:
            short.append((key, amount, document))
            continue
        allowed.add(key)
        left -= amount
    rest_key = next(k for k in itertools.chain([rest[0]], (f"{rest[0]}:{n}" for n in itertools.count(2)))
                    if k not in recorded)
    parts = []
    for key, amount, document in short + kept + [(rest_key, amount_minor, rest[1])]:
        if key in recorded or key in posted or key in allowed or left <= 0:
            continue
        parts.append((key, min(amount, left), document))
        left -= parts[-1][1]
    written = {k for k, _, _ in parts}
    # Stripe's release is the payment's, not a part's: read before any part goes, kept on the
    # payment and put on every part written here, so no allocation leaves a part without it.
    released = await _receipt_released(session, home, receipt, rows)
    if released is not None:
        await _keep_release(session, receipt, released, lock=False)
    if drop := [k for k in rows if k not in recorded and k not in written]:
        await session.execute(delete(UnmatchedPayment).where(UnmatchedPayment.reference.in_(drop)))
    # Kept before Stripe reported when it settled: a later delivery that names it dates it,
    # replacing a day a person set (set_unmatched_paid_date), so a person can record it on an
    # invoice (record_unmatched_payment). A time Stripe already reported is kept.
    dated = {} if paid_at is None else {
        "paid_at": case((UnmatchedPayment.paid_at_set_by.is_not(None), paid_at),
                        else_=func.coalesce(UnmatchedPayment.paid_at, paid_at)),
        "paid_at_set_by": None}
    for key, amount, document in sorted(parts):
        await session.execute(insert(UnmatchedPayment).values(
            reference=key, amount_minor=amount, currency=currency, former_company=former_company,
            document=document, paid_at=paid_at, released_at=released).on_conflict_do_update(
                index_elements=[UnmatchedPayment.reference],
                set_=dict(amount_minor=amount, currency=currency, document=document,
                          released_at=func.coalesce(UnmatchedPayment.released_at, released), **dated)))
    return allowed, sorted(parts), released


async def _receive_split(payload: dict, cid: uuid.UUID | None, reference: str, parts: list[tuple[str, int]],
                         amount_minor: int, currency: str, paid_at: datetime | None, managed: bool) -> bool:
    """Record a payment Stripe split over several invoices (and the customer's balance):
    each share on the imported invoice it pays, under the payment's reference, once per
    share (``record_stripe_payment`` with the share's key as its allocation), with the
    refunds kept for that invoice applied after it, and Stripe's release of the payment, held by any
    part of it, recorded on it and on every part kept unmatched in the same transaction (_apply_release). A share whose invoice is not
    imported, a share its invoice refuses, and what Stripe left on the customer's
    balance are kept among the unmatched payments under their own key (_share_key) for
    a person to record (_allocate); the whole payment, less what a person recorded,
    when its company is gone. A share kept for an invoice not imported yet is recorded
    on it, and leaves the unmatched payments, when the relay delivers the payment again
    once that invoice is adopted. A share a person recorded on an invoice stays there. A
    share posted on an invoice that Stripe's allocation no longer gives that amount (Stripe
    detached it, or attached it again for another amount) is taken off the invoice, which
    owes it again (record_stripe_detach, _take_off_leaving), and allocated anew, whatever
    followed on it: its disputes go to the part that holds the payment now, or stay on the
    payment (_settle_leaving), and the refunds on it go back to the kept refunds first
    (_take_back_refunds), each applied again where the new allocation still takes it
    (_follow_taken_back), so the books end
    where they end had the move arrived first. An invoice that refuses to let the share go
    for a reason a person can clear (a period lock over the day) keeps the allocation as it
    was, the company is told (_notify_share_not_moved), and False sends the delivery round
    again; True otherwise.

    Locks follow every payment writer's order (company, the payment's row, unmatched
    payments, kept refunds, documents), so the unmatched rows are written before any document is locked: a share
    its invoice refuses rolls the attempt back and the next attempt keeps it unmatched."""
    from fastapi import HTTPException
    from celerp.models.projections import Projection
    from celerp_docs.doc_service import stripe_invoice_doc
    from celerp_docs.routes_payments import record_stripe_payment
    former = str(payload["company_id"])
    refused: set[str] = set()
    while True:
        async with _own_session() as session:
            live = bool(cid) and await _lock_company_of(session, cid)
            if not await _admit_allocation(session, reference, payload):
                return True
            rows = await _lock_receipt(session, reference)
            if not live:
                await _allocate(session, rows, reference, former, amount_minor, currency, paid_at,
                                home=None, posting=[], kept=[], rest=(reference, None))
                await conserve_receipt(session, None, reference, amount_minor)
                await session.commit()
                return True
            moved = {k for k, r in rows.items() if r.recorded_company is not None}
            docs = {i: stripe_invoice_doc(i) for i, _ in parts}
            imported = {i for i, d in docs.items()
                        if (row := await session.get(Projection, (cid, d))) is not None and row.entity_type == "doc"}
            open_parts = [(i, a) for i, a in parts if _share_key(reference, i) not in moved]
            todo = [(i, a) for i, a in open_parts if i in imported and i not in refused]
            kept = [(_share_key(reference, i), a, docs[i]) for i, a in open_parts if (i, a) not in todo]
            leaving = await _detached_shares(session, cid, reference, dict(parts), moved)
            allowed, written, released = await _allocate(
                session, rows, reference, former, amount_minor, currency, paid_at, home=cid,
                posting=[(_share_key(reference, i), a, docs[i]) for i, a in todo], kept=kept,
                rest=(_share_key(reference, "balance"), None), leaving=frozenset(leaving))
            # A share already posted on its invoice is found, not written: what a newer allocation
            # routes to it (the refunds kept for it) follows it all the same.
            found = [i for i, _ in todo if _share_key(reference, i) not in allowed]
            todo = [(i, a) for i, a in todo if _share_key(reference, i) in allowed]
            for key, amount, document in written:
                await _notify_unmatched(session, cid, document or key, key, dispute_amount(amount, currency))
            await _lock_kept_refunds(session, reference)
            off = await _take_off_leaving(session, cid, reference, leaving,
                                          {docs[i] for i, _ in todo} | {docs[i] for i in found})
            if off is None:
                return False
            for invoice_id in found:
                key = _share_key(reference, invoice_id)
                if holds_allocation(off.docrows[docs[invoice_id]].state, key):
                    await _follow_holding(session, cid, docs[invoice_id], key, released)
            for invoice_id, share in todo:
                doc_id = docs[invoice_id]
                try:
                    async with session.begin_nested():
                        await record_stripe_payment(
                            session, cid, doc_id, dict(off.docrows[doc_id].state), reference=reference,
                            amount_minor=share, currency=currency, paid_at=paid_at,
                            context=payload.get("context"), managed=managed,
                            allocation=_share_key(reference, invoice_id))
                except HTTPException as exc:
                    if exc.status_code >= 500 or isinstance(exc, ModuleRefused):
                        raise
                    log.error("Invoice %s refused its share of online payment %s: %s", doc_id, reference, exc.detail)
                    refused.add(invoice_id)
                    break
                # The share follows on under its own key: the payment's release, and the refunds
                # kept for its invoice.
                await _follow_holding(session, cid, doc_id, _share_key(reference, invoice_id), released)
            else:
                await _settle_leaving(session, cid, reference, parts, None, off)
                await conserve_receipt(session, cid, reference, amount_minor)
                await session.commit()
                return True
            await session.rollback()


@dataclass
class _TakenOff:
    """What _take_off_leaving took off with the parts Stripe's allocation no longer gives
    their invoice: the locked documents, and by part, the refunds and the disputes on it."""
    docrows: dict
    leaving: dict[str, str]
    taken: dict[str, list]
    disputes: dict[str, list[tuple[str, dict]]]
    names: dict[str, str]


async def _take_off_leaving(session, cid: uuid.UUID, reference: str, leaving: dict[str, str],
                            also: set[str]) -> _TakenOff | None:
    """Take each part of the provider payment *reference* that Stripe's allocation no longer
    gives its invoice (*leaving*, by allocation key, the document holding it:
    _detached_shares) off that invoice, which owes it again (record_stripe_detach), whatever
    followed on it: its refunds go back to the kept refunds first (_take_back_refunds) and
    its disputes come off with it (_take_off_disputes), for _settle_leaving to put where the
    new allocation puts them. Locks the documents *leaving* names and *also* after the kept
    refunds, in every payment writer's order. An invoice that refuses to let the part go for
    a reason a person can clear (a period lock over the day) keeps the allocation as it was:
    the attempt is rolled back, the company is told (_notify_share_not_moved), and None sends
    the delivery round again."""
    from fastapi import HTTPException
    from celerp.models.projections import Projection
    from celerp.services.company_lock import lock_projections
    from celerp_docs.routes_payments import _doc_ref, record_stripe_detach
    taken = {key: await _refunds_on_share(session, cid, await session.get(Projection, (cid, doc_id)), key)
             for key, doc_id in sorted(leaving.items())}
    docrows = await lock_projections(session, cid, also | set(leaving.values()))
    names = {d: _doc_ref(docrows[d].state) or d for d in set(leaving.values())}
    disputes = {}
    for key, doc_id in sorted(leaving.items()):
        # What followed on the part goes first, as it would had the move arrived first.
        try:
            await _take_back_refunds(session, cid, docrows[doc_id], key, taken[key])
            disputes[key] = await _take_off_disputes(session, cid, docrows[doc_id], key)
            detached = await record_stripe_detach(session, cid, docrows[doc_id], key)
        except (HTTPException, UnmatchedRefused) as exc:
            if isinstance(exc, HTTPException) and (exc.status_code >= 500 or isinstance(exc, ModuleRefused)):
                raise
            log.error("Invoice %s refused taking off share %s Stripe moved: %s", doc_id, key, exc)
            await session.rollback()
            await _notify_share_not_moved(session, cid, doc_id, names[doc_id], reference, exc)
            await session.commit()
            return None
        if not detached:
            raise RuntimeError(f"Invoice {doc_id} still holds what followed on share {key}")
    return _TakenOff(docrows, leaving, taken, disputes, names)


async def _settle_leaving(session, cid: uuid.UUID, reference: str, parts: list[tuple[str, int]],
                          prefer: str | None, off: _TakenOff) -> None:
    """Once the new allocation of the provider payment *reference* is recorded, put what
    _take_off_leaving took off where it goes now: each part's disputes on the invoice that
    holds the payment for a dispute (_put_disputes), then the disputes the payment keeps
    (_place_receipt_disputes), then each taken-back refund where the allocation still takes
    it (_follow_taken_back), so the books end where they end had the move arrived first."""
    for key, moving in sorted(off.disputes.items()):
        if moving:
            await _put_disputes(session, cid, reference, prefer or off.leaving[key], off.leaving[key], parts, moving)
    await _place_receipt_disputes(session, cid, reference, prefer, parts)
    for key, refunds in sorted(off.taken.items()):
        await _follow_taken_back(session, cid, off.leaving[key], reference, refunds, off.names[off.leaving[key]])


async def _move_dispute(session, cid: uuid.UUID, row, payment: dict, dispute_id: str, dispute: dict | None,
                        came_from: str | None) -> None:
    """Record that the card dispute *dispute_id* leaves (*dispute* None) or arrives on (*dispute*,
    as recorded, from the invoice or the unmatched payment *came_from*) the payment entry
    *payment* of the locked invoice *row*, going with the share Stripe moved or with the
    unmatched payment a person recorded."""
    from celerp.events.engine import emit_event
    from celerp.events.schemas import DocPaymentDisputeMoved
    from celerp_docs.routes_payments import _company_owner_id
    await emit_event(
        session, company_id=cid, entity_id=row.entity_id, entity_type="doc", event_type="doc.payment.dispute_moved",
        data=DocPaymentDisputeMoved(payment_index=payment["index"], reference=payment["reference"],
                                    dispute_id=dispute_id, dispute=dispute, document=came_from).model_dump(),
        actor_id=await _company_owner_id(session, cid), location_id=None, source=STRIPE,
        idempotency_key=f"{dispute_step_key(dispute_id, 'moved')}:{row.entity_id}:{payment['index']}:"
                        f"{'in' if dispute is not None else 'out'}")


async def _take_off_disputes(session, cid: uuid.UUID, row, key: str) -> list[tuple[str, dict]]:
    """Take the card disputes recorded on the share *key* off the locked invoice *row* before
    Stripe's move takes the share off it (_receive_split), as recorded; _put_disputes then
    puts each on the invoice the new allocation gives it to. Their postings stay."""
    payment = next((p for p in (row.state or {}).get("payments", [])
                    if allocation_of(p) == key and p.get("method") == STRIPE and p.get("status") == "active"), None)
    moving = sorted(((payment or {}).get("disputes") or {}).items())
    for dispute_id, _dispute in moving:
        await _move_dispute(session, cid, row, payment, dispute_id, None, None)
    if moving:
        await session.refresh(row)
    return moving


async def _put_disputes(session, cid: uuid.UUID, reference: str, prefer: str | None, came_from: str,
                        parts: list[tuple[str, int]], moving: list[tuple[str, dict]]) -> None:
    """Put the card disputes *moving* of the split payment *reference*, taken off the part
    Stripe moved from the invoice *came_from* (_take_off_disputes), on the invoice that holds
    the payment for a dispute now (_dispute_places: *prefer* first while it still holds a
    share, then Stripe's allocation order), so its later steps go on where the move-first
    order records them. When no invoice holds a part, the payment keeps them
    (ReceiptAllocation.disputes) until one does (_place_receipt_disputes), whatever its
    allocation does meanwhile. Their postings stay where they were made."""
    from celerp.services.company_lock import lock_projections
    places = _dispute_places(cid, prefer, reference, parts, await receipt_holdings(session, reference, cid))
    held = _first_holding(places, await lock_projections(session, cid, {d for d, _ in places}))
    if held is not None:
        _holder, row, payment = held
        for dispute_id, dispute in moving:
            await _move_dispute(session, cid, row, payment, dispute_id, dispute, came_from)
        return
    kept = await _receipt_lifecycle(session, reference, lock=False)
    stored = dict(kept.disputes or {})
    for dispute_id, dispute in moving:
        pending = (stored.get(dispute_id) or {}).get("pending")  # kept steps stay, after it
        stored[dispute_id] = {**dispute, **({"pending": pending} if pending else {})}
    kept.disputes = stored


_STEP_FACTS = ("outcome", "amount_minor", CURRENCY, "occurred_at")


def _merge_dispute_step(pending: list[dict], step: dict, reference: str, dispute_id: str) -> list[dict]:
    """The steps *pending* a payment keeps of one card dispute, in order, with *step* merged
    in by its identity (its state, as dispute_step_key names it): added after them when
    absent. Present, the facts both were checked on must agree (outcome, amount, currency,
    when it happened, and the amount it was checked against where both carry one; a missing
    one is taken from the other), else Refused: neither is overwritten."""
    pending = [dict(p) for p in pending]
    same = next((p for p in pending if p["state"] == step["state"]), None)
    if same is None:
        return [*pending, dict(step)]
    limits = {same.get("limit_minor"), step.get("limit_minor")} - {None}
    if len(limits) > 1 or any(same.get(f) != step.get(f) for f in _STEP_FACTS):
        raise Refused("error.stripe_dispute_conflict", dispute=dispute_id, reference=reference,
                      state=step["state"])
    same["limit_minor"] = next(iter(limits), None)
    return pending


async def _keep_dispute_step(session, reference: str, dispute_id: str, step: dict, *, lock: bool) -> None:
    """Keep the step *step* of the card dispute *dispute_id* on the provider payment
    *reference* while no invoice of a company here holds the payment (it is not here yet,
    unmatched, or off its invoice, or its company is gone or was reset: keep_company_disputes):
    recorded, once per state (_merge_dispute_step), in the order kept, on the invoice that
    holds it next (_place_receipt_disputes), unless its posting is found there. Where the
    dispute stands reads as a payment entry's does."""
    row = await _receipt_lifecycle(session, reference, lock=lock)
    dispute = dict((row.disputes or {}).get(dispute_id) or {})
    pending = _merge_dispute_step(dispute.get("pending") or [], step, reference, dispute_id)
    decided = dispute.get("state") == "closed"
    dispute.update(pending=pending, state="closed" if decided else step["state"],
                   outcome=dispute.get("outcome") if decided else step["outcome"])
    row.disputes = {**(row.disputes or {}), dispute_id: dispute}


async def keep_company_disputes(session, company_id) -> None:
    """The company is being reset: every step of a card dispute it recorded on an online
    payment is kept on its payment (_keep_dispute_step) as Stripe reported it and as it was
    checked (the ledger's ``doc.payment.disputed`` entries, in the order they were made: state,
    outcome, amount, currency, when it happened, and the amount it was checked against), so the
    invoice that holds the payment next, in any company, records it again: the books that held
    its postings go with the company. Each such dispute is rebuilt from those steps, in ledger
    order, and the steps the payment already keeps of it, merged by identity
    (_merge_dispute_step: a conflict refuses the reset, nothing is overwritten); what it kept
    of the dispute as moved (its recorded steps, _put_disputes) goes with the postings. Other
    disputes of the payment stay as they are. A step recorded before the checked amount was
    kept takes the payment's kept one, else reads it from its payment entry when that held
    the whole payment, else keeps none and is checked again where it is recorded. Taken
    before its unmatched payments (unrecord_company), each payment's row in reference order."""
    from celerp.models.ledger import LedgerEntry
    from celerp.models.projections import Projection
    entries = (await session.execute(select(LedgerEntry.entity_id, LedgerEntry.data).where(
        LedgerEntry.company_id == company_id, LedgerEntry.event_type == EventType.DOC_PAYMENT_DISPUTED)
        .order_by(LedgerEntry.id))).all()
    kept: dict[str, dict[str, list[dict]]] = {}
    derived: dict[tuple[str, str, str], int] = {}
    for doc_id, data in entries:
        if "limit_minor" not in data:
            row = await session.get(Projection, (company_id, doc_id))
            payment = next((p for p in ((row.state or {}) if row is not None else {}).get("payments") or []
                            if p.get("index") == data["payment_index"]), None)
            if payment is not None and allocation_of(payment) == data["reference"]:
                with contextlib.suppress(Refused):  # an amount Stripe never charged keeps none
                    derived[data["reference"], data["dispute_id"], data["state"]] = to_stripe_amount(
                        payment.get("amount") or 0, data[CURRENCY])
        kept.setdefault(data["reference"], {}).setdefault(data["dispute_id"], []).append({
            "state": data["state"], "outcome": data.get("outcome"), "amount_minor": data["amount_minor"],
            CURRENCY: data[CURRENCY], "occurred_at": data.get("occurred_at"),
            "limit_minor": data.get("limit_minor")})
    for reference, disputes in sorted(kept.items()):
        row = await _receipt_lifecycle(session, reference, lock=True)
        stored = dict(row.disputes or {})
        for dispute_id, steps in sorted(disputes.items()):
            pending: list[dict] = []
            for step in [*steps, *((stored.get(dispute_id) or {}).get("pending") or [])]:
                pending = _merge_dispute_step(pending, step, reference, dispute_id)
            for step in pending:
                if step.get("limit_minor") is None:
                    step["limit_minor"] = derived.get((reference, dispute_id, step["state"]))
            standing = next((s for s in pending if s["state"] == "closed"), pending[-1])
            stored[dispute_id] = {"pending": pending, "state": standing["state"],
                                  "outcome": standing.get("outcome")}
        row.disputes = stored


async def _place_receipt_disputes(session, cid: uuid.UUID, reference: str, prefer: str | None,
                                  parts: list[tuple[str, int]], only: set[str] | None = None) -> None:
    """Put the card disputes the provider payment *reference* keeps (ReceiptAllocation.disputes;
    those of *only* when given) on the invoice of *cid* that holds it for a dispute now
    (_dispute_places, *prefer* first): one taken off a share goes on as recorded
    (_move_dispute), and each step kept while no invoice held the payment is recorded there
    (_record_dispute_step), unless its posting survives (_dispute_posting): then it is not
    posted again, and when the company whose books hold it still holds the payment, the rest
    of the dispute is posted there, after it (place_kept_disputes). Nothing changes while no
    invoice holds a part. The caller holds the company and the payment's order."""
    from celerp.services.company_lock import lock_projections
    kept = await session.scalar(select(ReceiptAllocation).where(ReceiptAllocation.reference == reference)
                                .execution_options(populate_existing=True))
    if kept is None or not kept.disputes:
        return
    places = _dispute_places(cid, prefer, reference, parts, await receipt_holdings(session, reference, cid))
    held = _first_holding(places, await lock_projections(session, cid, {d for d, _ in places}))
    if held is None:
        return
    document, row, payment = held
    waiting: dict[str, dict] = {}
    for dispute_id, dispute in sorted(kept.disputes.items()):
        if only is not None and dispute_id not in only:
            waiting[dispute_id] = dispute
            continue
        if dispute.get("steps"):
            await _move_dispute(session, cid, row, payment, dispute_id,
                                {k: v for k, v in dispute.items() if k != "pending"}, reference)
        pending = list(dispute.get("pending") or [])
        while pending:
            step = pending[0]
            posted = await _dispute_posting(session, reference, dispute_id, [step["state"]])
            if posted is None:
                await session.refresh(row)
                payment = _first_holding([(document, allocation_of(payment))], {document: row})[2]
                if await _record_dispute_step(session, cid, row, payment, document, reference, dispute_id,
                                              step) is not None:
                    break  # this step and the ones after it stay kept, in order
            elif posted.company_id != cid and await _holds_receipt(session, posted.company_id, reference):
                break  # posted, with the rest, in the books that hold it: place_kept_disputes
            pending.pop(0)
        if pending:
            waiting[dispute_id] = {**{k: v for k, v in dispute.items() if k != "steps"}, "pending": pending}
    kept.disputes = waiting or None


async def _holds_receipt(session, company: uuid.UUID, receipt: str) -> bool:
    """Whether an invoice of *company* holds a part of the provider payment *receipt*."""
    return any(h.company == company and h.document for h in (await receipt_holdings(session, receipt, company)).values())


async def place_kept_disputes(receipt: str) -> None:
    """Post the steps the provider payment *receipt* keeps of each card dispute whose next
    step's posting survives in a company's books (a copy restored from a backup) where an
    invoice still holds the payment: there, after it (_place_receipt_disputes), one company
    per transaction, never two company locks, so no step waits on a further delivery. Run
    once the delivery or recording that kept them commits; nothing while none is kept."""
    async with _own_session() as session:
        kept = await session.scalar(select(ReceiptAllocation.disputes).where(ReceiptAllocation.reference == receipt))
        owners: dict[uuid.UUID, tuple[str, set[str]]] = {}
        for dispute_id, dispute in sorted((kept or {}).items()):
            pending = dispute.get("pending") or []
            posted = pending and await _dispute_posting(session, receipt, dispute_id, [pending[0]["state"]])
            if posted and posted.entity_type == "doc":
                disputes: set[str] = owners.setdefault(posted.company_id, (posted.entity_id, set()))[1]
                disputes.add(dispute_id)
    for company, (document, disputes) in sorted(owners.items(), key=lambda o: str(o[0])):
        async with _own_session() as session:
            try:
                await _home_uses_documents(session, (company, document))
            except ModuleRefused:
                continue  # Documents are off there: the steps stay kept
            if await _lock_company_of(session, company):
                await _receipt_lifecycle(session, receipt, lock=True)
                await _place_receipt_disputes(session, company, receipt, document, [], disputes)
                await session.commit()


async def _notify_share_not_moved(session, cid: uuid.UUID, doc_id: str, document: str, reference: str,
                                  exc: Exception) -> None:
    """Tell the company once that Stripe moved part of the online payment *reference* off
    the invoice *document*, which refused to let it go (*exc*, the invoice's own refusal: a
    period lock over the day), so the payment is held as it was until the move is
    delivered again once that is cleared."""
    from fastapi import HTTPException
    from celerp.notifications import service as notification_service
    detail = exc.detail if isinstance(exc, HTTPException) else (
        exc.detail or {"message_key": f"pay.unmatched_refused_{exc.reason}", "params": {}})
    if isinstance(detail, dict) and detail.get("message_key"):
        key, reason_params = detail["message_key"], detail.get("params") or {}
        message = detail.get("message") or t(key, "en", **reason_params)
        keyed = {"message": message, "message_key": key, "params": reason_params}
    else:
        message = keyed = str(detail)
    from celerp.services.posting_readiness import NOTICE_CATEGORY
    params = {"reference": reference, _NOTICE_DOCUMENT: document, "reason": message}
    await notification_service.notify_once(
        session, cid, NOTICE_CATEGORY, t("notice.payment_share_not_moved.title", "en", **params),
        t("notice.payment_share_not_moved.body", "en", **params), action_url=f"/docs/{doc_id}",
        i18n={"title": "notice.payment_share_not_moved.title", "body": "notice.payment_share_not_moved.body",
              "params": {**params, "reason": keyed}})


async def _notify_unmatched(session, cid: uuid.UUID, document: str, reference: str, amount: str) -> None:
    """Tell the company once that an online payment it was sent is kept among the unmatched
    payments, so a person records it on an invoice."""
    from celerp.notifications import service as notification_service
    params = {"reference": reference, "amount": amount, _NOTICE_DOCUMENT: document}
    await notification_service.notify_once(
        session, cid, "accounting", t("notice.payment_unmatched.title", "en", **params),
        t("notice.payment_unmatched.body", "en", **params), action_url="/settings/payments",
        i18n={"title": "notice.payment_unmatched.title", "body": "notice.payment_unmatched.body", "params": params})


@_on_invoices
async def receive_fees(payload: dict) -> bool:
    """Record actual online-fee transactions on the books holding their gross receipt, and
    a fee already posted on the books that posted it (posting_home), wherever the payment's
    parts are recorded since.

    A fee delivered before its payment is left pending, not silently lost. A fee that can
    never be recorded is acknowledged: with a notice to record it by hand when its
    document or payment was deleted, its payment is among the unmatched payments, or the
    payment's recorded books cannot take it, and silently when its company no longer
    exists (nobody is left to tell). The notice is the ask auto_je.ask_about_fee records: a
    fee the Stripe balance sync already posted is in the books, and a fee its listing already
    asked the person to record is theirs from there, so either is acknowledged silently; a
    told fee the sync, whenever it judges the transaction, names as the notice's and never
    posts.
    """
    from celerp.models.projections import Projection
    from celerp.services import auto_je

    named = _delivered_for(payload)
    if named is None:
        return False
    origin, doc_id, reference = named
    fees = payload.get("fees")
    if not _company(origin) or not isinstance(fees, dict) or fees.get("version") != 1:
        return False
    tx = fees.get("transaction_id")
    currency = fees.get("currency")
    names = ("processor_minor", "platform_minor", "other_minor", "total_minor")
    if (not isinstance(tx, str) or not 1 <= len(tx) <= 128
            or not tx.isascii() or not all(c.isalnum() or c in "_-" for c in tx)
            or not isinstance(currency, str) or len(currency) != 3
            or not currency.isascii() or not currency.isalpha()
            or any(type(fees.get(key)) is not int or abs(fees[key]) > 10**14 for key in names)
            or money_total(fees[key] for key in names[:3]) != fees["total_minor"]):
        return False
    try:
        when = datetime.fromisoformat(str(payload.get("occurred_at")))
    except (ValueError, TypeError):
        return False
    if when.utcoffset() is None:
        return False
    home = None
    async with _own_session() as session:
        home = await posting_home(session, reference, _company(origin), [auto_je.online_fees_key(tx)])
        if home is not None:
            await _home_uses_documents(session, home)
        cid, target_doc = home if home is not None else (_company(origin), doc_id)
        if not await _lock_company_of(session, cid):
            return True
        row = (await session.execute(select(Projection).where(
            Projection.company_id == cid,
            Projection.entity_id == target_doc,
            Projection.entity_type == "doc",
        ).with_for_update())).scalar_one_or_none()
        state = (row.state or {}) if row is not None else {}
        entries = [p for p in state.get("payments", []) if records_receipt(p, reference)]
        payment = next((p for p in entries if p.get("status") != "deleted"), None)
        # No invoice named (adopted without one) reads like an invoice not holding it yet.
        named_unheld = (row is not None or not target_doc) and not entries
        if named_unheld and await session.scalar(select(UnmatchedPayment.reference).where(
                _parts_of(reference)).limit(1)) is None:
            return False
        books = (payment or {}).get("books") or {}
        settled_currency = str((payment or {}).get("currency") or state.get("currency") or "").lower()
        base_currency = str(books.get("base_currency") or "").lower()
        document = state.get("ref_id") or state.get("doc_number") or target_doc or reference
        if not entries:
            problem = "unmatched" if named_unheld else "deleted"
        elif payment is None:
            problem = "deleted"
        elif currency.lower() not in (settled_currency, base_currency):
            problem = "currency"
        elif not (isinstance(books, dict) and books.get("base_currency")
                  and payment.get("bank_account") and payment.get("conversion_rate")):
            problem = "books"
        else:
            from celerp.services.account_roles import PostingRoleError
            from celerp.services.journal_accounts import ReconciledHistoryChanged
            from celerp_docs.routes_payments import _company_owner_id
            actor = await _company_owner_id(session, cid)
            try:
                account = await auto_je.create_for_online_fees(
                    session, company_id=cid, user_id=actor, doc_id=target_doc,
                    reference=reference, payment=payment, fees=fees,
                    occurred_at=when.astimezone(timezone.utc),
                )
            except PostingRoleError as exc:
                await session.rollback()
                roles = [p["params"]["role"] for p in exc.detail["params"]["problems"]]
                await _fee_not_recorded(cid, target_doc, document, fees, "account", roles)
                return False
            except ReconciledHistoryChanged:
                await session.rollback()
                await _fee_not_recorded(cid, target_doc, document, fees, "reconciled")
                return False
            except ValueError:
                await session.rollback()
                await _fee_not_recorded(cid, target_doc, document, fees, "conflict")
                raise
            if account is not None:
                await _fee_recorded(session, cid, target_doc, document, fees, account)
            await session.commit()
            return True
        if await auto_je.ask_about_fee(session, cid, tx, "notice") != "notice":
            return True
        await session.commit()
    told = await _fee_not_recorded(cid, target_doc if row is not None else None, document, fees, problem,
                                   reference=reference)
    return problem in _FEE_UNRECORDABLE and told


# Causes no later fix can reach: the document or payment is gone, or the payment's own
# recorded books (currency, bank account, rate) cannot take the fee.
_FEE_UNRECORDABLE = ("deleted", "unmatched", "currency", "books")


def _fee_amount(fees: dict) -> str:
    amount = abs(stripe_amount(fees["total_minor"], fees["currency"]))
    return f"{figure_text(amount)} {fees['currency'].upper()}"


async def _fee_recorded(session, cid, doc_id: str, document: str, fees: dict, account: str) -> None:
    """Tell the company a fee was booked on its behalf, once per provider transaction
    (the posting itself is idempotent, so this runs only when the fee was just posted)."""
    from celerp.notifications import service as notification_service
    from celerp.services.posting_readiness import account_names

    name = (await account_names(session, cid, [account])).get(account)
    key = "notice.online_fee_recorded" if fees["total_minor"] > 0 else "notice.online_fee_returned"
    await notification_service.create_keyed(
        session, cid, "accounting", key,
        {"amount": _fee_amount(fees), _NOTICE_DOCUMENT: document,
         "account": f"{account} {name}" if name else account},
        action_url=f"/docs/{doc_id}")


async def _fee_not_recorded(cid, doc_id: str | None, document: str, fees: dict, problem: str,
                            roles=(), reference: str = "") -> bool:
    """Tell the company, unmissably and once per fee and cause, that a fee Celerp Connect
    delivered could not be recorded and why; whether the notice was recorded. A fee whose
    cause is in _FEE_UNRECORDABLE is acknowledged once told (retrying cannot help, and
    *doc_id* is None when the document is gone); any other cause is not, so the fee is
    delivered again and recorded once the cause is fixed. A refused posting account also
    raises the standing posting-accounts notice (posting_readiness.notify_unmapped)."""
    from celerp.notifications import service as notification_service
    from celerp.services.posting_readiness import notify_unmapped

    reason = f"notice.online_fee_failed.{problem}"
    reason_params = {"reference": reference} if problem == "unmatched" else {}
    params = {"amount": _fee_amount(fees), _NOTICE_DOCUMENT: document, "transaction": fees["transaction_id"],
              "reason": t(reason, "en", **reason_params)}
    keyed = {**params, "reason": {"message": params["reason"], "message_key": reason, "params": reason_params}}
    try:
        async with _own_session() as session:
            await notification_service.notify_once(
                session, cid, "accounting",
                t("notice.online_fee_failed.title", "en", **params),
                t("notice.online_fee_failed.body", "en", **params),
                action_url=f"/docs/{doc_id}" if doc_id else None,
                i18n={"title": "notice.online_fee_failed.title", "body": "notice.online_fee_failed.body",
                      "params": keyed})
            if roles:
                await notify_unmapped(session, cid, roles)
            await session.commit()
    except Exception:
        log.exception("Could not record the notice for an unrecorded online fee")
        return False
    return True


async def tell_stripe_sync_parked(session, company_id) -> None:
    """A card payment page just opened for ``company_id`` on the installation's one Connect
    account. While another company syncs that account with the Stripe connector, its sync is
    parked from now on (relay_token.account_shared), so this company is told once per syncing
    company, unmissably, whose sync stopped and why. Written on the caller's ``session``, which
    already holds the company lock the page opened under, and committed; never raises: the page
    opens either way."""
    from celerp.models.company import Company
    from celerp.models.connector_config import ConnectorConfig
    from celerp.localization.notice import CATEGORY
    from celerp.notifications import service as notification_service

    try:
        held = (await session.scalars(select(ConnectorConfig.company_id).where(
            ConnectorConfig.connector == STRIPE, ConnectorConfig.company_id != str(company_id)))).all()
        ids = []
        for value in held:
            try:
                ids.append(uuid.UUID(value))
            except ValueError:
                pass
        names = (await session.scalars(select(Company.name).where(
            Company.id.in_(ids), Company.is_active.is_(True)).order_by(Company.name))).all() if ids else []
        if not names or not await _lock_company_of(session, company_id):
            return
        for name in names:
            await notification_service.notify_once(
                session, uuid.UUID(str(company_id)), CATEGORY,
                t("notice.stripe_sync_parked.title", "en", company=name),
                t("notice.stripe_sync_parked.body", "en", company=name),
                action_url="/settings/payments",
                i18n={"title": "notice.stripe_sync_parked.title", "body": "notice.stripe_sync_parked.body",
                      "params": dict(company=name)})
        await session.commit()
    except Exception:
        await session.rollback()
        log.exception("Could not record the notice that Stripe sync in another company is parked")


# The steps of a card dispute Celerp Connect delivers, in order, and the decisions a closed
# one carries.
DISPUTE_STATES = ("created", "funds_withdrawn", "funds_reinstated", "closed")
DISPUTE_OUTCOMES = ("won", "lost", "warning_closed")


def dispute_status_key(dispute: dict) -> str:
    """The message key saying where a dispute (its ``state`` and ``outcome``) stands."""
    state, outcome = dispute.get("state"), dispute.get("outcome")
    if state == "closed" and outcome in ("won", "lost"):
        return f"documents.dispute_{outcome}"
    return f"documents.dispute_{state}"


def dispute_amount(amount_minor: int, currency: str) -> str:
    return f"{figure_text(stripe_amount(amount_minor, currency))} {currency.upper()}"


# Why _record_dispute_step did not record a step: kept until an invoice holds the payment,
# or never recorded (the company is told).
_NO_HOLDER = ("document", "payment")
_NEVER_RECORDED = (CURRENCY, "amount")


@_on_invoices
@_then_place_kept_disputes
async def receive_dispute(payload: dict) -> bool:
    """Record a step of a customer's card dispute on the online payment it disputes
    (``record_stripe_dispute``), on the invoice holding the payment. Stripe disputes a
    payment it split over invoices whole: the step goes to the invoice holding the share
    the payment was delivered for, or the first invoice holding a share when that one is
    kept unmatched (_split_dispute_holder), checked against the whole amount the payment
    received; no invoice's balance changes. Once a step of the dispute is recorded, every
    later step goes to the company and invoice that recorded it (posting_home). True once
    recorded, or once kept on the payment (_keep_dispute_step) while no invoice here holds it
    (its payment is not here yet, is kept among the unmatched payments, or Stripe took it off;
    its invoice is gone or no longer holds it; or its company is gone), recorded, in the order
    Stripe reported its steps, on the invoice that holds the payment next, in any company
    (_place_receipt_disputes); the company is told of each kept step a person can place. Also
    True when it can never be: it names another currency or more than the payment received
    (the company is told of each step, and nothing is written). False for a delivery without
    its fields, or a posting account the company has not chosen (raised in Posting accounts),
    so Cloud delivers it again."""
    from celerp.models.projections import Projection
    from celerp.services.account_roles import PostingRoleError
    from celerp.services.posting_readiness import notify_unmapped

    named = _delivered_for(payload)
    if named is None:
        return False
    origin, doc_id, reference = named
    dispute_id, state, outcome, amount_minor, currency = (
        payload.get(k) for k in ("dispute_id", "state", "outcome", "amount_minor", CURRENCY))
    occurred_at = _instant(payload.get("occurred_at"))
    if (not _company(origin)
            or not isinstance(dispute_id, str) or not 1 <= len(dispute_id) <= 128 or not dispute_id.isascii()
            or not all(c.isalnum() or c in "_-" for c in dispute_id)
            or state not in DISPUTE_STATES or outcome not in (*DISPUTE_OUTCOMES, None)
            or (state == "closed") != (outcome is not None)
            or not _counted(amount_minor) or amount_minor > 10**14
            or not isinstance(currency, str) or len(currency) != 3 or not currency.isascii() or not currency.isalpha()
            or (payload.get("occurred_at") is not None and occurred_at is None)):
        return False
    parts = None
    if "shares" in payload:
        received = payload.get("amount_received")
        parts = _split_parts(payload.get("shares"), received) if _counted(received) else None
        if parts is None:
            return False
    step = {"state": state, "outcome": outcome, "amount_minor": amount_minor, CURRENCY: currency,
            "occurred_at": occurred_at.isoformat() if occurred_at else None,
            "limit_minor": payload["amount_received"] if parts is not None else None}
    async with _own_session() as session:
        home = await posting_home(session, reference, _company(origin),
                                  [dispute_step_key(dispute_id, s) for s in DISPUTE_STATES], EventType.DOC_PAYMENT_DISPUTED)
        if home is not None:
            await _home_uses_documents(session, home)
        cid, target_doc = home or (_company(origin), doc_id)
        if not await _lock_company_of(session, cid):
            # No company here to record it on: the payment keeps the step, recorded on the
            # invoice a person records the payment on, in any company.
            log.warning("Card dispute %s names a company that is not here", dispute_id)
            await _keep_dispute_step(session, reference, dispute_id, step, lock=True)
            await session.commit()
            return True
        # The payment's row before its unmatched payments and documents: a step no invoice
        # holds is kept there.
        kept = await _receipt_lifecycle(session, reference, lock=True)
        if parts is not None:
            # No invoice holding a share: its shares are not here yet, a part of it is kept
            # unmatched (a share its invoice refused, or what Stripe left on the balance), or
            # Stripe moved them off.
            target_doc, row, payment = (await _split_dispute_holder(session, cid, target_doc, reference, parts)
                                        or (target_doc, None, None))
            left = False
        else:
            row = (await session.execute(select(Projection).where(
                Projection.company_id == cid, Projection.entity_id == target_doc,
                Projection.entity_type == "doc").with_for_update())).scalar_one_or_none()
            entries = [p for p in ((row.state or {}) if row is not None else {}).get("payments", [])
                       if records_receipt(p, reference)]
            payment = next((p for p in entries if p.get("status") == "active"), None)
            # Its invoice is gone, or the payment is no longer on it; else, with no entry for
            # it, its payment is not here yet.
            left = payment is None and (row is None and bool(target_doc) or bool(entries))
        try:
            # An earlier step of it is kept: this one goes after it, in order.
            after_kept = bool(((kept.disputes or {}).get(dispute_id) or {}).get("pending"))
            if after_kept or await _record_dispute_step(session, cid, row, payment, target_doc, reference,
                                                        dispute_id, step) in _NO_HOLDER:
                # Kept on the payment until an invoice holds it, a person recording it or
                # Stripe giving it to one (_place_receipt_disputes): no journal entry until
                # then. The company is told of each step while a person can place it.
                await _keep_dispute_step(session, reference, dispute_id, step, lock=False)
                if after_kept and payment is not None:
                    await _place_receipt_disputes(session, cid, reference, target_doc, parts or [])
                elif await _kept_unmatched(session, reference):
                    await _tell_dispute(session, cid, row, target_doc, reference, dispute_id, step, "unmatched")
                elif left:
                    await _tell_dispute(session, cid, row, target_doc, reference, dispute_id, step, "waiting")
        except PostingRoleError as exc:
            await session.rollback()
            await notify_unmapped(session, cid, [p["params"]["role"] for p in exc.detail["params"]["problems"]])
            await session.commit()
            return False
        await session.commit()
    return True


async def _record_dispute_step(session, cid: uuid.UUID, row, payment: dict | None, target_doc: str | None,
                               reference: str, dispute_id: str, step: dict) -> str | None:
    """Record the step *step* of the card dispute *dispute_id* (as receive_dispute reads it:
    state, outcome, amount_minor, currency, occurred_at, and limit_minor, the amount it is
    checked against: what the payment received, as Stripe reported it) on the online *payment*
    of the locked invoice *row* (``record_stripe_dispute``, with the amount it was checked
    against, so a reset keeps it: keep_company_disputes). None once recorded (or recorded
    before); else why it is not: "document" or "payment" when the invoice is gone or does not
    hold the payment (the caller keeps the step), "currency" or "amount" when the step names
    another currency or more than the payment (the company is told, nothing is written). The
    caller commits."""
    from celerp_docs.routes_payments import record_stripe_dispute
    currency, amount_minor = step[CURRENCY], step["amount_minor"]
    state_of = (row.state or {}) if row is not None else {}
    problem = ("document" if row is None else "payment" if payment is None
               else "currency" if currency.upper() != str(payment.get(CURRENCY) or state_of.get(CURRENCY)
                                                          or "").upper()
               else None)
    limit_minor = step.get("limit_minor")
    if problem is None and limit_minor is None:
        try:
            limit_minor = to_stripe_amount(payment.get("amount") or 0, currency)
        except Refused:
            problem = "amount"
    if problem is None and amount_minor > limit_minor:
        problem = "amount"
    if problem in _NEVER_RECORDED:
        await _tell_dispute(session, cid, row, target_doc, reference, dispute_id, step, problem)
    if problem is not None:
        return problem
    occurred_at = _instant(step.get("occurred_at"))
    await record_stripe_dispute(
        session, cid, row, payment, dispute_id=dispute_id, state=step["state"], outcome=step["outcome"],
        amount_minor=amount_minor, currency=currency, limit_minor=limit_minor,
        occurred_at=occurred_at.astimezone(timezone.utc) if occurred_at else None)
    return None


async def _tell_dispute(session, cid: uuid.UUID, row, target_doc: str | None, reference: str, dispute_id: str,
                        step: dict, problem: str) -> None:
    """Tell the company, once per step, that the step *step* of the card dispute *dispute_id*
    was not recorded: kept until the payment it disputes is on an invoice (*problem*
    "unmatched": a person records it from the unmatched payments; "waiting": its invoice is
    gone or no longer holds it), or never recorded, for *problem* (currency, amount)."""
    from celerp.notifications import service as notification_service
    state_of = (row.state or {}) if row is not None else {}
    document = state_of.get("ref_id") or state_of.get("doc_number") or target_doc or reference
    log.warning("Card dispute %s on %s not recorded: %s", dispute_id, document, problem)
    # The step is in the notice, so each step of a dispute that cannot be recorded is told.
    status = dispute_status_key({"state": step["state"], "outcome": step["outcome"]})
    params = {_NOTICE_DOCUMENT: document, "reference": reference, "dispute": dispute_id,
              "amount": dispute_amount(step["amount_minor"], step[CURRENCY]), "status": t(status, "en")}
    keyed = {**params, "status": {"message": params["status"], "message_key": status}}
    if problem == "unmatched":
        notice, action_url = "notice.payment_dispute_unmatched", "/settings/payments"
    elif problem == "waiting":
        notice, action_url = "notice.payment_dispute_waiting", None
    else:
        notice, action_url = "notice.payment_dispute_not_recorded", f"/docs/{target_doc}" if row is not None else None
        reason = f"notice.payment_dispute_not_recorded.{problem}"
        params["reason"] = t(reason, "en")
        keyed["reason"] = {"message": params["reason"], "message_key": reason}
    await notification_service.notify_once(
        session, cid, "accounting", t(f"{notice}.title", "en", **params), t(f"{notice}.body", "en", **params),
        action_url=action_url, i18n={"title": f"{notice}.title", "body": f"{notice}.body", "params": keyed})


async def _kept_unmatched(session, receipt: str) -> bool:
    """Whether a part of the provider payment *receipt* (the whole payment, a share of it,
    or what Stripe left on the customer's balance) is kept among the unmatched payments
    for a person to record. Read without a lock: a dispute reads it after locking its
    document."""
    return await session.scalar(select(UnmatchedPayment.reference).where(
        _parts_of(receipt), _WAITING).limit(1)) is not None


async def _split_dispute_holder(session, cid: uuid.UUID, doc_id: str, reference: str,
                                parts: list[tuple[str, int]]) -> tuple[str, "Projection", dict] | None:
    """The invoice a dispute of the split payment *reference* is recorded on, locked, with
    the share it holds: of the parts of the payment where they are now in *cid*
    (receipt_holdings), the invoice the payment was delivered for (*doc_id*) first, then
    each invoice in Stripe's allocation order, whether it holds its share as delivered or
    as a person recorded it from the unmatched payments (on the invoice they chose). None
    when no invoice holds an active share. Locks the payment's unmatched payments, then
    the documents, in every payment writer's order."""
    from celerp.services.company_lock import lock_projections
    await _lock_receipt(session, reference)
    places = _dispute_places(cid, doc_id, reference, parts, await receipt_holdings(session, reference, cid))
    return _first_holding(places, await lock_projections(session, cid, sorted({d for d, _ in places})))


def _dispute_places(cid: uuid.UUID, doc_id: str, reference: str, parts: list[tuple[str, int]],
                    holdings: dict[str, Holding]) -> list[tuple[str, str]]:
    """The (invoice, allocation) places in *cid* of the split payment *reference*, from where
    its parts are now (*holdings*, read by the caller through receipt_holdings), in the order
    a dispute of it looks for its holder (_split_dispute_holder)."""
    order = {_share_key(reference, i): n for n, (i, _) in enumerate(parts)}
    return sorted(((h.document, key) for key, h in holdings.items() if h.company == cid and h.document),
                  key=lambda p: (p[0] != doc_id, order.get(p[1], len(order)), p[1]))


def _first_holding(places: list[tuple[str, str]], rows: dict) -> tuple[str, "Projection", dict] | None:
    """The first of *places* whose locked invoice in *rows* holds an active share there."""
    for document, ref in places:
        row = rows.get(document)
        if row is None or row.entity_type != "doc":
            continue
        payment = next((p for p in (row.state or {}).get("payments", []) if allocation_of(p) == ref
                        and p.get("method") == STRIPE and p.get("status") == "active"), None)
        if payment is not None:
            return document, row, payment
    return None


def _delivered_for(payload) -> tuple[str, str, str] | None:
    """The company, invoice and payment a Celerp Connect delivery names, read one way
    for the payment and every later delivery of it (refund, release, dispute, fees), so a
    later delivery is taken wherever its payment was: the invoice is "" for a payment
    adopted without one (sent with none). None for a delivery that names no company or
    payment, or names them in another shape."""
    if not isinstance(payload, dict):
        return None
    company, document, reference = (payload.get(k) for k in ("company_id", "entity_id", "reference"))
    document = "" if document is None else document
    if not (isinstance(company, str) and company and isinstance(document, str) and len(document) <= 512
            and isinstance(reference, str) and reference and len(reference) <= 255):
        return None
    return company, document, reference


def _company(company_id: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(company_id)
    except ValueError:
        return None


async def recorded_homes(session, reference: str) -> dict[str, tuple[uuid.UUID, str]]:
    """The company and invoice a person recorded each part of the payment *reference* on
    from the unmatched payments (``record_unmatched_payment``), keyed by the part's key:
    the whole payment, or each share of a payment Stripe split (_share_key)."""
    rows = (await session.execute(select(UnmatchedPayment.reference, UnmatchedPayment.recorded_company,
                                         UnmatchedPayment.recorded_document)
                                  .where(_parts_of(reference),
                                         UnmatchedPayment.recorded_company.is_not(None)))).all()
    return {r.reference: (uuid.UUID(r.recorded_company), r.recorded_document) for r in rows}


async def recorded_on(session, reference: str) -> tuple[uuid.UUID, str] | None:
    """The company and invoice a person recorded the unmatched payment (or share)
    *reference* on, or None."""
    return (await recorded_homes(session, reference)).get(reference)


def dispute_step_key(dispute_id: str, state: str) -> str:
    """The ledger name of one step of a card dispute: the key of the event recording it."""
    return f"stripe-dispute:{dispute_id}:{state}"


async def _first_posting(session, keys: list[str], companies: set[uuid.UUID] | None = None, *,
                         event_type: str | None = None, receipt: str | None = None):
    """The first ledger entry (company, entity type and id, data) that posted any of *keys*,
    the names a payment-level step writes, in *companies*, or in any company when None; None
    while none is posted. With *event_type*, only an entry of that type recording the
    provider payment *receipt* counts: an unrelated entry sharing a name is not a posting."""
    from celerp.models.ledger import PAYMENT_REFERENCE, LedgerEntry, ledger_field
    query = select(LedgerEntry.company_id, LedgerEntry.entity_type, LedgerEntry.entity_id, LedgerEntry.data).where(
        LedgerEntry.idempotency_key.in_(keys))
    if companies is not None:
        query = query.where(LedgerEntry.company_id.in_(companies))
    if event_type is not None:
        query = query.where(LedgerEntry.event_type == event_type, ledger_field(PAYMENT_REFERENCE) == receipt)
    return (await session.execute(query.order_by(LedgerEntry.id).limit(1))).first()


async def _dispute_posting(session, receipt: str, dispute_id: str, states=DISPUTE_STATES,
                           companies: set[uuid.UUID] | None = None):
    """The first surviving posting (_first_posting) of any of the steps *states* of the card
    dispute *dispute_id* of the provider payment *receipt*, in *companies* or anywhere."""
    return await _first_posting(session, [dispute_step_key(dispute_id, s) for s in states], companies,
                                event_type=EventType.DOC_PAYMENT_DISPUTED, receipt=receipt)


async def posting_home(session, receipt: str, origin: uuid.UUID | None, keys: list[str],
                       event_type: str | None = None) -> tuple[uuid.UUID, str] | None:
    """The company and document a payment-level step of the provider payment *receipt* (a
    fee transaction, a card dispute) posts on, *keys* being the ledger names that step
    writes (with *event_type*, only that event recording *receipt*: _first_posting). Once
    any of them is posted, its company and document own every later delivery
    and step of it, wherever the payment's parts are recorded since: the owner is the
    ledger entry itself, so it changes only when that company is gone (its entries go with
    it). Before that: the company and invoice a person recorded the whole payment on, else
    the first part by its key a person of a company other than *origin* recorded (a part
    kept unmatched is recorded in another company only once the company it was made to
    is gone). None when the payment is where Stripe delivered it."""
    holdings = await receipt_holdings(session, receipt, origin)
    companies = {h.company for h in holdings.values() if h.company is not None} | {origin} - {None}
    owner = (await _first_posting(session, keys, companies, event_type=event_type, receipt=receipt)
             if companies else None)
    if owner is not None:
        return owner.company_id, (owner.entity_id if owner.entity_type == "doc"
                                  else (owner.data or {}).get("record_id") or "")
    recorded = {k: h for k, h in holdings.items() if h.origin is not None}
    whole = recorded.get(receipt)
    if whole is not None:
        return whole.company, whole.document
    return next(((recorded[k].company, recorded[k].document) for k in sorted(recorded)
                 if recorded[k].company != origin), None)


async def _lock_company_of(session, company_id) -> bool:
    """Lock the company a payment is delivered to or recorded on, before its unmatched
    payment and its documents: the order every writer of a payment takes (the company,
    then unmatched_payments, then Projection rows), so a payment deleted from an invoice
    under the company lock never waits on a delivery that waits on it. With funds on, its
    fund lock is held (shared) right after the company lock, before any of those rows, as
    every posting holds it (lock_fund_ledger's order). A reset waits for the lock; False
    once a reset has deleted the company."""
    from celerp.services.company_lock import locked_company
    from celerp.services.journal_accounts import held_fund_ledger
    if await locked_company(session, company_id) is None:
        return False
    await held_fund_ledger(session, company_id)
    return True


async def _lock_kept_refunds(session, key: str) -> None:
    """Lock every refund kept for the payment the allocation *key* belongs to
    (receipt_of), after its unmatched payment and before any document
    (_lock_company_of): an apply deletes the refunds it applies while it holds their
    document."""
    await session.execute(select(UnmatchedRefund.refund_id, UnmatchedRefund.cycle, UnmatchedRefund.transition).where(
        UnmatchedRefund.reference == receipt_of(key)).order_by(
        UnmatchedRefund.refund_id, UnmatchedRefund.cycle, UnmatchedRefund.transition).with_for_update())


async def _lock_recorded(session, reference: str, home: tuple[uuid.UUID, str]) -> UnmatchedPayment | None:
    """Lock the company of *home*, then the unmatched payment *reference*, still
    recorded there, then its kept refunds (_lock_company_of), with the payment's row between the company and
    the unmatched payment (_receipt_lifecycle), so a release kept on it meanwhile is read here. None when the
    company is gone; raises _Moved when the payment was moved meanwhile."""
    if not await _lock_company_of(session, home[0]):
        return None
    await _receipt_lifecycle(session, receipt_of(reference), lock=True)
    kept = await session.scalar(select(UnmatchedPayment).where(
        UnmatchedPayment.reference == reference).with_for_update(key_share=True))
    if kept is None or (kept.recorded_company, kept.recorded_document) != (str(home[0]), home[1]):
        raise _Moved(reference)
    await _lock_kept_refunds(session, reference)
    return kept


async def _deliver_to_recorded(session, home: tuple[uuid.UUID, str], reference: str, *,
                               origin: tuple[str, str]) -> None:
    """A delivery of a payment (or share, by its allocation key *reference*) a person
    recorded on the invoice *home*: it is already there, so only the refunds kept for
    it under the *origin* company and document it was delivered for apply, and the
    payment's release when it has one (_receipt_released)."""
    kept = await _lock_recorded(session, reference, home)
    if kept is None:
        return
    await _follow_holding(session, home[0], home[1], reference, await _recorded_release(session, kept),
                          origin=origin)


async def _recorded_release(session, kept: UnmatchedPayment) -> datetime | None:
    """When Stripe released the payment the unmatched payment *kept* is part of
    (_receipt_released, read under the payment's row, _receipt_lifecycle), kept on it too, in
    the transaction recording it on an invoice."""
    kept.released_at = await _receipt_released(session, None, receipt_of(kept.reference), {kept.reference: kept})
    return kept.released_at


async def _follow_holding(session, cid, entity_id: str, key: str, released: datetime | None, *,
                          origin: tuple[str, str] | None = None) -> None:
    """What follows a part of a payment (allocation *key*) once the document holds it, in the
    transaction that wrote or found the holding: the payment's release when Stripe *released*
    it (read under the payment's row, _receipt_released), with the kept refunds made before
    it (_apply_release), else its kept refunds (_apply_parked_refunds). Every holding writer
    ends here, so a holding made after a release was kept is released with it."""
    if released is None:
        await _apply_parked_refunds(session, cid, entity_id, key, origin=origin)
    else:
        await _apply_release(session, cid, entity_id, key, released, origin=origin)


class _NoDocument(Exception):
    """The document a refund is for is gone or is not a document."""


def _instant(value) -> datetime | None:
    """A reported time with a zone, or None (no business day it can be placed on)."""
    try:
        instant = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return instant if instant.utcoffset() is not None else None


async def _apply_refund(session, cid, entity_id: str, refund: dict, key: str, *,
                        recorded: bool = False, seq: int | None = None) -> bool | None:
    """Apply one change to a refund on its document, under the document's lock and in a
    savepoint, its kept refunds locked first (_lock_kept_refunds): True once applied (or applied before), and then no longer kept. False,
    with nothing applied, when the document is gone or refuses it (logged); None when its
    refusal names a way out a person can clear (named_refusal: a period lock over the day). A 5xx
    raises. The refund is taken from the payment entry holding the allocation *key*
    (the whole payment, or the share of a split payment it gives money back on). A
    refund of a payment a person *recorded* on the document from the unmatched
    payments gives the money back on the books that payment was recorded on, not the
    ones its payment page opened with. The booking records the payment's allocation *seq*
    that routed it here (refund_applied_on reads it back)."""
    from fastapi import HTTPException
    from celerp.services.company_lock import lock_projections
    from celerp_docs.routes_payments import record_stripe_refund, recorded_payment_books
    try:
        async with session.begin_nested():
            # Refused, the savepoint lets the document go again before the refund is kept.
            row = (await lock_projections(session, cid, [entity_id])).get(entity_id)
            if row is None or row.entity_type != "doc":
                raise _NoDocument
            if recorded:
                refund = {**refund, "context": await recorded_payment_books(session, cid, row, refund["reference"], key)}
            await record_stripe_refund(
                session, cid, row, refund_id=refund["refund_id"], cycle=refund["cycle"],
                transition=refund["transition"], reference=refund["reference"], amount_minor=refund["amount_minor"],
                currency=refund["currency"], occurred_at=refund["occurred_at"], context=refund["context"],
                allocation=key, allocation_seq=seq)
    except _NoDocument:
        return False
    except HTTPException as exc:
        if exc.status_code >= 500 or isinstance(exc, ModuleRefused):
            raise
        log.error("Invoice %s refused refund %s (%s %s): %s", entity_id, refund["refund_id"],
                  refund["transition"], refund["cycle"], exc.detail)
        return None if _refusal_waits(exc) else False
    await session.execute(delete(UnmatchedRefund).where(
        UnmatchedRefund.refund_id == refund["refund_id"], UnmatchedRefund.cycle == refund["cycle"],
        UnmatchedRefund.transition == refund["transition"], UnmatchedRefund.applied_document.is_(None), REFUND_OPEN))
    return True


def _refusal_waits(exc: Exception) -> bool:
    """Whether a refund change the invoice refused waits unacknowledged, so Cloud delivers it
    again: only when the refusal names a way out a person can clear (named_refusal: a period
    lock over the day). One refused for good (the payment no longer linked to Stripe) is kept
    and acknowledged, as no delivery could ever record it."""
    return named_refusal(exc) is not None


async def _apply_parked_refunds(session, cid, entity_id: str, key: str, *,
                                origin: tuple[str, str] | None = None) -> None:
    """Apply the kept refunds of the payment or share with the allocation *key*, now on
    its document, in the order Stripe reported them: those delivered for this company
    and this document only, or for the *origin* company and document the payment was
    delivered for when a person recorded it on another invoice. One the document still
    refuses stays kept: one Stripe made after the payment stopped being linked to it,
    for good. A share of a split payment with no invoice of its own (what Stripe left
    on the customer's balance) takes none: a refund naming no invoice waits for a
    person to apply it (``apply_unmatched_refund``)."""
    former_company, document = origin or (str(cid), entity_id)
    document = document or ""  # a payment adopted without an invoice keeps its refunds under ""
    if key != receipt_of(key) and not document:
        return
    recorded = origin is not None
    current = await _current_allocation(session, key)
    parked = (await session.scalars(select(UnmatchedRefund).where(
        UnmatchedRefund.reference == receipt_of(key), UnmatchedRefund.former_company == former_company,
        UnmatchedRefund.document == document, UnmatchedRefund.applied_document.is_(None), REFUND_OPEN).order_by(
        UnmatchedRefund.occurred_at.asc().nulls_last(), UnmatchedRefund.refund_id, UnmatchedRefund.cycle,
        UnmatchedRefund.transition))).all()
    for p in parked:
        if not _routed_now(p.allocation_seq, current, key != receipt_of(key)):
            continue
        await _apply_refund(session, cid, entity_id, {
            "refund_id": p.refund_id, "cycle": p.cycle, "transition": p.transition, "reference": p.reference,
            "amount_minor": p.amount_minor, "currency": p.currency, "occurred_at": p.occurred_at,
            "context": p.context}, key, recorded=recorded, seq=p.allocation_seq)


async def _current_allocation(session, key: str) -> int | None:
    """The seq of the newest allocation of the payment the allocation *key* belongs to
    (_admit_allocation), None while no delivery named one."""
    return await session.scalar(select(ReceiptAllocation.seq).where(ReceiptAllocation.reference == receipt_of(key)))


def _routed_now(seq: int | None, current: int | None, split: bool) -> bool:
    """Whether a refund read from the payment's allocation *seq* is routed by its *current*
    one (_current_allocation), so it is booked where it was read to go. Read from another
    allocation (the order both were read in), it waits kept: one read from a newer allocation
    for the payment to reach it, one from an older allocation for the relay to send it again
    as the current one routes it. With no order on either side (a relay before
    allocation_seq) it is booked where it names; read from none while the payment has one, it
    is booked only when its routing does not depend on the allocation (a refund of a payment
    Stripe did not split, *split* False), else it waits kept. Read from an allocation while the
    payment has none it waits kept too, for the payment to reach it."""
    if seq is None:
        return current is None or not split
    return seq == current


async def _kept_route(session, refund: dict) -> int | None:
    """The allocation seq the applied *refund* (its refund id and cycle) is kept under while it
    waits, unapplied and open (_keep_refund), None when it is not kept or kept from none."""
    return await session.scalar(select(UnmatchedRefund.allocation_seq).where(
        UnmatchedRefund.refund_id == refund["refund_id"], UnmatchedRefund.cycle == refund["cycle"],
        UnmatchedRefund.transition == "applied", UnmatchedRefund.applied_document.is_(None), REFUND_OPEN))


async def _admitted(session, refund: dict, seq: int | None) -> bool | None:
    """Under the payment's row (_receipt_lifecycle, locked): whether an applied delivery of
    the *refund* read from the payment's allocation *seq* may move it from where Stripe's
    delivery booked it. True when read from the current allocation (_current_allocation) and
    from no older one than a route it is kept under (_kept_route): it decides where the refund
    is. False when superseded (read from an older allocation than either, or from none): it
    changes nothing and is acknowledged. None when read from an allocation the payment has not
    reached: it changes nothing, even where it routes the refund to where it is, and is not
    acknowledged, so Celerp Connect delivers it again once the payment's delivery got there."""
    if seq is None:
        return False
    current, kept = await _current_allocation(session, refund["reference"]), await _kept_route(session, refund)
    if (current is not None and seq < current) or (kept is not None and seq < kept):
        return False
    return None if current is None or seq > current else True


@dataclass(frozen=True)
class _TakenBack:
    """A refund standing on a share Stripe's move takes off its invoice (_refunds_on_share):
    applied by a person (*person*), or booked by Stripe's delivery, with what it gave back."""
    refund_id: str
    cycle: int
    person: bool
    amount_minor: int = 0


async def _refunds_on_share(session, cid: uuid.UUID, row, key: str) -> list[_TakenBack]:
    """The refunds standing on the share *key* of a split payment on the invoice *row*, which
    Stripe's move is about to take off it (_receive_split), read under the payment's kept
    refunds lock and before its documents are locked, every payment writer's order. Each one
    Stripe's delivery booked is kept here and now under the invoice it was booked on, as one
    that arrived after the move is kept (receive_refund), on the business day it was booked
    (at noon there): a share Stripe puts back on that invoice takes it again
    (_apply_parked_refunds), and a later delivery of it is followed there. _take_back_refunds
    then takes each off the invoice."""
    from celerp.events.engine import find_event_by_idempotency
    from celerp.models.ledger import LedgerEntry
    from sqlalchemy.dialects.postgresql import insert
    from celerp.services.business_time import business_timezone
    from celerp_docs.routes_payments import recorded_payment_books
    reference = receipt_of(key)
    payment = next((p for p in (row.state or {}).get("payments", [])
                    if allocation_of(p) == key and p.get("method") == STRIPE and p.get("status") == "active"), None)
    if payment is None or not payment.get("refunded"):
        return []
    # A person's application stands here when any of its pieces does (_person_refund_pieces),
    # whichever invoice they applied it to first.
    out = [_TakenBack(k.refund_id, k.cycle, True) for k in (await session.scalars(select(UnmatchedRefund).where(
        UnmatchedRefund.reference == reference, UnmatchedRefund.applied_company == str(cid),
        UnmatchedRefund.applied_document.is_not(None), UnmatchedRefund.transition == "applied",
        REFUND_OPEN).order_by(UnmatchedRefund.refund_id, UnmatchedRefund.cycle))).all()
        if row.entity_id in {e for e, _a, _m in await _person_refund_pieces(session, cid, k, "reversed") or ()}]
    currency = str(row.state.get(CURRENCY) or "USD").upper()
    refund_ids = (await session.scalars(select(LedgerEntry.data["refund_id"].as_string()).distinct().where(
        LedgerEntry.company_id == cid, LedgerEntry.entity_id == row.entity_id,
        LedgerEntry.event_type == "doc.payment.refunded",
        LedgerEntry.idempotency_key.startswith("stripe-refund:", autoescape=True)))).all()
    for refund_id in sorted(r for r in refund_ids if r and not _is_person_refund_id(r)):
        failed = {(p.cycle, p.landing) for p in await refund_postings(session, cid, refund_id, "reversed")}
        for posting in await refund_postings(session, cid, refund_id, "applied"):
            if posting.application is not None or (posting.cycle, posting.landing) in failed:
                continue
            event = await find_event_by_idempotency(session, cid, posting.key)
            data = (event.data or {}) if event is not None else {}
            if event is None or event.entity_id != row.entity_id or data.get("payment_index") != payment["index"]:
                continue
            books = await recorded_payment_books(session, cid, row, reference, key)
            amount_minor = to_stripe_amount(data["amount"], currency)
            await session.execute(insert(UnmatchedRefund).values(
                refund_id=refund_id, cycle=posting.cycle, transition="applied", reference=reference,
                amount_minor=amount_minor, currency=currency, context=books,
                occurred_at=datetime.combine(date.fromisoformat(data["refund_date"]), time(12),
                                             tzinfo=business_timezone(books["timezone"])),
                former_company=str(cid), document=row.entity_id,
                allocation_seq=data.get("allocation_seq")).on_conflict_do_nothing())
            out.append(_TakenBack(refund_id, posting.cycle, False, amount_minor))
    return out


async def _take_back_refunds(session, cid: uuid.UUID, row, key: str, refunds: list[_TakenBack]) -> None:
    """Take the *refunds* standing on the share *key* (_refunds_on_share) off the locked
    invoice *row* before Stripe's move takes the share off it, so no refund sits on more than
    the share under it: one a person applied is undone (_unapply_kept_refund) and waits
    again; one Stripe's delivery booked is taken back under its own ledger name
    (record_stripe_refund "moved") and waits kept."""
    from celerp_docs.routes_payments import record_stripe_refund, recorded_payment_books
    reference = receipt_of(key)
    currency = str(row.state.get(CURRENCY) or "USD").upper()
    for refund in refunds:
        if refund.person:  # its kept row is locked already (_lock_kept_refunds)
            await _unapply_kept_refund(session, cid, await unmatched_refund(session, cid, refund.refund_id, refund.cycle))
            continue
        await record_stripe_refund(
            session, cid, row, refund_id=refund.refund_id, cycle=refund.cycle, transition="moved",
            reference=reference, amount_minor=refund.amount_minor, currency=currency,
            occurred_at=datetime.now(timezone.utc), context=await recorded_payment_books(session, cid, row, reference, key),
            allocation=key)


async def _follow_taken_back(session, cid: uuid.UUID, doc_id: str, reference: str, taken: list[_TakenBack],
                             document: str) -> None:
    """After Stripe's new allocation is posted (_receive_split): each refund a move took off the
    invoice *doc_id* (_take_back_refunds) that a person had applied is applied there again
    when the invoice still holds a share that takes all of it, as they chose that invoice; the
    rest wait with the kept refunds, and the company is told of each (_notify_unmatched_refund):
    giving back from another invoice holding the payment is a person's choice, never made
    for them."""
    for refund_id, cycle in sorted({(r.refund_id, r.cycle) for r in taken}):
        kept = await session.scalar(select(UnmatchedRefund).where(
            UnmatchedRefund.refund_id == refund_id, UnmatchedRefund.cycle == cycle,
            UnmatchedRefund.transition == "applied", REFUND_OPEN))
        if kept is None or kept.applied_document is not None:
            continue
        waiting = {"reference": reference, "amount_minor": kept.amount_minor, CURRENCY: kept.currency}
        alone = {e for e, _a, _m in await _person_refund_pieces(session, cid, kept, "applied", doc_id) or ()} == {doc_id}
        if kept.applications and alone:
            try:
                async with session.begin_nested():
                    await _apply_kept_refund(session, cid, kept, doc_id)
                continue
            except UnmatchedRefused:
                pass
        await _notify_unmatched_refund(session, cid, waiting, moved_off=document)


@_on_invoices
@_again_when_moved
async def receive_refund(payload: dict) -> bool:
    """Apply a change to a refund of an online payment delivered by Celerp Connect
    (``record_stripe_refund``), or keep it with the unmatched payments, whole, when it
    cannot be applied yet: the company, invoice or payment is not there, or the
    invoice refuses it. A kept refund applies when its payment is recorded on its
    invoice (``receive_payment``). True once applied or kept (Cloud is then told it
    arrived), False for a delivery that names no refund, or for a reversal the invoice
    cannot take back yet: one refused for a reason a person can clear (a period lock
    over the day), or of a kept refund a person applied (it waits beside the refund,
    which can no longer be applied elsewhere). Such a reversal is kept and Cloud
    delivers it again. Raises when nothing could be recorded, so
    Cloud delivers it again. Recording the same change twice changes nothing."""
    from celerp_docs.routes_payments import REFUND_TRANSITIONS
    named = _delivered_for(payload)
    named_payload = payload if named else {}
    refund_id, transition = (str(named_payload.get(k) or "") for k in ("refund_id", "transition"))
    amount_minor, cycle = (payload.get("amount_minor"), payload.get("cycle")) if named else (None, None)
    if not (named and refund_id and transition in REFUND_TRANSITIONS and _counted(amount_minor)
            and _counted(cycle, INTEGER_MAX)) or _malformed_seq(payload):
        return False
    company_id, entity_id, reference = named
    key = reference
    if "shares" in payload:
        # A refund of a split payment goes to the share of the invoice its Stripe credit note
        # names, wherever that share is held; with none it is kept until a person applies it.
        from celerp_docs.doc_service import stripe_invoice_doc
        if _split_parts(payload.get("shares"), BIGINTEGER_MAX) is None:
            return False
        invoice = payload.get("stripe_invoice")
        named_share = isinstance(invoice, str) and invoice.startswith("in_")
        entity_id = stripe_invoice_doc(invoice) if named_share else ""
        key = _share_key(reference, invoice) if named_share else reference
    refund = {"refund_id": refund_id, "cycle": cycle, "transition": transition, "reference": reference,
              "amount_minor": amount_minor, "currency": str(payload.get("currency") or "USD").upper(),
              "occurred_at": _instant(payload.get("occurred_at")), "context": payload.get("context")}
    cid = _company(company_id)
    seq = _allocation_seq(payload)
    # A refund naming no invoice is one cycle kept with the unmatched refunds once it arrived:
    # every later delivery of it is followed against that cycle (_follow_kept_refund).
    unnamed = not entity_id and "shares" in payload
    named_document = entity_id
    taken = moved = False
    async with _own_session() as session:
        # Booked once, by whichever door booked it first. A later delivery (a retry whose answer
        # was lost, a replay after a restore) moves a booking Stripe's delivery made only when it
        # was read from the payment's current allocation (_admitted, under the payment's row) and
        # routes the refund elsewhere (_moves).
        booked = await refund_applied_on(session, refund_id, cycle, reference, entity_id, transition)
        booking = booked if isinstance(booked, _Booking) and transition == "applied" else None
        if booked is True:
            # The unmatched refunds hold the cycle: followed there, as a delivery naming no invoice.
            entity_id, key, unnamed = "", reference, True
        elif booked and booking is None:
            # A failure takes back the refund where Stripe's delivery applied it.
            company_id, entity_id, key = str(booked.company), booked.document, booked.allocation
            cid, unnamed = booked.company, False
        home = await recorded_on(session, key)
        if home is None and key != reference and (home := await recorded_on(session, reference)) is not None:
            key = reference  # the whole payment, kept once its company was gone, recorded by a person
        # Where this delivery routes the refund: the invoice a person recorded the payment (or the
        # share) on, else the one it names.
        destination_doc = home or (cid, entity_id)
        if booking is not None and _moves(booking, destination_doc) and booking.company != destination_doc[0]:
            # Booked in another company: admitted, taken back and kept there under that company
            # alone, then delivered again under this one (no transaction spans two companies).
            moved_off = await _move_off_company(session, booking, refund, (company_id, entity_id), seq)
            if moved_off is not True:
                return moved_off is False
            return await receive_refund(payload)

        async def decided() -> bool | None:
            """Under the locks (the payment's row held, _receipt_lifecycle): the answer to the
            delivery when nothing is booked for it, else None to book or keep it. The booking
            is read again here, so a person who applied the kept refund, or another delivery
            that booked or moved it, meanwhile sends this one round again (_Moved). A booking
            Stripe's delivery made stays unless this delivery is admitted (_admitted: a
            superseded one is acknowledged, one read ahead of the payment is not) and moves it
            (_moves): taken back where it is, in this transaction, then booked or kept as an
            unbooked delivery; a
            take-back the invoice refuses for now (a period lock) changes nothing and is not
            acknowledged, so Cloud delivers it again once the lock is lifted. A refund kept
            from a newer allocation than this delivery was read from stays as it is."""
            nonlocal moved, routed
            if (booked is False and not unnamed) or isinstance(booked, _Booking):
                if await refund_applied_on(session, refund_id, cycle, reference, named_document, transition) != booked:
                    raise _Moved(reference)
            if booking is not None:
                if (admitted := await _admitted(session, refund, seq)) is not True:
                    return admitted is False
                if not _moves(booking, destination_doc):
                    return True
                # Kept first, before any document is locked (every payment writer's order); booked
                # where it goes next, the kept row is deleted.
                await _keep_refund(session, refund, company_id, entity_id, seq)
                moved = await _take_back_booking(session, booking, refund, [booking.document, destination_doc[1]])
                if moved is not True:
                    return moved is False
            if transition == "applied" and not unnamed:
                known = await _kept_route(session, refund)
                if known is not None and (seq is None or seq < known):
                    return True
                routed = _routed_now(seq, await _current_allocation(session, key), "shares" in payload)
            return None
        routed = True
        if home is not None:
            # A person recorded the payment (or the share) on another invoice: the refund goes there.
            await _home_uses_documents(session, home)
        destination = await _lock_refund_destination(session, refund, home[0] if home else cid) if unnamed else None
        if home is not None:
            if await _lock_recorded(session, key, home) is not None:
                if (answer := await decided()) is not None:
                    return answer
                if unnamed and await _cycle_kept(session, refund):
                    if (followed := await _follow_kept_refund(session, refund, destination)) is not False:
                        await session.commit()
                        return followed is True
                elif routed and (taken := await _apply_refund(session, home[0], home[1], refund, key, recorded=True,
                                                              seq=seq)):
                    await _apply_parked_refunds(session, home[0], home[1], key, origin=(company_id, entity_id))
                    await session.commit()
                    return True
        else:
            # A reset waits for this lock; once it has deleted the company, the refund is kept.
            held = bool(cid and await _lock_company_of(session, cid))
            await _receipt_lifecycle(session, receipt_of(key), lock=True)
            if any(c is not None for c in (await session.scalars(select(UnmatchedPayment.recorded_company).where(
                    UnmatchedPayment.reference.in_(sorted({key, reference}))).order_by(UnmatchedPayment.reference)
                    .with_for_update(key_share=True))).all()):
                raise _Moved(reference)  # recorded on an invoice meanwhile
            await _lock_kept_refunds(session, reference)
            if (answer := await decided()) is not None:
                return answer
            if unnamed and (followed := await _follow_kept_refund(session, refund, destination)) is not False:
                await session.commit()
                return followed is True
            if held and entity_id and routed and (taken := await _apply_refund(session, cid, entity_id, refund, key,
                                                                               seq=seq)):
                # A reversal that arrived before its refund was applied follows it now.
                await _apply_parked_refunds(session, cid, entity_id, key)
                await session.commit()
                return True
        if moved and taken is None:
            # A move the new invoice refuses for now (a period lock) is never half done: nothing
            # changes and Cloud delivers it again once the lock is lifted.
            return False
        # Kept under the same locks, so a payment recorded meanwhile cannot miss it: one read
        # from another allocation than the current one waits for its payment or its delivery
        # (_routed_now), one the invoice refuses for good waits for a person to apply it. Kept
        # while its reversal waits kept, the two meet and close: nothing of it is given back.
        await _keep_refund(session, refund, company_id, entity_id, seq)
        if transition == "applied" and not unnamed and await _waiting_reversal(session, refund["refund_id"], refund["cycle"]):
            await _close_refund_cycle(session, refund["refund_id"], refund["cycle"])
        if home is None and held and unnamed and transition == "applied":
            await _notify_unmatched_refund(session, cid, refund)
        await session.commit()
    # A reversal the invoice refuses for now (a period lock) is kept and delivered again, as no
    # person can follow it; a kept refund a person can apply, so its delivery is acknowledged.
    return not (taken is None and transition == "reversed")


def _moves(booking: _Booking, destination: tuple) -> bool:
    """Whether an admitted applied delivery (_admitted) moves the refund Stripe's delivery
    booked (*booking*) to the invoice *destination* (company, document; "" for none): only
    when it routes it to another invoice and the booking's cycle is open (once its reversal is
    posted, nothing of it is given back, so nothing moves). One naming no invoice routes it
    nowhere (another invoice holding part of the payment says nothing of where it goes), so
    the booking stays. A refund a person applied is theirs: it is never booked here
    (refund_applied_on), so no delivery moves it."""
    company, document = destination
    return (company is not None and bool(document) and not booking.reversed
            and (str(booking.company), booking.document) != (str(company), document or ""))


async def _take_back_booking(session, booking: _Booking, refund: dict, documents: list[str]) -> bool | None:
    """Take the refund Stripe's delivery booked (*booking*) back off its invoice
    (_take_back_refunds, ledger name "moved"), in a savepoint, with the *documents* a move
    touches locked in one call (lock_projections' order). True once taken back; None when the
    invoice refuses for now (a period lock over the day: nothing changes, the delivery waits);
    False when it refuses for good (the payment no longer linked to Stripe: the refund stays
    booked there, as Celerp records nothing more of that payment from Stripe)."""
    from fastapi import HTTPException
    from celerp.services.company_lock import lock_projections
    try:
        async with session.begin_nested():
            rows = await lock_projections(session, booking.company, sorted({booking.document, *documents} - {""}))
            await _take_back_refunds(session, booking.company, rows[booking.document], booking.allocation, [
                _TakenBack(refund["refund_id"], refund["cycle"], False, refund["amount_minor"])])
    except HTTPException as exc:
        if exc.status_code >= 500 or isinstance(exc, ModuleRefused):
            raise
        log.error("Invoice %s refused moving refund %s (%s): %s", booking.document, refund["refund_id"],
                  refund["cycle"], exc.detail)
        return None if _refusal_waits(exc) else False
    return True


async def _move_off_company(session, booking: _Booking, refund: dict, delivered: tuple[str, str],
                            seq: int | None) -> bool | None:
    """Move a refund Stripe's delivery booked in another company than the one the delivery
    routes it to (_moves), in the booking company's transaction alone: under its lock, the
    payment's row and the kept refunds (every payment writer's order), the booking is read
    again and the delivery, read from allocation *seq*, admitted against the payment's
    allocation as it is now (_admitted: what was read before the locks decides nothing); the
    refund is kept for the company and document it was *delivered* for and taken back off its
    invoice (_take_back_booking), committed together; the delivery taken again under that
    company books it there or keeps it (receive_refund, _apply_parked_refunds). Answers as
    _take_back_booking, False for a superseded delivery and None for one read ahead of the
    payment; raises _Moved when the booking changed meanwhile."""
    reference = refund["reference"]
    if not await _lock_company_of(session, booking.company):
        raise _Moved(reference)
    await _receipt_lifecycle(session, reference, lock=True)
    await _lock_kept_refunds(session, reference)
    if await refund_applied_on(session, refund["refund_id"], refund["cycle"], reference, booking.document,
                               "applied") != booking:
        raise _Moved(reference)
    if (admitted := await _admitted(session, refund, seq)) is not True:
        return admitted
    await _keep_refund(session, refund, *delivered, seq)  # before any document is locked
    if (taken := await _take_back_booking(session, booking, refund, [booking.document])) is True:
        await session.commit()
    return taken


async def _keep_refund(session, refund: dict, company_id: str, entity_id: str, seq: int | None) -> None:
    """Keep the *refund* until it can be applied, delivered for *entity_id* of *company_id* as
    read from the payment's allocation *seq* (the relay's allocation_seq; None from a relay
    before it). The refund's identity and amounts are kept as first delivered; where it goes
    follows the newest allocation: a delivery read from a newer one replaces the company and
    document while the refund waits, an older or equal one, or one naming no allocation over
    one that does, changes nothing, and a refund a person applied, or a closed cycle, stays
    as it is."""
    from sqlalchemy import or_
    from sqlalchemy.dialects.postgresql import insert
    kept = insert(UnmatchedRefund).values(**refund, former_company=company_id, document=entity_id,
                                          allocation_seq=seq)
    await session.execute(kept.on_conflict_do_update(
        index_elements=[UnmatchedRefund.refund_id, UnmatchedRefund.cycle, UnmatchedRefund.transition],
        set_={UnmatchedRefund.former_company: kept.excluded.former_company,
              UnmatchedRefund.document: kept.excluded.document,
              UnmatchedRefund.allocation_seq: kept.excluded.allocation_seq},
        where=UnmatchedRefund.applied_document.is_(None) & REFUND_OPEN & kept.excluded.allocation_seq.is_not(None)
        & or_(UnmatchedRefund.allocation_seq.is_(None), UnmatchedRefund.allocation_seq < kept.excluded.allocation_seq)))


async def _lock_refund_destination(session, refund: dict, company_id) -> str | None:
    """The company a person applied the kept refund (its refund id and cycle) to, read
    without a lock and locked with *company_id*, the company the delivery locks next, in
    one order, before any unmatched row (_lock_company_of): Stripe's reversal of it is taken
    back there, refused first while that company has Documents turned off. None while it waits or was never kept."""
    destination = await session.scalar(select(UnmatchedRefund.applied_company).where(
        UnmatchedRefund.refund_id == refund["refund_id"], UnmatchedRefund.cycle == refund["cycle"],
        UnmatchedRefund.transition == "applied"))
    if destination is not None:
        await _home_uses_documents(session, (uuid.UUID(destination), ""))
        for company in sorted({destination, str(company_id) if company_id else destination}):
            await _lock_company_of(session, company)
    return destination


async def _cycle_kept(session, refund: dict) -> bool:
    """Whether a change to the refund (its refund id and cycle) is kept with the unmatched
    refunds, waiting, applied by a person or closed."""
    return await session.scalar(select(UnmatchedRefund.refund_id).where(
        UnmatchedRefund.refund_id == refund["refund_id"], UnmatchedRefund.cycle == refund["cycle"]).limit(1)) is not None


async def _follow_kept_refund(session, refund: dict, destination: str | None) -> bool | None:
    """Follow a change Stripe reports to a split payment's refund that names no invoice
    against the rows kept for the same refund and cycle, locked: one refund cycle, kept
    and never deleted. True when nothing more waits for it: delivered before (kept,
    applied by a person or closed), its reversal and the refund met, which closes both
    (a refund a person applied is taken back from that invoice first, in the company
    *destination* the caller locked, _lock_refund_destination; raises _Moved when a person
    applied it elsewhere meanwhile), or that invoice refusing the take-back for good
    (_refusal_waits: the payment no longer linked to Stripe): the refund stays recorded
    there, both close and the company is told once what to record by hand. False, nothing
    changed, when it must be kept: the refund arriving first (a person applies it) or the
    reversal arriving before its refund. None when the invoice cannot take the refund back
    yet (a refusal a person can clear): the reversal is kept beside it, unfollowed, so the
    caller does not acknowledge it and it is followed when delivered again, or when a
    person undoes the refund (unapply_unmatched_refund)."""
    from sqlalchemy.dialects.postgresql import insert
    cycle = (UnmatchedRefund.refund_id == refund["refund_id"], UnmatchedRefund.cycle == refund["cycle"])
    rows = {r.transition: r for r in (await session.scalars(select(UnmatchedRefund).where(*cycle).order_by(
        UnmatchedRefund.transition).with_for_update())).all()}
    applied, reversal = rows.get("applied"), rows.get("reversed")
    if refund["transition"] == "applied":
        if applied is not None:
            return True
        if reversal is None:
            return False
        await session.execute(insert(UnmatchedRefund).values(
            **refund, former_company=reversal.former_company, document=reversal.document))
    else:
        if reversal is not None and reversal.closed_at is not None:
            return True
        if applied is None:
            return False
        if applied.applied_company is not None and applied.applied_company != destination:
            raise _Moved(applied.reference)
        # The reversal is kept before the invoice is locked, the order every payment writer takes.
        # It names the application its failure takes back (none when none stands), so
        # refund_postings tells that undo from a person's.
        await session.execute(insert(UnmatchedRefund).values(
            **refund, former_company=applied.former_company, document=applied.document,
            applications=applied.applications if applied.applied_document is not None else 0,
        ).on_conflict_do_nothing())
        if applied.applied_document is not None:
            try:
                await _person_refund(session, uuid.UUID(applied.applied_company), applied, "reversed",
                                     refund["occurred_at"] or datetime.now(timezone.utc))
            except UnmatchedRefused as exc:
                if _refusal_waits(exc):
                    return None
                await _notify_kept_reversal(session, applied, refund)
    await _close_refund_cycle(session, refund["refund_id"], refund["cycle"])
    return True


async def _close_refund_cycle(session, refund_id: str, cycle: int) -> None:
    """Close the kept rows of the refund *refund_id* in *cycle* for good, so nothing of it
    waits: its reversal and the refund met (nothing of it is given back), or the invoice a
    person applied it to can never take it back (_follow_kept_refund)."""
    await session.execute(update(UnmatchedRefund).where(
        UnmatchedRefund.refund_id == refund_id, UnmatchedRefund.cycle == cycle).values(
        closed_at=datetime.now(timezone.utc), applied_document=None, applied_company=None).execution_options(synchronize_session="fetch"))


async def _waiting_reversal(session, refund_id: str, cycle: int) -> UnmatchedRefund | None:
    """Stripe's reversal of the refund *refund_id* in *cycle* (its kept rows locked by the
    caller) kept unfollowed: delivered before its refund, or one its invoice could not take
    back when delivered (_follow_kept_refund), or None."""
    return await session.scalar(select(UnmatchedRefund).where(
        UnmatchedRefund.refund_id == refund_id, UnmatchedRefund.cycle == cycle,
        UnmatchedRefund.transition == "reversed", REFUND_OPEN))


async def _notify_kept_reversal(session, kept: UnmatchedRefund, refund: dict) -> None:
    """Tell the company the kept refund *kept* is applied in, once, that Stripe reported it
    failed but its invoice can never take it back, so it stays recorded there and a person
    records by hand what the customer kept."""
    from celerp.models.projections import Projection
    from celerp.services.posting_readiness import NOTICE_CATEGORY
    from celerp.notifications import service as notification_service
    company = uuid.UUID(kept.applied_company)
    row = await session.get(Projection, (company, kept.applied_document))
    params = {"reference": kept.reference, "amount": dispute_amount(kept.amount_minor, kept.currency),
              "invoice": ((row.state or {}).get("ref_id") or (row.state or {}).get("doc_number") if row else None)
              or kept.applied_document}
    await notification_service.notify_once(
        session, company, NOTICE_CATEGORY, t("notice.refund_reversal_kept.title", "en", **params),
        t("notice.refund_reversal_kept.body", "en", **params), action_url=f"/docs/{kept.applied_document}",
        i18n={"title": "notice.refund_reversal_kept.title", "body": "notice.refund_reversal_kept.body", "params": params})


async def _notify_unmatched_refund(session, cid: uuid.UUID, refund: dict, *, moved_off: str | None = None) -> None:
    """Tell the company once that a refund of a payment split over invoices names none of
    them, or, *moved_off*, that Stripe moved the payment off the invoice it was booked on
    (_follow_taken_back), so a person applies it to the invoice it gives money back on."""
    from celerp.services.posting_readiness import NOTICE_CATEGORY
    from celerp.notifications import service as notification_service
    params = {"reference": refund["reference"],
              "amount": dispute_amount(refund["amount_minor"], refund[CURRENCY])}
    body = "notice.refund_unmatched.body"
    if moved_off is not None:
        params[_NOTICE_DOCUMENT], body = moved_off, "notice.refund_moved.body"
    await notification_service.notify_once(
        session, cid, NOTICE_CATEGORY, t("notice.refund_unmatched.title", "en", **params),
        t(body, "en", **params), action_url="/settings/payments",
        i18n={"title": "notice.refund_unmatched.title", "body": body, "params": params})


def _counted(value, most: int = BIGINTEGER_MAX) -> bool:
    """A whole number from one to *most* (by default the largest a BigInteger column
    stores), as delivered (not a string or a boolean)."""
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value <= most


async def _apply_release(session, cid, entity_id: str, key: str, released_at: datetime, *,
                         origin: tuple[str, str] | None = None) -> bool:
    """Record that the payment or share with the allocation *key* on the document is no
    longer linked to Stripe, then apply its kept refunds Stripe made before that,
    whenever they arrived (``_apply_parked_refunds``). False when the document or the
    payment is not there."""
    from celerp.services.company_lock import lock_projections
    from celerp_docs.routes_payments import record_stripe_release
    row = (await lock_projections(session, cid, [entity_id])).get(entity_id)
    if row is None or row.entity_type != "doc":
        return False
    if not await record_stripe_release(session, cid, row, reference=receipt_of(key), allocation=key,
                                       released_at=released_at):
        return False
    await _apply_parked_refunds(session, cid, entity_id, key, origin=origin)
    return True


async def _release_split(cid: uuid.UUID | None, reference: str, released_at: datetime) -> bool:
    """A payment no longer linked to Stripe, whole or split: kept on the payment first
    (_keep_release, the earliest release Stripe reported), so a part written later, or the
    payment arriving after it, is released with it (_follow_holding); then released, at the
    date kept, on every part of it where it is now (receipt_holdings): each kept among the
    unmatched payments, the whole payment kept once its company was gone too, and every
    invoice holding a part, the one Stripe delivered it for or the one a person recorded it
    on, in whichever company they recorded it, one company per transaction, each clearing what
    the payment owed that company (_owe). Refused, with nothing kept, while a company holding a
    part has Documents turned off."""
    async with _own_session() as session:
        await _keep_release(session, reference, released_at)
        holdings = await receipt_holdings(session, reference, cid)
        for company in sorted({h.company for h in holdings.values() if h.company not in (None, cid)}, key=str):
            await _home_uses_documents(session, (company, ""))
        await session.commit()
    if not holdings:
        return True
    companies = {h.company for h in holdings.values() if h.company}
    for company in sorted(companies | ({cid} if cid else set()), key=str) or [None]:
        async with _own_session() as session:
            if company != cid:
                await _home_uses_documents(session, (company, ""))
            held = bool(company) and await _lock_company_of(session, company)
            row = await _receipt_lifecycle(session, reference, lock=True)
            rows = await _lock_receipt(session, reference)
            await session.execute(update(UnmatchedPayment).where(UnmatchedPayment.reference.in_(sorted(rows))).values(
                released_at=func.least(UnmatchedPayment.released_at, row.released_at)))
            await _lock_kept_refunds(session, reference)
            if held:
                await _follow_parts(session, company, reference, cid, row.released_at)
            if company:
                _owe(row, company, owed=False)
            await session.commit()
    return True


async def _follow_parts(session, company, receipt: str, home: uuid.UUID | None, released: datetime | None) -> None:
    """What follows every part of the provider payment *receipt* the invoices of *company* hold
    (receipt_holdings, *home* the company that received it), each by _follow_holding, in the
    company's own transaction, locked by the caller."""
    for key, h in sorted((await receipt_holdings(session, receipt, home)).items()):
        if h.company == company and h.document:
            await _follow_holding(session, company, h.document, key, released, origin=h.origin)


@_on_invoices
async def receive_release(payload: dict) -> bool:
    """Record that an online payment delivered by Celerp Connect is no longer linked to
    Stripe (Stripe was disconnected), whole or split, in either form of the delivery
    (with its shares or without): kept on the payment and released wherever its parts
    are now (_release_split), never where the delivery's shares put them. True once
    recorded (Cloud is then told it arrived); False for a delivery that names no
    release. Recording it twice changes nothing."""
    named = _delivered_for(payload)
    released_at = _instant(payload.get("released_at")) if named else None
    if not (named and released_at):
        return False
    if "shares" in payload and _split_parts(payload.get("shares"), BIGINTEGER_MAX) is None:
        return False
    return await _release_split(_company(named[0]), named[2], released_at)


async def unmatched_refunds(session) -> list[UnmatchedRefund]:
    """Every refund of an online payment kept until its payment is on its invoice,
    newest first."""
    return list((await session.scalars(
        select(UnmatchedRefund).where(REFUND_OPEN).order_by(UnmatchedRefund.received_at.desc()))).all())


async def unmatched_payments(session) -> list[UnmatchedPayment]:
    """Every online payment that could not be recorded on its invoice and that no
    person has recorded on another (``record_unmatched_payment``), newest first."""
    return list((await session.scalars(
        select(UnmatchedPayment).where(_WAITING)
        .order_by(UnmatchedPayment.received_at.desc()))).all())


class UnmatchedRefused(Exception):
    """Why an unmatched payment cannot be recorded on the chosen invoice: the *reason*
    names the message ``pay.unmatched_refused_<reason>``; *detail* is the refusal the invoice
    answered with when it names its own way out (named_refusal), which the person reads
    instead, else None."""

    def __init__(self, reason: str, detail: dict | None = None):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


async def kept_disputes(session, keys: list[str]) -> dict[str, dict]:
    """The card disputes each payment of the unmatched payments *keys* keeps while no invoice
    holds it (ReceiptAllocation.disputes), by the first of *keys* of that payment in key order."""
    receipts = {}
    for key in sorted(keys):
        receipts.setdefault(receipt_of(key), key)
    return {receipts[r.reference]: r.disputes for r in (await session.scalars(select(ReceiptAllocation).where(
        ReceiptAllocation.reference.in_(sorted(receipts)), ReceiptAllocation.disputes.is_not(None)))).all()}


async def unmatched_payment(session, reference: str) -> UnmatchedPayment | None:
    """The unmatched payment *reference* while it is on the unmatched list, or None."""
    return await session.scalar(select(UnmatchedPayment).where(
        UnmatchedPayment.reference == reference, _WAITING))


def unmatched_amount(payment: UnmatchedPayment) -> Decimal:
    return from_stripe_amount(payment.amount_minor, payment.currency)


async def _made_to_other(session, former_company: str | None, company_id, gone=None) -> bool:
    """Whether the payment was made to a company other than *company_id* that still exists
    (*gone*, a company being deleted, no longer counts): its people record and apply it."""
    from celerp.models.company import Company
    owner = _company(former_company)
    return (owner is not None and owner not in (_company(str(company_id)), _company(str(gone)))
            and await session.get(Company, owner) is not None)


async def refuse_other_company(session, payment: UnmatchedPayment, company_id: uuid.UUID) -> None:
    """UnmatchedRefused when *payment* was made to a company other than *company_id*
    that still exists: it is recorded there, by someone working in that company."""
    if await _made_to_other(session, payment.former_company, company_id):
        raise UnmatchedRefused("other_company")


async def refuse_in_opening(session, company_id: uuid.UUID, paid_at: datetime) -> None:
    """UnmatchedRefused("paid_in_opening") when *paid_at* is on or before the company's
    opening balance date: the opening balances hold it already, as they hold Stripe's
    balance (first_sync.settled_from), so recording it would count it twice. Checked by
    record_stripe_payment, which every door posting a Stripe payment goes through, and
    on a day a person sets (set_unmatched_paid_date)."""
    from celerp.connectors.first_sync import settled_from
    if (cut := await settled_from(session, company_id, None)) is not None and paid_at < cut:
        raise UnmatchedRefused("paid_in_opening")


async def record_unmatched_payment(session, company_id: uuid.UUID, reference: str, entity_id: str) -> None:
    """Record the unmatched payment *reference* on the invoice *entity_id* of the
    company *company_id*, the way a delivery records it on its own invoice
    (``record_stripe_payment``): on the invoice's books, dated the day it was paid. It
    leaves the unmatched payments, and its kept refunds and its release apply with it,
    in the caller's transaction; every later delivery of it, its refunds and its
    release goes to this invoice. Raises UnmatchedRefused, with nothing recorded,
    when the payment is no longer on the list, belongs to another company that still
    exists, carries no time it was paid (the day it counts from is never the day it
    arrived; a person sets it first, ``set_unmatched_paid_date``), or the invoice
    cannot take it whole, or was paid on or before the opening balance date
    (``refuse_in_opening``). Recording it on the same invoice
    twice changes nothing. Deleting the payment from the invoice puts it back
    (``return_unmatched``)."""
    from fastapi import HTTPException
    from celerp.services.company_lock import lock_projections
    from celerp_docs.routes_payments import (_awaited, payment_books, record_stripe_payment,
                                             unmatched_refusal)
    if not await _lock_company_of(session, company_id):
        raise UnmatchedRefused("gone")
    # The payment's row before its unmatched payments, as every delivery takes them: its release is read here.
    await _receipt_lifecycle(session, receipt_of(reference), lock=True)
    kept = await session.scalar(select(UnmatchedPayment).where(
        UnmatchedPayment.reference == reference).with_for_update())
    if kept is None:
        raise UnmatchedRefused("gone")
    if kept.recorded_company is not None:
        if (kept.recorded_company, kept.recorded_document) == (str(company_id), entity_id):
            return
        raise UnmatchedRefused("gone")
    await refuse_other_company(session, kept, company_id)
    if kept.paid_at is None:
        raise UnmatchedRefused("no_paid_time")
    await _lock_kept_refunds(session, reference)
    row = (await lock_projections(session, company_id, [entity_id])).get(entity_id)
    if row is None or row.entity_type != "doc":
        raise UnmatchedRefused("missing")
    state = dict(row.state)
    if reason := unmatched_refusal(state, unmatched_amount(kept), kept.currency,
                                   await _awaited(session, company_id, row)):
        raise UnmatchedRefused(reason)
    try:
        books = await payment_books(session, company_id, state)
        await record_stripe_payment(session, company_id, entity_id, state, reference=receipt_of(reference),
                                    amount_minor=kept.amount_minor, currency=kept.currency,
                                    paid_at=kept.paid_at, context=books, managed=True,
                                    allocation=reference, idempotency_key=f"{reference}:{uuid.uuid4().hex}")
    except (ValueError, HTTPException) as exc:
        if isinstance(exc, HTTPException) and (exc.status_code >= 500 or isinstance(exc, ModuleRefused)):
            raise
        log.error("Invoice %s refused unmatched payment %s: %s", entity_id, reference,
                  getattr(exc, "detail", exc))
        detail = getattr(exc, "detail", None)
        raise UnmatchedRefused(detail.get("reason") or _REFUSED_REASON if isinstance(detail, dict)
                               else _REFUSED_REASON, named_refusal(exc)) from None
    kept.recorded_company, kept.recorded_document = str(company_id), entity_id
    await session.flush()
    # The disputes its payment keeps go on with it; their later steps go on here.
    await _place_receipt_disputes(session, company_id, receipt_of(reference), entity_id, [])
    await _follow_holding(session, company_id, entity_id, reference, await _recorded_release(session, kept),
                          origin=(kept.former_company, kept.document))


async def set_unmatched_paid_date(session, company_id: uuid.UUID, reference: str, paid_on: date | None,
                                  user_id: str) -> None:
    """Set the day the unmatched payment *reference* was paid, for one Stripe never
    dated: the start of *paid_on* in the business timezone of *company_id*, which
    recording it from there books it in, set by *user_id*. None clears a day a person
    set. The list shows the day as a person's, and a time Stripe reports later
    replaces it (_allocate). Raises UnmatchedRefused, with nothing changed, when the
    payment is no longer on the list, belongs to another company that still exists,
    carries a time Stripe reported ("paid_time_reported"), or *paid_on* is after today
    there ("paid_in_future") or on or before the opening balance date ("paid_in_opening")."""
    from celerp.services.business_time import company_timezone
    if not await _lock_company_of(session, company_id):
        raise UnmatchedRefused("gone")
    kept = await session.scalar(select(UnmatchedPayment).where(
        UnmatchedPayment.reference == reference).with_for_update())
    if kept is None or kept.recorded_company is not None:
        raise UnmatchedRefused("gone")
    await refuse_other_company(session, kept, company_id)
    if kept.paid_at is not None and kept.paid_at_set_by is None:
        raise UnmatchedRefused("paid_time_reported")
    if paid_on is None:
        kept.paid_at = kept.paid_at_set_by = None
        return
    zone = await company_timezone(session, company_id)
    if paid_on > datetime.now(timezone.utc).astimezone(zone).date():
        raise UnmatchedRefused("paid_in_future")
    paid_at = datetime.combine(paid_on, time(), zone)
    await refuse_in_opening(session, company_id, paid_at)
    kept.paid_at, kept.paid_at_set_by = paid_at, str(user_id)


def _person_refund_id(refund_id: str, application: int, allocation: str) -> str:
    """The refund id the part of a person's *application*-th application of the kept
    refund *refund_id* given back from the payment entry holding *allocation*
    (``allocation_of``) is recorded under on an invoice, so undoing it and applying it
    again (on the same invoice or another) are entries of their own, and each part of
    the payment the invoice holds gives back its own piece."""
    return f"{refund_id}:person:{application}:{allocation}"


def _is_person_refund_id(refund_id: str) -> bool:
    """Whether *refund_id* is one a person's application is recorded under (_person_refund_id)
    rather than the id of Stripe's refund itself."""
    return ":person:" in refund_id


@dataclass(frozen=True)
class RefundPosting:
    """One journal entry a change to a Stripe refund posted: its ledger name (*key*,
    stripe_refund_key), the entry, the cycle and its own transition, and for a person's
    application of a kept refund (_person_refund_id) the application and the part of the
    payment it gave back from; None for both when Stripe's delivery posted it, with the
    *landing* it posted on (_landed_refund_id)."""
    key: str
    entry_id: str
    cycle: int
    transition: str
    application: int | None
    allocation: str | None
    landing: int = 0


REFUND_EVENTS = ("doc.payment.refunded", "doc.payment.refund_reversed")


async def _entry_of_refund_event(session, event):
    """The journal entry the refund event *event* (one of REFUND_EVENTS) posted, by its
    creation key: the first variant of the refund's entry key (unminted_payment_key) created
    after the event; None when it posted none."""
    from celerp.events.engine import find_event_by_idempotency
    from celerp.services.je_keys import je_idempotency_key
    data = event.data or {}
    base = f"{event.event_type.removeprefix('doc.')}:refund_{data.get('payment_index')}_{data.get('refund_number')}"
    for n in itertools.count():
        entry = await find_event_by_idempotency(
            session, event.company_id, je_idempotency_key(event.entity_id, f"{base}~{n}" if n else base, "c"))
        if entry is None or entry.id > event.id:
            return entry


async def refund_postings(session, company_id, refund_id: str, transition: str) -> list[RefundPosting]:
    """The journal entries of *company_id* that hold Stripe's refund *refund_id* now, for
    one of its provider transitions in any cycle: "applied", the money it gives back (what
    Stripe's delivery applied and each piece of a person's application still standing; an
    application a person undid is gone with its undo, and a booking a Stripe move took back
    with its take-back, which is in neither list); "reversed", what its failure took
    back (Stripe's reversal, and the undo of the person's application standing when the
    failure arrived, which the reversal's kept row names, _follow_kept_refund). Every
    reader of a refund's postings reads them here.

    An entry is found by the source key it carries; one the released build posted carries
    none (an upgraded or restored company keeps it so), and is found from its refund event
    instead (_entry_of_refund_event)."""
    from celerp.models.ledger import SOURCE_KEY, LedgerEntry, ledger_field
    prefix, key = f"stripe-refund:{refund_id}:", ledger_field(SOURCE_KEY)
    rows = (await session.execute(select(LedgerEntry.id, key, LedgerEntry.entity_id).where(
        LedgerEntry.company_id == company_id, LedgerEntry.event_type == EventType.ACC_JOURNAL_ENTRY_CREATED,
        key.startswith(prefix, autoescape=True)))).all()
    keyed = {source_key for _id, source_key, _entry in rows}
    for event in (await session.execute(select(LedgerEntry).where(
            LedgerEntry.company_id == company_id, LedgerEntry.event_type.in_(REFUND_EVENTS),
            LedgerEntry.idempotency_key.startswith(prefix, autoescape=True)))).scalars():
        if event.idempotency_key not in keyed and (entry := await _entry_of_refund_event(session, event)):
            rows.append((entry.id, event.idempotency_key, entry.entity_id))
    postings = []
    for _id, source_key, entry_id in sorted(rows):
        *head, cycle, own = source_key[len(prefix):].rsplit(":", 2)
        application = allocation = None
        landing = 0
        if head and head[0].startswith("moved:"):  # moved:{landing}
            landing = int(head[0].removeprefix("moved:"))
        elif head:  # person:{application}:{allocation}
            number, allocation = head[0].removeprefix("person:").split(":", 1)
            application = int(number)
        postings.append(RefundPosting(source_key, entry_id, int(cycle), own, application, allocation, landing))
    failed = dict((await session.execute(select(UnmatchedRefund.cycle, UnmatchedRefund.applications).where(
        UnmatchedRefund.refund_id == refund_id, UnmatchedRefund.transition == "reversed"))).all())
    undone = {(p.cycle, p.application) for p in postings
              if p.application is not None and p.transition == "reversed" and failed.get(p.cycle) != p.application}
    if transition == "applied":
        moved = {(p.cycle, p.landing) for p in postings if p.transition == "moved"}
        return [p for p in postings if p.transition == "applied" and (p.cycle, p.application) not in undone
                and (p.application is not None or (p.cycle, p.landing) not in moved)]
    return [p for p in postings if p.transition == "reversed" and (p.cycle, p.application) not in undone]


class _Booking(NamedTuple):
    """Where Stripe's delivery booked a refund cycle (refund_applied_on): the *company*, the
    *document*, the *allocation* of the payment entry it gave back from and whether its
    reversal is posted there (*reversed*: the cycle is closed, nothing moves it again)."""
    company: uuid.UUID
    document: str
    allocation: str
    reversed: bool


async def refund_applied_on(session, refund_id: str, cycle: int, reference: str,
                            document: str, transition: str) -> _Booking | bool:
    """Where the refund *refund_id* of the payment *reference* in *cycle* is booked, anywhere
    in the installation, by either door, for a delivery of *transition* naming *document* ("" for none).
    Applied by Stripe's delivery: its _Booking, read from the refund event under the ledger name
    (stripe_refund_key) of the landing no Stripe move took back (_landed_refund_id); its
    failure is taken back there, whatever a later delivery names, and a delivery read from a
    newer allocation moves it (receive_refund, _moves). True when the unmatched
    refunds hold the cycle, so every delivery of it is followed against them
    (_follow_kept_refund): a person applied it, its cycle is closed, Stripe's reversal of it
    is kept under another document than the one named, or the delivery is that reversal and the
    refund is kept, under whatever document (named none, refused, or taken back by a Stripe
    move): the failure meets it there and closes the cycle. False when nothing booked it: not
    yet arrived, or a refund kept and waiting that this delivery is not the failure of."""
    from celerp.events.engine import find_event_by_idempotency
    from celerp.models.ledger import LedgerEntry
    from celerp.models.projections import Projection
    for landing in itertools.count():
        # The landing a Stripe move has not taken back (_landed_refund_id); one taken back
        # waits with the kept refunds under the invoice it was booked on.
        # Landings are counted per company (stripe_refund_landing): a refund moved into another
        # company lands there under a name the company it left may also hold, taken back.
        landed = _landed_refund_id(refund_id, landing)
        entries = [e for e in (await session.scalars(select(LedgerEntry).where(
            LedgerEntry.idempotency_key == stripe_refund_key(landed, cycle, "applied"),
            LedgerEntry.event_type == "doc.payment.refunded").order_by(LedgerEntry.id))).all()
            if (e.data or {}).get("reference") == reference]
        if not entries:
            break
        standing = [e for e in entries if not await find_event_by_idempotency(
            session, e.company_id, stripe_refund_key(landed, cycle, "moved"))]
        if not standing:
            continue
        entry = standing[0]
        row = await session.get(Projection, {"company_id": entry.company_id, "entity_id": entry.entity_id})
        index = (entry.data or {}).get("payment_index")
        payment = next((p for p in ((row.state or {}).get("payments") or []) if p.get("index") == index), None) if row else None
        if payment is not None:
            reversed_ = await find_event_by_idempotency(
                session, entry.company_id, stripe_refund_key(landed, cycle, "reversed")) is not None
            return _Booking(entry.company_id, entry.entity_id, allocation_of(payment) or reference, reversed_)
        break
    kept = (await session.scalars(select(UnmatchedRefund).where(
        UnmatchedRefund.refund_id == refund_id, UnmatchedRefund.cycle == cycle,
        UnmatchedRefund.reference == reference))).all()
    return any(k.closed_at is not None or k.applied_document is not None
               or (k.transition == "reversed" and k.document != document)
               or (k.transition == "applied" and transition == "reversed") for k in kept)


async def _person_refund_pieces(session, company_id, kept: UnmatchedRefund, transition: str,
                                first: str | None = None) -> list[tuple[str, str, int]] | None:
    """The (invoice, allocation, amount) pieces the kept refund gives back (or, "reversed",
    takes back). Applied: from the invoice *first* a person chose, then each other invoice
    of the company holding its payment (payment_holders) in turn, each live part of the
    payment an invoice holds up to what is left of it to give back, so a refund larger than
    any one invoice's share is booked whole and no invoice gives back more than it was paid.
    Reversed: each piece the person's current application recorded, on the invoice it was
    recorded on. None when the parts cannot give the whole refund back in amounts Stripe
    can hold, or nothing was recorded to take back. Reads the invoices under the company
    lock the caller holds (_kept_refund), so pieces are planned before any is booked."""
    from celerp.events.engine import find_event_by_idempotency
    from celerp_docs.routes_payments import payment_holders
    if transition == "reversed":
        pieces = []
        for posting in await refund_postings(session, company_id, kept.refund_id, "applied"):
            if (posting.cycle, posting.application) == (kept.cycle, kept.applications):
                applied = await find_event_by_idempotency(session, company_id, posting.key)
                pieces.append((applied.entity_id, posting.allocation,
                               to_stripe_amount((applied.data or {}).get("amount"), kept.currency)))
        return pieces or None
    holders = {row.entity_id: row for row in await payment_holders(session, company_id, kept.reference)}
    if first not in holders:
        return None
    left, pieces = from_stripe_amount(kept.amount_minor, kept.currency), []
    for entity_id in [first] + sorted(set(holders) - {first}):
        held = [p for p in (holders[entity_id].state or {}).get("payments", [])
                if records_receipt(p, kept.reference) and p.get("status") != DELETED]
        for allocation in dict.fromkeys(allocation_of(p) for p in held):
            part = next((p for p in held if allocation_of(p) == allocation and p.get("status") == "active"), None)
            room = min(left, refundable(part, kept.currency)) if part is not None and left > 0 else 0
            if room > 0:
                try:
                    pieces.append((entity_id, allocation, to_stripe_amount(room, kept.currency)))
                except ValueError:
                    return None
                left = money_total([left, -room])
    return pieces if left == 0 and pieces else None


async def _kept_refund(session, company_id: uuid.UUID, refund_id: str, cycle: int) -> UnmatchedRefund:
    """The kept refund (*refund_id*, *cycle*) of a payment made to *company_id*, locked in
    every payment writer's order (company, kept refunds), or UnmatchedRefused: "gone"
    when it no longer waits, "other_company" when another company that still exists
    received its payment."""
    if not await _lock_company_of(session, company_id):
        raise UnmatchedRefused("gone")
    await session.execute(select(UnmatchedRefund.refund_id).where(
        UnmatchedRefund.refund_id == refund_id, UnmatchedRefund.cycle == cycle,
        UnmatchedRefund.transition == "applied").with_for_update())
    return await unmatched_refund(session, company_id, refund_id, cycle)


async def unmatched_refund(session, company_id: uuid.UUID, refund_id: str, cycle: int) -> UnmatchedRefund:
    """The kept refund (*refund_id*, *cycle*) a person of *company_id* can apply, read
    without a lock, or UnmatchedRefused as ``_kept_refund`` names it."""
    kept = await session.scalar(select(UnmatchedRefund).where(
        UnmatchedRefund.refund_id == refund_id, UnmatchedRefund.cycle == cycle,
        UnmatchedRefund.transition == "applied", REFUND_OPEN))
    if kept is None:
        raise UnmatchedRefused("gone")
    if kept.applied_company is not None and kept.applied_company != str(company_id):
        raise UnmatchedRefused("other_company")  # applied in another company, which still exists
    if await _made_to_other(session, kept.former_company, company_id):
        raise UnmatchedRefused("other_company")
    return kept


async def _person_refund(session, company_id: uuid.UUID, kept: UnmatchedRefund, transition: str,
                         occurred_at: datetime | None, first: str | None = None) -> None:
    """Give the kept refund's money back (from the invoice *first* a person chose, then the
    other invoices holding its payment) or, "reversed", take back every piece of the
    person's current application, each on its invoice and on the books its part of the
    payment was recorded on (_person_refund_pieces); each invoice's history shows its
    pieces. UnmatchedRefused with nothing changed: "short" when the invoices of the company
    holding the payment have less left to give back than the refund (the rest of the payment
    is unmatched or in another company), "missing" or "refund_refused" when an invoice is gone
    or cannot take it (with the invoice's own refusal when it
    names a way out, a period lock over the date), "released" when the payment is no longer
    linked to Stripe: the refund stays recorded as it is, and a person records any change
    on the invoice by hand."""
    from fastapi import HTTPException
    from celerp.services.company_lock import lock_projections
    from celerp_docs.routes_payments import record_stripe_refund, recorded_payment_books
    pieces = await _person_refund_pieces(session, company_id, kept, transition, first)
    if pieces is None:
        log.error("The invoices holding the payment of kept refund %s cannot take it (%s)", kept.refund_id, transition)
        raise UnmatchedRefused("short" if transition == "applied" else "refund_refused")
    rows = await lock_projections(session, company_id, sorted({entity_id for entity_id, _a, _m in pieces}))
    if any(rows.get(e) is None or rows[e].entity_type != "doc" for e, _a, _m in pieces):
        raise UnmatchedRefused("missing")
    try:
        async with session.begin_nested():
            for entity_id, allocation, amount_minor in pieces:
                row = rows[entity_id]
                await record_stripe_refund(
                    session, company_id, row, refund_id=_person_refund_id(kept.refund_id, kept.applications, allocation),
                    cycle=kept.cycle, transition=transition, reference=kept.reference,
                    amount_minor=amount_minor, currency=kept.currency, occurred_at=occurred_at,
                    context=await recorded_payment_books(session, company_id, row, kept.reference, allocation),
                    allocation=allocation)
    except HTTPException as exc:
        if exc.status_code >= 500 or isinstance(exc, ModuleRefused):
            raise
        log.error("An invoice refused kept refund %s (%s): %s", kept.refund_id, transition, exc.detail)
        released = getattr(exc.detail, "key", None) == "pay.err_refund_not_linked_to_stripe"
        raise UnmatchedRefused("released" if released else "refund_refused", named_refusal(exc)) from None


async def apply_unmatched_refund(session, company_id: uuid.UUID, refund_id: str, cycle: int,
                                 entity_id: str) -> None:
    """Apply the kept refund (*refund_id*, *cycle*) to the invoice *entity_id* a person
    chose, one holding its payment, in the caller's transaction: Stripe named no
    invoice for it (a refund of a payment split over several invoices with no credit
    note). Applied to another invoice before, it moves (undone there first). It stays
    with the unmatched refunds, named applied, so a person can undo it
    (``unapply_unmatched_refund``); a reversal Stripe reports of it follows it. Applying
    it to the invoice holding it changes nothing. UnmatchedRefused, nothing changed,
    when it no longer waits, belongs to another company, or the invoice is gone, does
    not hold its payment ("not_held") or cannot take it, the invoices holding its payment have
    less left to give back than it ("short"), or Stripe reported it failed
    ("reversed": the reversal waits to take it back from where it is applied)."""
    await _apply_kept_refund(session, company_id, await _kept_refund(session, company_id, refund_id, cycle), entity_id)


async def _apply_kept_refund(session, company_id: uuid.UUID, kept: UnmatchedRefund, entity_id: str) -> None:
    """apply_unmatched_refund on the kept refund *kept*, already locked by the caller."""
    from celerp.services.company_lock import lock_projections
    from celerp_docs.routes import holds_online_payment
    if kept.applied_document == entity_id:
        return
    if await _waiting_reversal(session, kept.refund_id, kept.cycle) is not None:
        raise UnmatchedRefused("reversed")
    row = (await lock_projections(session, company_id, sorted({entity_id, kept.applied_document} - {None}))).get(entity_id)
    if row is None or row.entity_type != "doc":
        raise UnmatchedRefused("missing")
    if not holds_online_payment(row.state or {}, kept.reference):
        raise UnmatchedRefused("not_held")
    if kept.applied_document is not None:
        await _unapply_kept_refund(session, company_id, kept)
    kept.applications += 1
    await _person_refund(session, company_id, kept, "applied", kept.occurred_at, first=entity_id)
    kept.applied_document, kept.applied_company = entity_id, str(company_id)
    await session.flush()


async def unapply_unmatched_refund(session, company_id: uuid.UUID, refund_id: str, cycle: int) -> None:
    """Undo a person's application of the kept refund (*refund_id*, *cycle*): the money
    is taken back from the invoice it was applied to, which shows both in its history,
    and the refund waits with the unmatched refunds again. With Stripe's reversal of it
    waiting (_waiting_reversal), the undo is that reversal, on its day: the refund's cycle
    closes for good. Undoing one that waits changes nothing. UnmatchedRefused, nothing
    changed, when it is gone, belongs to another company, or the invoice can no longer
    take the undo."""
    await _unapply_kept_refund(session, company_id, await _kept_refund(session, company_id, refund_id, cycle))


async def _unapply_kept_refund(session, company_id: uuid.UUID, kept: UnmatchedRefund) -> None:
    """unapply_unmatched_refund on the kept refund *kept*, already locked by the caller."""
    if kept.applied_document is None:
        return
    reversal = await _waiting_reversal(session, kept.refund_id, kept.cycle)
    await _person_refund(session, company_id, kept, "reversed",
                         (reversal and reversal.occurred_at) or datetime.now(timezone.utc))
    if reversal is not None:
        await _close_refund_cycle(session, kept.refund_id, kept.cycle)
    else:
        kept.applied_document = kept.applied_company = None
    await session.flush()


async def recorded_unmatched(session, company_id, entity_id: str) -> set[str]:
    """References of the payments a person recorded on this document from the
    unmatched payments (``record_unmatched_payment``)."""
    return set((await session.scalars(select(UnmatchedPayment.reference).where(
        UnmatchedPayment.recorded_company == str(company_id),
        UnmatchedPayment.recorded_document == entity_id))).all())


async def returnable_payments(session, company_id, entity_id: str, payments: list[dict]) -> set[int]:
    """Indexes of the payments on the document *entity_id* that deleting puts back with
    the unmatched payments (return_unmatched): a person recorded it there from them
    (recorded_unmatched) and nothing has followed on it since (unfollowed_payments).
    The one reading of this, for deleting a payment, the document's Stripe-held changes
    and what the document shows."""
    recorded = await recorded_unmatched(session, company_id, entity_id)
    return await unfollowed_payments(session, company_id, entity_id,
                                     [p for p in payments if allocation_of(p) in recorded])


async def unfollowed_payments(session, company_id, entity_id: str, payments: list[dict]) -> set[int]:
    """Indexes of the *payments* on the document *entity_id* nothing has followed on: no
    refund, no step of a card dispute, and no online fee posted for it on the document.
    Once anything has, the books hold what followed on the payment, so taking it off the
    document would leave that behind with no payment under it: Stripe gives the money
    back, never a deletion. The one reading of this, for a person deleting a payment they
    recorded (returnable_payments)."""
    from celerp.models.ledger import LedgerEntry
    open_ = [p for p in payments if not p.get("refunded") and not p.get("disputes")]
    if not open_:
        return set()
    fees = set((await session.scalars(select(LedgerEntry.metadata_["reference"].as_string()).where(
        LedgerEntry.company_id == company_id, LedgerEntry.event_type == EventType.ACC_JOURNAL_ENTRY_CREATED,
        LedgerEntry.entity_id.startswith(f"{PREFIX}{entity_id}:online-fees:", autoescape=True)))).all())
    return {p.get("index") for p in open_ if p.get("reference") not in fees}


async def _lock_recorded_receipts(session, recorded) -> None:
    """Take the row (_receipt_lifecycle) of each provider payment with a part among the
    unmatched payments *recorded* selects, in reference order: after the company and before
    those unmatched payments, the order every payment writer takes them in."""
    for receipt in sorted({receipt_of(r) for r in (await session.scalars(
            select(UnmatchedPayment.reference).where(recorded))).all()}):
        await _receipt_lifecycle(session, receipt, lock=True)


async def lock_recorded_unmatched(session, company_id, entity_id: str | None = None, *, waiting: bool = False) -> None:
    """Lock the company, then the row of each payment a person recorded from the unmatched
    payments on its documents (_lock_recorded_receipts), then those unmatched payments and
    the kept refunds a person applied to them (on the document *entity_id* when given), before
    a caller locks the documents to delete one of their payments (``return_unmatched``) or the
    company (``unrecord_company``): the order every writer of a payment takes
    (_lock_company_of). With *waiting* (a replace from a backup), every waiting payment and
    kept refund too, with their payments' rows, which the restored company's invoices may
    hold (relink_restored)."""
    await _lock_company_of(session, company_id)
    recorded = UnmatchedPayment.recorded_company == str(company_id)
    applied = UnmatchedRefund.applied_company == str(company_id)
    if entity_id is not None:
        recorded &= UnmatchedPayment.recorded_document == entity_id
        applied &= UnmatchedRefund.applied_document == entity_id
    await _lock_recorded_receipts(session, recorded | _WAITING if waiting else recorded)
    for where in (recorded, _WAITING) if waiting else (recorded,):
        await session.execute(select(UnmatchedPayment.reference).where(where)
                              .order_by(UnmatchedPayment.reference).with_for_update())
    for where in (applied, _WAITING_APPLIED) if waiting else (applied,):
        await session.execute(select(UnmatchedRefund.refund_id).where(where).order_by(
            UnmatchedRefund.refund_id, UnmatchedRefund.cycle, UnmatchedRefund.transition).with_for_update())


async def _lock_waiting_payments(session) -> list[UnmatchedPayment]:
    """Lock every payment waiting on the unmatched list, recorded nowhere, in reference order:
    what a company restored from a backup may hold (relink_restored); a replace took the same
    lock first (lock_recorded_unmatched)."""
    return list((await session.scalars(select(UnmatchedPayment).where(_WAITING)
                                       .order_by(UnmatchedPayment.reference).with_for_update())).all())


async def _lock_waiting_refunds(session) -> list[UnmatchedRefund]:
    """Lock every open kept refund a person applied that waits, applied nowhere, in key order:
    what a company restored from a backup may hold (relink_restored); a replace took the same
    lock first (lock_recorded_unmatched)."""
    return list((await session.scalars(select(UnmatchedRefund).where(_WAITING_APPLIED).order_by(
        UnmatchedRefund.refund_id, UnmatchedRefund.cycle, UnmatchedRefund.transition).with_for_update())).all())


async def return_unmatched(session, company_id, entity_id: str, reference: str | None) -> None:
    """Put the payment *reference*, recorded on this document from the unmatched
    payments, back on the unmatched list: its payment was deleted from the document.
    In the caller's transaction, which locked it first (``lock_recorded_unmatched``);
    nothing for any other payment."""
    from sqlalchemy import update
    if reference:
        await session.execute(update(UnmatchedPayment).where(
            UnmatchedPayment.reference == reference, UnmatchedPayment.recorded_company == str(company_id),
            UnmatchedPayment.recorded_document == entity_id).values(recorded_company=None, recorded_document=None))


async def unrecord_company(session, company_id) -> None:
    """The company is being reset: every payment a person recorded on one of its invoices,
    and every kept refund a person applied to one, follows the posting to the live
    invoice of another company whose books hold it (a copy restored from a backup,
    _relink_held), else goes back on the unmatched list, waiting, in the reset's
    transaction, after the company and each payment's row (_receipt_lifecycle), before
    its unmatched payments and kept refunds; the card disputes on its invoices' online
    payments stay with each payment (keep_company_disputes). A part that followed to
    another company is owed there what follows it (_owe_relinked), recorded by that
    company's own transaction once the reset has committed (release_relinked): its
    invoice is written only under its own lock, never beside the reset company's."""
    await _lock_recorded_receipts(session, UnmatchedPayment.recorded_company == str(company_id))
    await keep_company_disputes(session, company_id)
    recorded = (await session.scalars(select(UnmatchedPayment).where(
        UnmatchedPayment.recorded_company == str(company_id)).order_by(UnmatchedPayment.reference)
        .with_for_update())).all()
    applied = (await session.scalars(select(UnmatchedRefund).where(
        UnmatchedRefund.applied_company == str(company_id)).order_by(
        UnmatchedRefund.refund_id, UnmatchedRefund.cycle, UnmatchedRefund.transition).with_for_update())).all()
    for payment in recorded:
        payment.recorded_company = payment.recorded_document = None
    for kept in applied:
        kept.applied_company = kept.applied_document = None
    others = await _live_companies(session, exclude=company_id)
    await _relink_held(session, recorded, applied,
                       await _recorded_holders(session, {p.reference for p in recorded}, others),
                       await _applied_holders(session, {k.refund_id for k in applied}, others),
                       gone=company_id)
    await _owe_relinked(session, recorded)


async def relink_restored(session, company_id) -> None:
    """In the transaction restoring the company from a backup, once its documents are
    written: each waiting payment a person recorded, and each waiting kept refund a person
    applied, that one of its invoices holds is named recorded or applied there
    (_relink_held), so recording or applying it again never posts it twice and a later
    delivery or reversal follows it; the company is owed what follows each such part
    (_owe_relinked), recorded by its own transaction once the restore has committed
    (release_relinked). Each such payment's row, then every waiting payment, then every
    waiting kept refund (_lock_waiting_payments, _lock_waiting_refunds), locked in every
    payment writer's order: a replace took them all before its other rows
    (lock_recorded_unmatched); the company is the restore's own, seen by no other
    transaction before it commits."""
    waiting = set((await session.scalars(select(UnmatchedRefund.refund_id).where(_WAITING_APPLIED))).all())
    recorded = await _recorded_holders(session, None, [company_id])
    applied = await _applied_holders(session, waiting, [company_id])
    receipts = sorted({receipt_of(r) for r in (await session.scalars(select(UnmatchedPayment.reference).where(
        _WAITING, UnmatchedPayment.reference.in_(sorted(recorded))))).all()}) if recorded else []
    for receipt in receipts:
        await _receipt_lifecycle(session, receipt, lock=True)
    payments = [p for p in await _lock_waiting_payments(session)
                if p.reference in recorded and receipt_of(p.reference) in receipts] if receipts else []
    kept = [k for k in await _lock_waiting_refunds(session) if (k.refund_id, k.cycle) in applied] if applied else []
    await _relink_held(session, payments, kept, recorded, applied)
    await _owe_relinked(session, payments)


async def _owe_relinked(session, payments) -> None:
    """Keep on each payment's row (_receipt_lifecycle, locked by the caller) that the company
    each of the *payments* was just relinked to (_relink_held) is owed what follows that part
    there (follow_up, _owe), in the transaction that relinked it."""
    for payment in payments:
        if payment.recorded_company is not None:
            _owe(await _receipt_lifecycle(session, receipt_of(payment.reference), lock=False),
                 payment.recorded_company, owed=True)


def _owe(row: ReceiptAllocation, company, *, owed: bool) -> None:
    """Name *company* on the payment's *row* as owed what follows a part of the payment it
    holds (*owed*), or no longer (written by that company's own transaction that recorded
    it); None once no company is owed anything."""
    left = set(row.follow_up or ()) - {str(company)} | ({str(company)} if owed else set())
    row.follow_up = sorted(left) or None


async def _follow_up(company_id: uuid.UUID, receipt: str) -> None:
    """What follows each part of the provider payment *receipt* the company holds where a
    reset or a restore moved it (_follow_holding: Stripe's release, else the refunds kept for
    it), recorded in the company's own transaction, locked in every payment writer's order,
    which also clears the company from the payment's follow_up (_owe). A company that is gone
    is owed nothing. While the company has Documents turned off nothing is recorded, the
    follow-up stays kept and the company is told, once."""
    async with _own_session() as session:
        try:
            await _home_uses_documents(session, (company_id, ""))
        except ModuleRefused:
            if await _lock_company_of(session, company_id):
                await _tell_follow_up_waiting(session, company_id)
                await session.commit()
            return
        held = await _lock_company_of(session, company_id)
        row = await _receipt_lifecycle(session, receipt, lock=True)
        rows = await _lock_receipt(session, receipt)
        await _lock_kept_refunds(session, receipt)
        if held:
            await _follow_parts(session, company_id, receipt, None, await _receipt_released(session, None, receipt, rows))
        _owe(row, company_id, owed=False)
        await session.commit()


async def _tell_follow_up_waiting(session, company_id) -> None:
    """Tell the company, once, that what follows an online payment moved to its invoices waits
    until Documents is turned on there."""
    from celerp.notifications.service import notify_once
    from celerp.services.posting_readiness import NOTICE_CATEGORY
    title, body = "notice.payment_release_waiting.title", "notice.payment_release_waiting.body"
    await notify_once(session, company_id, NOTICE_CATEGORY, t(title, "en"), t(body, "en"), action_url="/modules",
                      i18n={"title": title, "body": body, "params": {}})


async def release_relinked() -> None:
    """Once a company reset, a deletion or a restore has committed: what follows each part of
    an online payment it moved to another company is recorded there (_settle_follow_ups)."""
    await _settle_follow_ups()


async def _settle_follow_ups() -> None:
    """Record, in each company's own transaction, what follows every part of an online payment
    a reset or a restore moved to it and that is still owed there (follow_up, _follow_up).
    Whatever fails now stays kept for the next call (reconcile_payments)."""
    try:
        async with _own_session() as session:
            owed = (await session.execute(select(ReceiptAllocation.reference, ReceiptAllocation.follow_up).where(
                ReceiptAllocation.follow_up.is_not(None)).order_by(ReceiptAllocation.reference))).all()
    except Exception:
        log.warning("Reading the online payments owed to another company failed", exc_info=True)
        return
    for receipt, companies in owed:
        for company in companies:
            try:
                await _follow_up(uuid.UUID(company), receipt)
            except Exception:
                log.warning("Recording what follows online payment %s in company %s failed", receipt, company,
                            exc_info=True)


async def _relink_held(session, payments, kept, recorded: dict, applied: dict, gone=None) -> None:
    """Name each of the locked waiting *payments* recorded, and each of the *kept* refunds
    applied, on the invoice that holds it (*recorded*, *applied*: _recorded_holders,
    _applied_holders), when the company holding it is one whose people may record or
    apply it (_made_to_other). A refund names the application that invoice holds, so a
    person's undo and Stripe's reversal take back that posting."""
    for payment in payments:
        home = recorded.get(payment.reference)
        if home is not None and not await _made_to_other(session, payment.former_company, home[0], gone):
            payment.recorded_company, payment.recorded_document = str(home[0]), home[1]
    for refund in kept:
        home = applied.get((refund.refund_id, refund.cycle))
        if home is not None and not await _made_to_other(session, refund.former_company, home[0], gone):
            refund.applied_company, refund.applied_document, refund.applications = str(home[0]), home[1], home[2]
    await session.flush()


async def _live_companies(session, *, exclude=None) -> list[uuid.UUID]:
    """The live companies but *exclude* (one being deleted), oldest first: the copy a
    holding is read from when several companies hold it."""
    from celerp.models.company import Company
    return list((await session.scalars(select(Company.id).where(Company.id != exclude).order_by(
        Company.created_at, Company.id) if exclude is not None else select(Company.id).order_by(
        Company.created_at, Company.id))).all())


async def _recorded_holders(session, references: set[str] | None,
                            companies: list) -> dict[str, tuple[uuid.UUID, str]]:
    """The invoice holding each part of an online payment (allocation_of) among
    *references* (None: every part they hold) in the first of *companies* (oldest
    first) that holds it: its company and document."""
    from sqlalchemy import cast, or_
    from sqlalchemy.dialects.postgresql import JSONB
    from celerp.models.projections import Projection
    if references is not None and not references or not companies:
        return {}
    payments = cast(Projection.state["payments"], JSONB)
    held = (payments.contains([{"method": STRIPE}]) if references is None else
            or_(*(payments.contains([{"reference": r}]) for r in sorted({receipt_of(r) for r in references}))))
    rows = (await session.execute(select(Projection.company_id, Projection.entity_id, Projection.state).where(
        Projection.entity_type == "doc", Projection.company_id.in_(companies), held)
        .order_by(Projection.entity_id))).all()
    rank = {c: n for n, c in enumerate(companies)}
    found: dict[str, tuple[uuid.UUID, str]] = {}
    for company_id, entity_id, state in sorted(rows, key=lambda r: rank[r[0]]):
        for part in {allocation_of(p) for p in (state or {}).get("payments", [])} - found.keys():
            if (references is None or part in references) and holds_allocation(state, part):
                found[part] = (company_id, entity_id)
    return found


async def _applied_holders(session, refund_ids: set[str],
                           companies: list) -> dict[tuple[str, int], tuple[uuid.UUID, str, int]]:
    """The invoice holding a person's standing application (_person_refund_id) of each
    kept refund (refund id, cycle) among *refund_ids* in the first of *companies* (oldest
    first) that holds one: its company, document and application. Standing: its posting
    is held now (refund_postings) and no failure took it back; its invoice is the document
    whose refund event carries the posting's ledger name (stripe_refund_key)."""
    from celerp.events.engine import find_event_by_idempotency
    found: dict[tuple[str, int], tuple[uuid.UUID, str, int]] = {}
    for company_id in companies:
        for refund_id in sorted(refund_ids):
            taken = {(p.cycle, p.application) for p in await refund_postings(session, company_id, refund_id, "reversed")}
            for posting in await refund_postings(session, company_id, refund_id, "applied"):
                if posting.application is None or (posting.cycle, posting.application) in taken \
                        or (refund_id, posting.cycle) in found:
                    continue
                event = await find_event_by_idempotency(session, company_id, posting.key)
                if event is not None and event.entity_type == "doc":
                    found[(refund_id, posting.cycle)] = (company_id, event.entity_id, posting.application)
    return found


async def report_recoveries(session) -> int | None:
    """Tell Celerp Connect of every System Recovery restore it has not confirmed, oldest
    first, and return the installation's current payment generation. None while a
    restore is still unconfirmed: no company's payments can be closed until it is.
    Raises PaymentsNotClosed when Cloud holds a restore back for a payment in flight."""
    from celerp.config import settings
    pending = (await session.scalars(select(PaymentRecovery).where(
        PaymentRecovery.generation.is_(None)).order_by(PaymentRecovery.created_at))).all()
    for recovery in pending:
        if settings.cloud_disconnected:
            return None
        answer = await _cloud_answer(_RECOVERY, {
            "recovery_id": str(recovery.recovery_id), "company_ids": recovery.company_ids})
        if answer is not None and answer[0] == 409 and answer[1].get("detail") in _REFUSED:
            raise PaymentsNotClosed(answer[1]["detail"])
        generation = answer[1].get("generation") if answer is not None and answer[0] == 200 else None
        if (not _counted(generation, INTEGER_MAX)
                or answer[1].get("recovery_id") != str(recovery.recovery_id)):
            return None
        recovery.generation = generation
        await session.commit()
    # Books an earlier version restored may still hold another computer's higher generations.
    return await session.scalar(select(PaymentRecovery.generation).order_by(
        PaymentRecovery.created_at.desc()).limit(1)) or 0


async def record_recovery(session, company_ids: list) -> None:
    """Record, in the restore's own transaction, that a System Recovery restore brought
    back *company_ids*; ``report_recoveries`` tells Celerp Connect, which delivers again
    every payment the installation ever recorded. The restores the backup itself lists
    may be another computer's, and this one covers every company, so they are dropped
    first, in a transaction of their own: ``report_recoveries`` updates these rows on a
    second connection, so nothing waits for another lock while it holds one of them. A
    restore stopped between the two is finished from its start."""
    await session.execute(delete(PaymentRecovery))
    await session.commit()
    session.add(PaymentRecovery(recovery_id=uuid.uuid4(), company_ids=sorted(str(c) for c in company_ids)))


async def _settle(session, closure: PaymentClosure, company_exists: bool) -> bool:
    """Tell Celerp Connect how *closure* ended: a company still here reopens its payments,
    a deleted one closes them for good. Forgets the closure once Cloud confirms, or
    once Cloud answers that the step can never succeed; the company's payments then
    stay closed at Cloud."""
    from celerp.config import settings
    if settings.cloud_disconnected:
        return False
    step, state = ("cancel", "cancelled") if company_exists else ("finalize", "retired")
    answer = await _closure_step(step, closure)
    if not _reached(answer, closure, (state,)):
        if answer is None or answer[0] != 409 or answer[1].get("detail") not in _FINAL[step]:
            return False
        log.error("Celerp Connect refused to %s closing the online payments of company %s (%s); "
                  "they stay closed", step, closure.target_company, answer[1]["detail"])
    await session.delete(closure)
    await session.commit()
    return True


async def prepare_company_closure(company_id: uuid.UUID) -> uuid.UUID | None:
    """Close a company's online invoice payments at Celerp Connect before it is deleted:
    its open payment pages are closed and no new one can start. A payment already
    made still reaches the installation, and the closing becomes final only once it
    is recorded (``receive_payment``).
    The caller holds the company against deletion, and once its transaction has
    committed or rolled back passes the returned id to ``settle_company_closure``,
    which closes the payments for good or reopens them.

    An installation without a Celerp Connect credential never took online payments and
    returns None at once. Otherwise returns only when Cloud confirms, and raises
    PaymentsNotClosed for anything else, after asking Cloud to drop the request. A
    System Recovery restore Cloud has not confirmed, or an earlier request for the
    same company that cannot be reopened, refuses it."""
    from celerp.config import settings
    from celerp.services import cloud_entitlement
    if not await cloud_entitlement.stored_api_key():
        return None
    if settings.cloud_disconnected:
        raise PaymentsNotClosed("disconnected")
    async with _own_session() as session:
        generation = await report_recoveries(session)
        if generation is None:
            raise PaymentsNotClosed("unconfirmed")
        stale = (await session.scalars(select(PaymentClosure).where(
            PaymentClosure.target_company == company_id))).all()
        for closure in stale:
            if not await _settle(session, closure, company_exists=True):
                raise PaymentsNotClosed("unconfirmed")
        closure = PaymentClosure(operation_id=uuid.uuid4(), target_company=company_id, generation=generation)
        session.add(closure)
        await session.commit()
        answer = await _closure_step("prepare", closure)
        if _reached(answer, closure, _PREPARED):
            return closure.operation_id
        # Cloud may have prepared without the answer arriving; until Cloud confirms
        # the payments are reopened the request is kept, and they stay closed.
        await _settle(session, closure, company_exists=True)
    if answer is not None and answer[0] == 409 and answer[1].get("detail") in _REFUSED:
        raise PaymentsNotClosed(answer[1]["detail"])
    raise PaymentsNotClosed("unconfirmed")


async def settle_company_closure(operation_id: uuid.UUID | None) -> bool:
    """Settle one closing request once the transaction that asked for it has ended:
    the company gone closes its payments for good, the company still here reopens
    them. Waits for a deletion of the company still in flight. True once settled (or
    there was nothing to settle); False leaves the request, and the payments closed,
    for the next attempt."""
    if operation_id is None:
        return True
    from celerp.models.company import Company
    try:
        async with _own_session() as session:
            closure = await session.get(PaymentClosure, operation_id)
            if closure is None:
                return True
            exists = await session.scalar(select(Company.id).where(
                Company.id == closure.target_company).with_for_update(read=True, key_share=True))
            closure = await session.get(PaymentClosure, operation_id, populate_existing=True)
            if closure is None:
                return True
            return await _settle(session, closure, company_exists=exists is not None)
    except Exception:
        log.warning("Settling a company payment closure failed", exc_info=True)
        return False


async def reconcile_payments() -> None:
    """Tell Celerp Connect of any System Recovery restore it has not confirmed, then
    settle every closing request left over, e.g. by a restart part way through a
    reset, then record what still follows a part of a payment a reset or a restore moved
    to another company (_settle_follow_ups), once each closing is settled. Whatever cannot
    be done now is tried again by the next call; meanwhile the companies concerned keep
    their payments closed."""
    try:
        async with _own_session() as session:
            try:
                await report_recoveries(session)
            except PaymentsNotClosed:
                pass  # reported again next time; leftover closings settle meanwhile
            pending = (await session.scalars(select(PaymentClosure.operation_id))).all()
    except Exception:
        log.warning("Reconciling online payments with Celerp Connect failed", exc_info=True)
        return
    for operation_id in pending:
        await settle_company_closure(operation_id)
    await _settle_follow_ups()


async def reconcile_payments_loop() -> None:
    """``reconcile_payments`` at start and every RECONCILE_INTERVAL_S after."""
    import asyncio
    while True:
        await reconcile_payments()
        await asyncio.sleep(RECONCILE_INTERVAL_S)


# ── Connect onboarding (merchant-facing, from Settings → Payments) ───────────

async def connect_start() -> dict | None:
    """Begin Connect OAuth via Cloud. Returns {"url": <stripe oauth url>} to
    redirect the merchant to, or None."""
    return await _cloud_post("/billing/connect/authorize", {})


async def connect_status() -> dict:
    """The connection status for the settings page: {"enabled": bool, "state":
    "connected" | "disconnecting" | "revoked" | "disconnected"}. Falls back to the cached feature
    flag, with no state, if Cloud is unreachable."""
    return (await _cloud_get("/billing/connect/status")) or {"enabled": payments_enabled()}


async def disconnect() -> dict | None:
    """Disconnect the merchant's account via Cloud. New payments stop at once; Cloud
    finishes the disconnect once every payment already started has been recorded.
    Returns Cloud's answer, {"disconnected": bool, "state": "disconnecting" |
    "revoked" | "disconnected"}, or None when Cloud gave none."""
    answer = await _cloud_post("/billing/connect/disconnect", {})
    if (answer is None or type(answer.get("disconnected")) is not bool
            or answer.get("state") not in ("disconnecting", "revoked", "disconnected")):
        return None
    return {"disconnected": answer["disconnected"], "state": answer["state"]}


# ── Subscription management (merchant-facing, from Web Access settings) ──────

async def billing_portal_url() -> str | None:
    """Stripe Billing Portal URL for the merchant's Celerp subscription (cancel,
    change card, invoices). None if the portal cannot be opened right now; a 404
    refusal when this account has no subscription."""
    from fastapi import HTTPException
    from celerp.services.cloud_entitlement import authenticated_request
    try:
        response = await authenticated_request("POST", "/billing/portal", json={})
    except Exception as exc:
        log.warning("billing portal request failed: %s", exc)
        return None
    if response is None or response.status_code == 404:
        raise HTTPException(status_code=404, detail=t("error.no_subscription"))
    if response.status_code != 200:
        return None
    data = response.json()
    return data.get("portal_url") if isinstance(data, dict) else None
