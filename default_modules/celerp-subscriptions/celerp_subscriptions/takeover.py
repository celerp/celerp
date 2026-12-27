# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Who bills an agreement imported from a Stripe subscription (billing.ownership). Bill from
Celerp instead tells Stripe to end the subscription at its current period end and has Celerp
bill every period from that day; handing back, allowed until that day, tells Stripe to run on
and leaves the agreement billed by Stripe again. One call previews (``dry_run``) and confirms:
the preview is bound with the shared preview digest and the mode's checks run before Stripe is
asked. A confirm records the agreement as moving (its direction, boundary day, the preview it
was approved on and its request key) before Stripe is asked, and every way out of moving (the
confirm's answer, its retry, the sync, Check with Stripe again, and a person saying who bills it
while Stripe cannot be asked) goes through one transition (_settle_move)."""
from __future__ import annotations

import json
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import date

import httpx
from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from celerp.accounting_roles import KeyedRefusal
from celerp.events.engine import (
    _check_period_lock, find_event_by_idempotency, keyed_event, refuse_other_request, request_fingerprint,
)
from celerp.models.projections import Projection
from celerp.services.business_time import company_timezone, company_today
from celerp.services.company_lock import locked_company
from celerp.services.money import document_line_amount, money_display, money_total, to_stored_float, CURRENCY
from celerp_docs.doc_money import HEADER_MONEY_FIELDS, document_money
from celerp_docs.doc_service import _stripe_day
from celerp_subscriptions import billing
from celerp_subscriptions.billing import CELERP, MOVING, STRIPE, REFUSED
from celerp_subscriptions.periods import BILLED, Schedule, term_error
from ui.i18n import t
from ui.components.preview_confirm import BINDING

log = logging.getLogger(__name__)


class StripeRefused(HTTPException):
    """The relay answered and Stripe was not written: the change it was asked for did not land.
    Its detail is the catalog text (its key and params), recorded on a move it leaves unsettled."""


class SubscriptionEnded(StripeRefused):
    """The Stripe subscription has ended: Stripe bills it no more. ``ended_at`` is when its billing
    stopped, as Stripe says (None when it names no moment)."""

    def __init__(self, ended_at, *, status_code: int, detail):
        super().__init__(status_code=status_code, detail=detail)
        self.ended_at = ended_at if isinstance(ended_at, int) and not isinstance(ended_at, bool) else None


class Bound(BaseModel):
    """Every field of the request that changes what the confirm writes, beside the agreement's
    version: the preview digest covers these."""
    owner: str
    mode: str | None
    stop_date: str | None
    terms: dict | None
    cancellation: dict | None


class _Generation:
    """The installation's payment generation for one turn, which every relay call of it carries:
    read once, at its first call. The sync reads it before its turn holds the one database
    connection its connector execution allows (the read opens a session of its own). 409 while
    payments wait for a System Recovery restore."""
    value: int | None = None

    async def __call__(self) -> int:
        from celerp.services.payments import CheckoutPaused, checkout_generation
        if self.value is None:
            try:
                self.value = await checkout_generation()
            except CheckoutPaused as exc:
                raise HTTPException(status_code=409, detail=t("subscriptions.err_stripe_paused")) from exc
        return self.value


def _since(move: dict) -> int | None:
    """When the *move* began, in epoch seconds, as the relay asks Stripe's events from."""
    started = billing.stamp_time(move.get("started"))
    return int(started.timestamp()) if started else None


async def _stripe(company_id, sub_id: str, generation: _Generation, *, cancel: bool, request_key: str,
                  preview: bool, since: int | None = None, expected: dict | None = None) -> dict:
    """Ask the relay to set whether the Stripe subscription ends at its current period end (a
    preview only reads), admitted as every payment of the company is; what Stripe holds after
    it, read afresh by the relay: the end of the current period (epoch seconds) and whether it
    ends there. Any other answer, or none, raises the HTTPException naming its cause (409 while
    payments wait for a System Recovery restore). A relay that cannot ask Stripe for this
    installation (signed out of Celerp Connect, no Stripe account connected or access to it
    lost) refuses as Stripe does (_failure). A write's failure is StripeRefused (Stripe holds
    nothing of it) only when the relay says it failed before asking Stripe; any other, or a lost
    or unreadable answer, Stripe may hold the change. It asks only the account the
    company's connection is bound to: none bound, or another account connected now, is refused
    before Stripe is asked."""
    from celerp.connectors.stripe import _detail, bound_account, set_cancel_at_period_end

    account = await bound_account(company_id)
    if account is None:
        raise StripeRefused(status_code=409, detail=t("connectors.fail_not_connected", service="Stripe"))
    try:
        resp = await set_cancel_at_period_end(sub_id, account=account, company_id=str(company_id), cancel=cancel,
                                              request_key=request_key, preview=preview,
                                              generation=await generation(), since=since, expected=expected)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=t("error.connector_sync_error", service="Stripe",
                                                      detail=type(exc).__name__)) from exc
    if resp.status_code == 200:
        try:
            return resp.json()
        except ValueError as exc:  # an answer that cannot be read is one not had
            raise HTTPException(status_code=502, detail=t("error.connector_sync_error", service="Stripe",
                                                          detail=type(exc).__name__)) from exc
    detail = _detail(resp)
    raise _failure(resp, detail, preview=preview)


def _failure(resp, detail: dict, *, preview: bool) -> HTTPException:
    """The failure the relay's answer *resp* (its *detail*, _detail) to a *preview* or a write
    names. A write the relay failed before asking Stripe (mutation_outcome not_attempted) is
    StripeRefused: Stripe holds nothing of it. So is a preview's refusal; any other failure of a
    preview is the HTTPException a retry may pass. A write's failure once Stripe was asked, or
    not said to be before, is the HTTPException with the same text, as Stripe may hold the
    change, and a change Stripe did not hold after being asked is one a person settles
    (err_stripe_change_unsettled). An ended subscription is SubscriptionEnded either way."""
    from celerp.connectors.stripe import RELAY_REFUSED, _body, _object_missing
    from celerp.services.payments import CHECKOUT_PAUSED_CODES

    not_attempted = not preview and detail.get("mutation_outcome") == "not_attempted"
    refused = StripeRefused if preview or not_attempted else HTTPException
    code = detail.get("code")
    if resp.status_code == 401:
        return refused(status_code=409, detail=t("error.relay_signed_out"))
    if resp.status_code == 404:
        # Stripe has no such subscription in the connected account (reconnected as another
        # account, or access to it lost): lasting until the account that holds it is connected.
        return refused(status_code=409, detail=t("subscriptions.err_stripe_subscription_missing")
                       if _object_missing(resp) else t("connectors.fail_not_connected", service="Stripe"))
    if resp.status_code == 402:
        return refused(status_code=402, detail=t("connectors.connect_lapsed", service="Stripe"))
    if resp.status_code == 409 and code == "account_changed":
        return refused(status_code=409, detail=t("connectors.fail_store_changed", service="Stripe"))
    if resp.status_code == 409 and code in CHECKOUT_PAUSED_CODES:
        return refused(status_code=409, detail=t("subscriptions.err_stripe_paused"))
    if resp.status_code == 409 and code == "subscription_ended":
        return SubscriptionEnded(detail.get("ended_at"), status_code=409,
                                 detail=t("subscriptions.err_stripe_subscription_ended"))
    if resp.status_code == 409 and code == "cancellation_changed":
        # Stripe's cancellation is no longer the one this confirm read: written over, it would
        # replace a decision made since.
        return refused(status_code=409, detail=t("subscriptions.err_takeover_preview_differs"))
    if resp.status_code == 409 and code == "period_ends_differ":
        return refused(status_code=409, detail=t("subscriptions.err_stripe_period_ends_differ"))
    if resp.status_code == 409 and code in RELAY_REFUSED:
        return refused(status_code=409, detail=t(RELAY_REFUSED[code]))
    if code == "change_not_applied":
        return refused(status_code=409, detail=t("subscriptions.err_stripe_change_not_applied") if not_attempted
                       else t("subscriptions.err_stripe_change_unsettled"))
    return (StripeRefused if not_attempted else HTTPException)(status_code=502, detail=t("error.connector_sync_error", service="Stripe", detail=(
        detail.get("message") or str(_body(resp).get("detail") or f"Stripe answered {resp.status_code}"))))


async def _celerp_bill_in_stripe_period(session, company_id, state: dict, until: date) -> bool:
    """Celerp holds a bill in a period from ``until`` on: one handing back gives Stripe."""
    schedule = Schedule.from_state(state)
    first = billing.first_celerp_period(schedule, until)
    doc_ids = [p["doc_id"] for k, p in schedule.periods.items()
               if k >= first and p.get("state") == BILLED and p.get("doc_id")]
    for doc_id in doc_ids:
        doc = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
        if doc is not None and not (doc.state or {}).get("stripe_invoice_id"):
            return True
    return False


async def _refuse(session, company, proj: Projection, owner: str, mode: str | None, actor) -> None:
    """What is refused before Stripe is asked: an agreement not imported from Stripe (404), a
    takeover already made, a hand-back past its day or over a bill Celerp made, and for a
    takeover the mode's own checks (the ones write_agreement runs) and the refusals of its first
    bill (billing.bill_refusal, as every door that chooses how an agreement bills asks). A
    change of who bills that is still moving refuses any other (409): nothing previews or
    writes over it before it is settled."""
    company_id = company.id
    state = proj.state
    owned = billing.ownership(state)
    if owned.owner is None:
        raise HTTPException(status_code=404, detail=t("subscriptions.err_not_found"))
    billing.refuse_unscheduled(state, proj.entity_id)
    if owned.owner == MOVING:
        raise HTTPException(status_code=409, detail=t("subscriptions.err_billing_owner_moving"))
    if owner == CELERP:
        if owned.owner == CELERP:
            raise HTTPException(status_code=409, detail=t("subscriptions.err_takeover_made"))
        if (exc := term_error("generation_mode", mode)) is not None:
            raise billing.schedule_refusal(422, exc) from exc
        # Stripe names the day only once asked; today stands in for it, as no check reads the day.
        today = (await company_today(session, company_id)).isoformat()
        changes = {"generation_mode": mode, "billing_owner": {"owner": CELERP, "until": today}}
        await billing.require_mode_consent(session, company_id, actor.id, state, {**state, **changes}, changes)
        if (refused := await billing.bill_refusal(session, company, proj.entity_id, state, changes, actor)) is not None:
            raise refused
        await session.refresh(proj)
        return
    if (refused := await hand_back_refusal(session, company_id, state)) is not None:
        raise refused


async def hand_back_refusal(session, company_id, state: dict) -> HTTPException | None:
    """Why billing cannot go back to Stripe now (the 409 to raise), or None when it can: only
    while Celerp bills it, before the day it bills from and while Celerp holds no bill in a
    period from that day. Every door that offers a hand-back (the confirm, its preview, a sync
    notice) asks here."""
    owned = billing.ownership(state)
    if owned.owner != CELERP or owned.until <= await company_today(session, company_id):
        return HTTPException(status_code=409, detail=t("subscriptions.err_hand_back_closed"))
    if await _celerp_bill_in_stripe_period(session, company_id, state, owned.until):
        return HTTPException(status_code=409, detail=t("subscriptions.err_celerp_billed_stripe_period"))
    return None


_TERMS_DIFFER = {"schedule": "subscriptions.err_takeover_schedule_differs",
                 "lines": "subscriptions.err_takeover_terms_differ",
                 "discount": "subscriptions.err_takeover_discount",
                 "tax": "subscriptions.err_takeover_tax",
                 "trial": "subscriptions.err_takeover_trial",
                 "pending_update": "subscriptions.err_takeover_pending_update",
                 "stripe_schedule": "subscriptions.err_takeover_stripe_schedule",
                 "pause_collection": "subscriptions.err_takeover_pause_collection",
                 "billing_thresholds": "subscriptions.err_takeover_billing_thresholds",
                 "pending_invoice_item_interval": "subscriptions.err_takeover_pending_invoice_items",
                 "status": "subscriptions.err_takeover_status",
                 "cancel_at": "subscriptions.err_takeover_cancel_schedule"}


def _held_end(held: dict) -> bool:
    """Whether Stripe, as read in *held*, ends the subscription (stripe_link.cancellation): its
    end-of-period cancel as the flag or as a cancellation date, the same decision."""
    from celerp_subscriptions.stripe_link import cancellation

    return cancellation(held)["ends_at"] is not None


def _cancel_refusal(held: dict, takeover: bool, cancel: bool) -> HTTPException | None:
    """Why the cancellation Stripe holds (*held*) refuses a change of who bills that asks Stripe to
    end the subscription at its period end or not (*cancel*), or None: a day of its own
    (custom_cancel), either way; and, asked not to end it, a cancellation date Stripe holds
    without the end-of-period flag, which the one write Celerp makes (the flag) cannot clear."""
    from celerp_subscriptions.stripe_link import custom_cancel

    if custom_cancel(held) or (not cancel and held.get("cancel_at") and not held.get("cancel_at_period_end")):
        return HTTPException(status_code=409, detail=t("subscriptions.err_takeover_cancel_schedule" if takeover
                                                       else "subscriptions.err_hand_back_cancel_schedule"))
    return None


def _stripe_terms(state: dict, held: dict, tz, today: date) -> dict:
    """The terms Stripe holds for the agreement, read afresh with the relay's answer (its
    currency, every item, its current period and the commercial modifiers it applies, a coupon on
    its customer too), as the preview shows and binds them: refused (409 naming the difference and the way out) unless
    Celerp would bill the next period at exactly what Stripe charges, from exactly the day
    Stripe's period ends, so no day is billed twice or left unbilled. A period-end cancellation
    Stripe holds is kept: the day Stripe's billing stops (``ends``) and the agreement's last
    period it keeps (stripe_link.last_period, as the sync carries it), synced or not."""
    from celerp_docs.doc_service import StripeListed
    from celerp_subscriptions.stripe_link import _ends, last_period, priced, stripe_terms, terms_differ

    if (not isinstance(held.get("items"), list) or type(held.get("current_period_start")) is not int
            or not isinstance(held.get("customer"), dict) or not {"status", "cancel_at"} <= held.keys()):
        raise HTTPException(status_code=502, detail=t("error.connector_sync_error", service="Stripe", detail=(
            "the answer holds no subscription items, period, customer, status or cancellation date")))
    sub = {**held, "items": {"data": held["items"], "has_more": False}}
    try:
        terms = stripe_terms(sub)
    except StripeListed as exc:
        raise HTTPException(status_code=409, detail=t(_TERMS_DIFFER["schedule"])) from exc
    if (differ := terms_differ(state, terms)) is not None:
        shown = {"trial_end": _stripe_day(held["trial_end"], tz, "trial_end").isoformat()} if differ == "trial" else {}
        raise HTTPException(status_code=409, detail=t(_TERMS_DIFFER[differ], **shown))
    if (refused := _renewal_refusal(held.get("renewal"), terms)) is not None:
        raise refused
    start, end = _stripe_day(held["current_period_start"], tz, "period_start"), _stripe_day(held["current_period_end"], tz, "period_end")
    schedule = Schedule.from_state(state)
    if (celerp_start := schedule.start(billing.first_celerp_period(schedule, end))) != end:
        raise HTTPException(status_code=409, detail=t("subscriptions.err_takeover_anchor_differs",
                                                      stripe_end=end.isoformat(),
                                                      celerp_start=celerp_start.isoformat()))
    ends = _ends(sub, tz, today)
    return {**terms["schedule"], CURRENCY: terms[CURRENCY], "lines": priced(terms["line_items"]),
            "period": {"start": start.isoformat(), "end": end.isoformat()},
            "ends": ends.isoformat() if ends else None, "last_period": last_period(schedule, sub, ends)}


def _renewal_refusal(renewal, terms: dict) -> HTTPException | None:
    """The 409 when what Stripe will invoice for the next period (*renewal*, its own preview of
    the renewal, as the relay answers it) is not one period of Stripe's *terms* (stripe_terms) as
    Celerp would bill it, so a charge the lines do not explain (another currency, tiers, usage, a
    credit) refuses rather than bills other than Stripe does; None when it is. Refused too with
    no complete preview, and with a proration in it (a change Stripe bills at the renewal)."""
    from celerp_docs.doc_service import _stripe_money

    if not isinstance(renewal, dict) or type(renewal.get("subtotal")) is not int or renewal.get("lines_in_part"):
        return HTTPException(status_code=409, detail=t("subscriptions.err_takeover_no_renewal"))
    if renewal.get("proration"):
        return HTTPException(status_code=409, detail=t("subscriptions.err_takeover_renewal_proration"))
    code = terms[CURRENCY]
    period = money_total((document_line_amount(li, code) for li in terms["line_items"]), code)
    if str(renewal.get(CURRENCY) or "").upper() != code or _stripe_money(renewal["subtotal"], code) != period:
        return HTTPException(status_code=409, detail=t(
            "subscriptions.err_takeover_renewal_differs", currency=code,
            stripe_total=money_display(_stripe_money(renewal["subtotal"], code), code),
            celerp_total=money_display(period, code)))
    return None


async def _preview(session, company_id, proj: Projection, owner: str, mode: str | None, stop_date: date | None,
                   terms: dict | None, cancellation: dict | None = None) -> dict:
    """What the confirm writes: the day Celerp bills from and the lines (each with its amount),
    tax and total of the first period it bills in the agreement's currency (none when handing
    back, which says whether Stripe is asked to end the subscription at its period end and
    whether quantity changes entered here stop applying, or when the end Stripe holds keeps no period from that day: terms["ends"] says when
    the agreement ends), with Stripe's terms they were checked against (_stripe_terms), bound
    with the shared preview digest, as is Stripe's ``cancellation`` as the preview read it
    (stripe_link.cancellation), so a confirm reading another refuses."""
    from celerp_docs import routes as docs_routes

    state = proj.state
    shown = {"owner": owner, "mode": mode, "stop_date": stop_date.isoformat() if stop_date else None,
             "stripe_cancel": _target(state, owner), "first_period": None, "lines": [], "tax": None, "total": None,
             CURRENCY: None, "terms": terms,
             "drops_quantity_changes": owner == STRIPE and any("ends" not in a for a in billing.amendments_of(state))}
    schedule = Schedule.from_state(state)
    k = billing.first_celerp_period(schedule, stop_date) if stop_date is not None else None
    last = (terms or {}).get("last_period")
    if k is not None and (last is None or k <= last):
        company = await locked_company(session, company_id)
        currency = billing.agreement_currency(state, company)
        lines = billing.period_lines(state, schedule, k, currency)
        money_inputs = {f: state[f] for f in HEADER_MONEY_FIELDS if f in state}
        money = document_money({**money_inputs, CURRENCY: currency}, lines, currency, keep_unrated_tax=True)
        shown |= {"first_period": {"period_index": k, "start": schedule.start(k).isoformat(),
                                   "end": schedule.service_end(k).isoformat()},
                  "lines": [{**li, "amount": to_stored_float(document_line_amount(li, currency) or 0)} for li in lines],
                  "tax": money["tax"], "total": money["total"], CURRENCY: currency}
    shown[BINDING] = docs_routes.preview_binding([proj], Bound(owner=owner, mode=mode, stop_date=shown["stop_date"],
                                                                              terms=terms, cancellation=cancellation))
    return shown


@asynccontextmanager
async def _owner_turn(session, company_id, entity_id: str):
    """One change of who bills the agreement at a time, the company lock left free meanwhile: an
    advisory lock on a connection of its own, held until its transaction ends with the block."""
    bind = session.bind
    async with (bind if isinstance(bind, AsyncEngine) else bind.engine).begin() as conn:
        await conn.execute(_turn_lock("pg_advisory_xact_lock"), _turn_key(company_id, entity_id))
        yield


def _turn_lock(function: str):
    return text(f"SELECT {function}(hashtextextended(:k, 0))")


def _turn_key(company_id, entity_id: str) -> dict:
    return {"k": f"billing-owner:{company_id}:{entity_id}"}


@asynccontextmanager
async def _sync_turn(company_id, entity_id: str):
    """The same turn (_owner_turn's lock) for the sync, whose connector execution holds one
    connection at a time: a session on the connection holding the lock, at session level so it
    outlives the session's commits, and released when the block ends."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from celerp.db import engine

    async with engine.connect() as conn:
        await conn.execute(_turn_lock("pg_advisory_lock"), _turn_key(company_id, entity_id))
        await conn.commit()
        try:
            async with AsyncSession(bind=conn, expire_on_commit=False) as session:
                yield session
        finally:
            await conn.rollback()
            await conn.execute(_turn_lock("pg_advisory_unlock"), _turn_key(company_id, entity_id))
            await conn.commit()


async def _unlocked(session, company_id, actor) -> None:
    """End the transaction, freeing the company lock before the relay is asked and dropping
    anything staged; the request's user, expired with it, is read again. Every call to the relay
    comes after this, so it first checks the agreement write the call pairs with against the
    period lock (that write carries no date, so it is dated today, the engine's rule): books
    locked over it refuse here (422 naming the lock and its way out) and Stripe is never changed
    for a write that cannot land."""
    await _check_period_lock(session, company_id, {})
    await session.rollback()
    if actor is not None and actor in session:
        await session.refresh(actor)


async def held_by_lock(session, company_id) -> dict | None:
    """The period lock's refusal (its way out with it) while the books are locked over the
    agreement write every change of who bills settles with, else None: the check _unlocked
    makes before the relay is asked, read for the summary to show a change it holds."""
    try:
        await _check_period_lock(session, company_id, {})
    except HTTPException as exc:
        return exc.detail
    return None


async def _admitted(session, company_id, entity_id: str, owner: str, mode: str | None, key: str,
                    actor, generation: _Generation, *, replay: bool) -> tuple[Projection | None, dict | None]:
    """Under the company lock: the first answer of the same request (``replay``), else the
    agreement as committed, past the refusals made before Stripe is asked. A retry of a change
    still moving under its key is settled from Stripe first (_settle_move); one Stripe was left
    without is refused naming why Stripe does not hold it (409): Stripe applies a request key
    once. One that found Stripe holding its change already is made again, as it only read Stripe. The key is bound to the change it first asked for
    (_request): sent with another, it is refused (409 request.key_reused)."""
    company = await locked_company(session, company_id)
    if replay:
        request = _request(owner, mode)
        if (prior := await keyed_event(session, company_id, key, request)) is not None:
            return None, prior.metadata_["result"]
        proj = await billing.locked_agreement(session, company_id, entity_id, scheduled=False)
        move = billing.ownership(proj.state).move
        if move is not None and move["key"] == key:
            refuse_other_request(move["request"], request)
            return None, await _settle_move(session, company_id, entity_id, move, actor, generation)
        left = await keyed_event(session, company_id, _unchanged_key(key), request)
        if left is not None and left.metadata_["held_cancel"] != left.metadata_["cancel"]:
            raise HTTPException(status_code=409, detail=t("subscriptions.err_stripe_change_not_applied"))
        company = await locked_company(session, company_id)
    proj = await billing.locked_agreement(session, company_id, entity_id, scheduled=False)
    await _refuse(session, company, proj, owner, mode, actor)
    return proj, None


def _request(owner: str, mode: str | None) -> dict:
    """The change a confirm's request key is bound to: who bills next, and in which mode."""
    return {"owner": owner, "mode": mode}


def _unchanged_key(key: str) -> str:
    return f"{key}:unchanged"


def _target(state: dict, owner: str) -> bool:
    """Whether a change to ``owner`` asks Stripe to end the subscription at its period end: a
    takeover does; a hand-back writes back what Stripe held before the takeover (its
    ``held_cancel``, kept with who bills: _settlement_fields), so a cancellation the customer made
    in Stripe survives the round trip."""
    return owner == CELERP or billing.ownership(state).held_cancel


def _approved(shown: dict) -> dict:
    """The preview as the move keeps it: what the confirm showed, without its binding (the
    agreement's version moves with the move's own write), as stored."""
    return json.loads(json.dumps({k: v for k, v in shown.items() if k != BINDING}, default=str))


async def _differs(session, company_id, proj: Projection, move: dict, held: dict) -> HTTPException | None:
    """Why Stripe does not hold what the move asked, as it was approved; None when it does: the
    end it asked for, and for a takeover the same period end day and the same preview (Stripe's
    terms and the agreement's first Celerp bill) as the one confirmed. Never the current period
    end in place of the approved one. Stripe's terms are read as it held them before the move: an
    end there only by the move's own write (``held_cancel`` false) is not one Stripe held."""
    if _held_end(held) != move["cancel"]:
        return HTTPException(status_code=409, detail=t("subscriptions.err_stripe_change_not_applied"))
    if move["to"] != CELERP:
        return None
    until, tz = date.fromisoformat(move["until"]), await company_timezone(session, company_id)
    if _stripe_day(held["current_period_end"], tz, "period_end") != until:
        return HTTPException(status_code=409, detail=t("subscriptions.err_takeover_preview_differs"))
    before = held if move["held_cancel"] else {**held, "cancel_at_period_end": False, "cancel_at": None}
    try:
        terms = _stripe_terms(proj.state, before, tz, await company_today(session, company_id))
    except HTTPException as exc:
        return exc
    shown = await _preview(session, company_id, proj, CELERP, move["mode"], until, terms)
    return None if _approved(shown) == move["approved"] else \
        HTTPException(status_code=409, detail=t("subscriptions.err_takeover_preview_differs"))


def _changed_outside(held: dict, move: dict) -> StripeRefused | None:
    """The refusal naming why what Stripe holds (*held*: the answer to the move's own write, or
    Stripe read afresh) may be someone else's change, not the *move*'s, or None when it is not.
    Stripe holding a cancellation on a day of its own (custom_cancel) always is: a move writes
    only the end-of-period cancel or its absence, and none is confirmed over a custom date
    (_cancel_refusal). When the move changes when Stripe ends the subscription, Stripe holding
    what the write would make is the move's only when the relay names the move's own keyed write
    as made (made_by_key: its own write's success, or Stripe's events naming it) and no other
    request changed when it ends since the move began (changed_by_other False; unknown counts as
    changed): a state that matches the write proves nothing about who made it. Stripe holding
    what it held before the move is no one's change to keep apart: settling back leaves it as
    it is."""
    from celerp_subscriptions.stripe_link import custom_cancel

    if custom_cancel(held):
        return StripeRefused(status_code=409, detail=t("subscriptions.err_stripe_changed_outside"))
    if move["held_cancel"] == move["cancel"] or _held_end(held) != move["cancel"]:
        return None
    if held.get("made_by_key") is True and held.get("changed_by_other") is False:
        return None
    return StripeRefused(status_code=409, detail=t("subscriptions.err_stripe_change_unattributed"))


async def _write_made(session, company_id, entity_id: str, move: dict, actor_id, metadata: dict | None = None) -> dict:
    """Settle the move as made, under the confirm's key, and return its answer."""
    state = (await billing.locked_agreement(session, company_id, entity_id, scheduled=False)).state
    fields = _settlement_fields(state, move, made=True)
    result = {"owner": move["to"], "stripe_until": move["until"] if move["to"] == CELERP else None,
              "generation_mode": fields["generation_mode"]}
    await billing.write_agreement(session, company_id, entity_id, fields, actor_id, key=move["key"],
                                  metadata={"result": result, "request": move["request"], **(metadata or {})})
    return result


def _settlement_fields(state: dict, move: dict, *, made: bool) -> dict:
    """The fields a settlement of the move writes: made, who bills next and its mode (a takeover
    also the last period the end Stripe held keeps, as approved, and what Stripe held before it,
    which a hand-back writes back: _target; a hand-back also ends the quantity changes entered
    here on the day Stripe bills on from, so taking billing over again bills Stripe's
    quantities); else who billed before it."""
    if not made:
        return {"billing_owner": billing.origin(move)}
    if move["to"] == CELERP:
        return {"billing_owner": {"owner": CELERP, "until": move["until"], "held_cancel": move["held_cancel"]},
                "generation_mode": move["mode"], "cancel_at_period_end": move["approved"]["terms"]["last_period"]}
    amendments = billing.amendments_of(state)
    return {"billing_owner": {"owner": STRIPE}, "generation_mode": "manual_due",
            **({"amendments": [{"ends": move["until"], **a} for a in amendments if str(a.get("effective")) < move["until"]]}
               if amendments else {})}


async def _write_unchanged(session, company_id, entity_id: str, move: dict, actor_id,
                           metadata: dict | None = None) -> dict:
    """Settle the move as Stripe left it: who billed before it, under its own key; returns who bills."""
    before = billing.origin(move)
    fields = {"billing_owner": before}
    await billing.write_agreement(session, company_id, entity_id, fields, actor_id,
                                  key=_unchanged_key(move["key"]),
                                  metadata={"cancel": move["cancel"], "held_cancel": move["held_cancel"],
                                            "request": move["request"], **(metadata or {})})
    return {"owner": before["owner"], "stripe_until": before.get("until")}


async def _record_refusal(session, company_id, entity_id: str, move: dict, refused: StripeRefused) -> None:
    """A lasting relay refusal leaves the move unsettled: it is recorded on the move (its catalog
    key and params) once, so the agreement names it with its ways out (settle_now). Commits."""
    said = {"key": refused.detail.key, "params": refused.detail.params}
    await locked_company(session, company_id)
    proj = await billing.locked_agreement(session, company_id, entity_id, scheduled=False)
    held = billing.ownership(proj.state).move
    if held is not None and held["key"] == move["key"] and held.get(REFUSED) != said:
        await billing.write_agreement(session, company_id, entity_id, {"billing_owner": {**held, REFUSED: said}},
                                      None)
    await session.commit()


async def _write_decided(session, company_id, entity_id: str, move: dict, owner: str, actor) -> dict:
    """Settle the move as a person said who bills it, after Stripe refused to be asked (the
    refusal recorded on the move): made when they chose its direction, else who billed before.
    Written as the deciding person's change, under their permissions now, carrying who decided
    and the refusal they decided after; a takeover or hand-back changes it as any other. Celerp bills it
    makes the agreement bill, so the person deciding is asked what any door that chooses how an
    agreement bills asks: the mode's permissions and consent, and the refusals of its next bill."""
    if not move.get(REFUSED):
        raise HTTPException(status_code=409, detail=t("subscriptions.err_billing_owner_stripe_answers"))
    if owner == CELERP:
        company = await locked_company(session, company_id)
        state = (await billing.locked_agreement(session, company_id, entity_id, scheduled=False)).state
        changes = _settlement_fields(state, move, made=owner == move["to"])
        await billing.require_mode_consent(session, company_id, actor.id, state, {**state, **changes}, changes)
        if (refused := await billing.bill_refusal(session, company, entity_id, state, changes, actor)) is not None:
            raise refused
    said = {"decided": {"owner": owner, "by": str(actor.id), REFUSED: move[REFUSED]}}
    if owner == move["to"]:
        return await _write_made(session, company_id, entity_id, move, actor.id, said)
    return await _write_unchanged(session, company_id, entity_id, move, actor.id, said)


async def _ended_by(session, company_id, ended: SubscriptionEnded, move: dict) -> bool:
    """Whether Stripe's billing stopped on or before the day the move approved Celerp billing
    from. Past it Stripe billed on, into a period the approved one did not cover, so a takeover
    is not made from that day; with no moment named, the day is not known and it is not made."""
    if ended.ended_at is None:
        return False
    tz = await company_timezone(session, company_id)
    return _stripe_day(ended.ended_at, tz, "end_date") <= date.fromisoformat(move["until"])


async def _settle_move(session, company_id, entity_id: str, move: dict, actor, generation: _Generation, held=None,
                  failure: Exception | None = None, decided: str | None = None) -> dict:
    """The one transition out of moving, inside the change's turn (_owner_turn). Celerp never
    writes to Stripe here: the confirm's one keyed write is all it asks of Stripe, and nothing
    read before a later write could show that write would not overwrite a change made in Stripe
    since. ``failure`` is the confirm's own error, ``held`` Stripe's answer to its write
    (SubscriptionEnded for an ended subscription); otherwise (a retry, the sync, a lost answer)
    Stripe is read. Stripe holding what was approved (_differs) makes the change, unless the
    agreement refuses its write; an ended subscription bills no more, so a takeover is made from
    the boundary day when Stripe's billing stopped by then (_ended_by; otherwise it goes back to
    Stripe, whose end the sync shows with its own day) and a hand-back stays with Celerp. It
    settles back to who billed before, its reason raised, only where Stripe is known not to hold
    the change: the move asked Stripe for no change, the subscription ended, or the keyed write
    was refused before Stripe was asked (StripeRefused, _stripe), so no try of it is in flight;
    any failure once Stripe was asked leaves the outcome unknown.
    Anything else (Stripe answered the write with what the approved change cannot be made from,
    or a read shows Stripe as it was before while a try of the write may still land) keeps it
    moving with its reason recorded on the move (_record_refusal) and raised. So does what Stripe
    holds that may be a change outside the move (_changed_outside: a day of its own, or, read
    afresh, the move's change with no event of Stripe naming the move's keyed write as its
    author, or another request's change since): nothing is settled or written. A read that fails
    leaves it moving and raises: the next retry or sync settles it, and a lasting refusal
    (StripeRefused) is recorded on the move. While one is, a person may say who bills it after
    checking Stripe (``decided``: _write_decided), Stripe not asked. The settlement is the change
    its approver confirmed, written as theirs whoever settles it (a decision as the decider's).
    Commits."""
    actor_id = uuid.UUID(move["by"])
    proj = await billing.locked_agreement(session, company_id, entity_id, scheduled=False)
    sub_id, cancel = proj.state["stripe_subscription_id"], move["cancel"]
    if decided is not None:
        result = await _write_decided(session, company_id, entity_id, move, decided, actor)
        await session.commit()
        return result
    if isinstance(failure, StripeRefused):
        reason = failure
    else:
        if held is None:
            await _unlocked(session, company_id, actor)
            try:
                held = await _stripe(company_id, sub_id, generation, cancel=cancel, request_key=move["request_key"],
                                     preview=True, since=_since(move))
            except SubscriptionEnded as exc:
                held = exc
            except StripeRefused as exc:
                await _record_refusal(session, company_id, entity_id, move, exc)
                raise
            await locked_company(session, company_id)
            proj = await billing.locked_agreement(session, company_id, entity_id, scheduled=False)
            if billing.ownership(proj.state).move != move:
                await session.commit()
                raise failure or HTTPException(status_code=409, detail=t("subscriptions.err_stripe_change_not_applied"))
        if isinstance(held, SubscriptionEnded):
            reason = None if move["to"] == CELERP and await _ended_by(session, company_id, held, move) else HTTPException(
                status_code=409, detail=t("subscriptions.err_stripe_subscription_ended"))
        elif move["held_cancel"] == cancel and (asked_nothing := _cancel_refusal(held, move["to"] == CELERP, cancel)):
            # The move asked Stripe for nothing: the cancellation Stripe holds now refuses it as
            # its preview would, and it settles back as Stripe holds it.
            reason = asked_nothing
        elif outside := _changed_outside(held, move):
            # Stripe does not name the move's own write as what it holds: settling on it would
            # decide for whoever changed it.
            await _record_refusal(session, company_id, entity_id, move, outside)
            raise failure or outside
        else:
            reason = await _differs(session, company_id, proj, move, held)
    if reason is None:
        try:
            result = await _write_made(session, company_id, entity_id, move, actor_id)
            await session.commit()
            return result
        except HTTPException as exc:
            reason = exc
        except Exception:
            # The commit failed or its answer was lost: made if it landed, else left moving.
            await session.rollback()
            if (landed := await find_event_by_idempotency(session, company_id, move["key"])) is None:
                raise
            result = landed.metadata_["result"]
            await session.rollback()
            return result
    if not (isinstance(held, SubscriptionEnded) or move["held_cancel"] == cancel or isinstance(failure, StripeRefused)):
        # Stripe may hold the change, or a try of its write may still land: settling back would
        # leave both billing it, and a write taking it back could overwrite a change made in Stripe
        # since. Kept moving with why, for a person to say who bills it (_write_decided).
        await _record_refusal(session, company_id, entity_id, move, StripeRefused(
            status_code=409, detail=t("subscriptions.err_stripe_change_unsettled")))
        raise (failure or reason) from None
    await _unlocked(session, company_id, actor)
    await locked_company(session, company_id)
    await billing.locked_agreement(session, company_id, entity_id, scheduled=False)
    await _write_unchanged(session, company_id, entity_id, move, actor_id)
    await session.commit()
    raise failure or reason


async def settle_moving(company_id) -> dict[str, Exception]:
    """Settle every change of who bills the company left moving (its confirm cut off, its answer
    lost) from Stripe, at each subscriptions sync, whether or not Stripe
    lists its subscription in that run (a write Stripe never applied leaves the subscription as
    it was, so an incremental pull never lists it): a person who never retries is not left with
    an agreement nothing bills. One that cannot be settled now stays moving for the next sync;
    returns the refusal that kept each such one moving (books locked over its write), by its
    Stripe subscription id, for the sync to list."""
    from celerp.db import SessionLocal

    async with SessionLocal() as session:
        moving = {p.entity_id: p.state["stripe_subscription_id"]
                  for p in await billing.agreements(session, company_id)
                  if billing.ownership(p.state or {}).owner == MOVING}
    if not moving:
        return {}
    generation = _Generation()
    try:
        await generation()
    except HTTPException:
        log.warning("payments wait for a System Recovery restore; the next sync settles who bills %s", moving)
        return {}
    refused = {}
    for entity_id, sub_id in moving.items():
        if (said := await _settle_moving(company_id, entity_id, generation)) is not None:
            refused[sub_id] = said
    return refused


async def _settle_moving(company_id, entity_id: str, generation: _Generation) -> Exception | None:
    """Settle one change left moving; the refusal that keeps it moving when one is named, else None."""
    async with _sync_turn(company_id, entity_id) as session:
        await locked_company(session, company_id)
        proj = await billing.locked_agreement(session, company_id, entity_id, scheduled=False)
        if (move := billing.ownership(proj.state).move) is None:
            await session.commit()
            return None
        try:
            await _settle_move(session, company_id, entity_id, move, None, generation)
        except Exception as exc:
            # Settled back to who billed before (its reason raised), or left moving.
            await session.rollback()
            await locked_company(session, company_id)
            proj = await billing.locked_agreement(session, company_id, entity_id, scheduled=False)
            moving = billing.ownership(proj.state).move
            await session.rollback()
            if moving is None:
                return None
            log.warning("settling the change of who bills %s failed; the next sync asks again", entity_id,
                        exc_info=True)
            # A refusal recorded on the move (_record_refusal) is named with it, on the agreement.
            named = isinstance(exc, (HTTPException, KeyedRefusal)) and not isinstance(exc, StripeRefused)
            return exc if named and not moving.get(REFUSED) else None
        return None


async def settle_now(session, company_id, entity_id: str, *, decided: str | None, shown: str | None,
                     actor) -> dict:
    """Settle the agreement's change of who bills now, inside its turn: Check with Stripe again
    (``decided`` None) asks Stripe as the sync does; while a lasting refusal is recorded on it, a
    person says who bills it instead (STRIPE or CELERP), for the change and refusal they were
    ``shown`` (billing.decision_shown). 409 when no change is moving or it is not the one shown;
    otherwise as _settle_move answers or refuses."""
    async with _owner_turn(session, company_id, entity_id):
        await locked_company(session, company_id)
        proj = await billing.locked_agreement(session, company_id, entity_id, scheduled=False)
        if billing.ownership(proj.state).owner is None:
            raise HTTPException(status_code=404, detail=t("subscriptions.err_not_found"))
        move = billing.ownership(proj.state).move
        if move is None or (decided is not None and shown != billing.decision_shown(move)):
            raise HTTPException(status_code=409, detail=t("subscriptions.err_billing_owner_settled"))
        return await _settle_move(session, company_id, entity_id, move, actor, _Generation(), decided=decided)


async def change_billing_owner(session, company_id, entity_id: str, *, owner: str, mode: str | None,
                               request_key: str, dry_run: bool, binding: str | None, actor) -> dict:
    """Preview (``dry_run``) or confirm who bills an agreement imported from Stripe. Taking over
    has Celerp bill from the end of Stripe's current period in the chosen mode; handing back
    leaves billing by hand. Taking over reads Stripe's terms afresh (_stripe_terms: 409 naming
    the way out unless they are the agreement's). The confirm needs the preview's ``binding``
    (422 without one, 409 when the agreement, Stripe's period end or Stripe's terms moved since),
    records the agreement as moving with the preview it approved, and asks Stripe once (a read
    when Stripe already holds the change); its answer, or Stripe read again when the answer is
    lost, settles it (_settle_move). A refusal before Stripe was asked settles it as Stripe left
    it; any other failure leaves the outcome unknown and the agreement moving. The same ``request_key`` repeats the first
    answer, settling a change still moving under it first. The company lock is never held while
    the relay is asked: changes of who bills one agreement take turns (_owner_turn)."""
    key, generation = f"billing-owner:{entity_id}:{request_key}", _Generation()
    async with _owner_turn(session, company_id, entity_id):
        proj, prior = await _admitted(session, company_id, entity_id, owner, mode, key, actor, generation,
                                      replay=not dry_run)
        if prior is not None:
            return prior
        sub_id, cancel, takeover = proj.state["stripe_subscription_id"], _target(proj.state, owner), owner == CELERP
        tz = await company_timezone(session, company_id)
        await _unlocked(session, company_id, actor)
        held = await _stripe(company_id, sub_id, generation, cancel=cancel, request_key=request_key, preview=True)
        if (refused := _cancel_refusal(held, takeover, cancel)) is not None:
            raise refused
        stop = _stripe_day(held["current_period_end"], tz, "period_end") if takeover else None
        proj, _ = await _admitted(session, company_id, entity_id, owner, mode, key, actor, generation, replay=False)
        if not takeover:
            stop = billing.ownership(proj.state).until
        terms = _stripe_terms(proj.state, held, tz, await company_today(session, company_id)) if takeover else None
        from celerp_subscriptions.stripe_link import cancellation
        shown = await _preview(session, company_id, proj, owner, mode, stop if takeover else None, terms,
                               cancellation(held))
        if dry_run:
            return shown
        if not binding:
            raise HTTPException(status_code=422, detail=t("subscriptions.err_takeover_preview_missing"))
        if binding != shown[BINDING]:
            raise HTTPException(status_code=409, detail=t("subscriptions.err_takeover_preview_differs"))
        move = {"owner": MOVING, "to": owner, "until": stop.isoformat(), "approved": _approved(shown),
                "mode": mode, "key": key, "request_key": request_key, "cancel": cancel,
                "request": request_fingerprint(_request(owner, mode)), "by": str(actor.id),
                "held_cancel": _held_end(held), "started": billing.now_stamp()}
        await billing.write_agreement(session, company_id, entity_id, {"billing_owner": move}, actor.id)
        await session.commit()
        await _unlocked(session, company_id, actor)
        try:
            # Stripe already ending it (or not) as the move needs is read, never written again. The
            # write carries the cancellation this confirm read, which the relay compares with
            # Stripe's just before writing, and when the move began, so its answer names who
            # changed when Stripe ends it since (_changed_outside).
            answer = await _stripe(company_id, sub_id, generation, cancel=cancel, request_key=request_key,
                                   preview=move["held_cancel"] == cancel, since=_since(move),
                                   expected=None if move["held_cancel"] == cancel else {
                                       f: held.get(f) for f in ("cancel_at_period_end", "cancel_at", "current_period_end")})
        except SubscriptionEnded as exc:
            answer = exc
        except Exception as exc:
            # Refused by the relay, or the answer was lost: Stripe is read again (_settle_move).
            await session.rollback()
            await locked_company(session, company_id)
            return await _settle_move(session, company_id, entity_id, move, actor, generation, failure=exc)
        await locked_company(session, company_id)
        return await _settle_move(session, company_id, entity_id, move, actor, generation, held=answer)
