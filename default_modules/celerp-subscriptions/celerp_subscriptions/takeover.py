# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Who bills an agreement imported from a Stripe subscription. Bill from Celerp instead tells
Stripe to end the subscription at its current period end and has Celerp bill every period from
that day (``stripe_until``); handing back, allowed until that day, tells Stripe to run on and
leaves the agreement billed by Stripe again. One call previews (``dry_run``) and confirms: the
preview is bound with the shared preview digest, the mode's checks run before Stripe is asked,
and a write refused after Stripe changed is undone in Stripe."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import date

import httpx
from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from celerp.events.engine import find_event_by_idempotency
from celerp.models.projections import Projection
from celerp.services.business_time import company_timezone, company_today
from celerp.services.company_lock import locked_company
from celerp.services.money import document_line_amount, to_stored_float
from celerp_docs.doc_money import HEADER_MONEY_FIELDS, document_money
from celerp_subscriptions import billing
from celerp_subscriptions.periods import BILLED, Schedule, term_error
from ui.i18n import t

log = logging.getLogger(__name__)

class Bound(BaseModel):
    """Every field of the request that changes what the confirm writes, beside the agreement's
    version: the preview digest covers these."""
    owner: str
    mode: str | None
    stop_date: str | None
    terms: dict | None


async def _stripe(company_id, sub_id: str, *, cancel: bool, request_key: str, preview: bool,
                  undo: bool = False) -> dict:
    """Ask the relay to set whether the Stripe subscription ends at its current period end (a
    preview only reads), admitted as every payment of the company is; what Stripe holds after
    it, read afresh by the relay: the end of the current period (epoch seconds) and whether it
    ends there. Any other answer, or none, raises the HTTPException naming its cause (409 while
    payments wait for a System Recovery restore)."""
    from celerp.connectors.stripe import _PAUSED_CODES, RELAY_REFUSED, set_cancel_at_period_end
    from celerp.services.payments import CheckoutPaused

    try:
        resp = await set_cancel_at_period_end(sub_id, company_id=str(company_id), cancel=cancel,
                                              request_key=request_key, preview=preview, undo=undo)
    except CheckoutPaused as exc:
        raise HTTPException(status_code=409, detail=t("subscriptions.err_stripe_paused")) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=t("error.connector_sync_error", service="Stripe",
                                                      detail=type(exc).__name__)) from exc
    if resp.status_code == 200:
        return resp.json()
    detail = _detail(resp)
    if resp.status_code == 402:
        raise HTTPException(status_code=402, detail=t("connectors.connect_lapsed", service="Stripe"))
    if resp.status_code == 409 and detail.get("code") in _PAUSED_CODES:
        raise HTTPException(status_code=409, detail=t("subscriptions.err_stripe_paused"))
    if resp.status_code == 409 and detail.get("code") == "subscription_ended":
        raise HTTPException(status_code=409, detail=t("subscriptions.err_stripe_subscription_ended"))
    if resp.status_code == 409 and detail.get("code") == "period_ends_differ":
        raise HTTPException(status_code=409, detail=t("subscriptions.err_stripe_period_ends_differ"))
    if resp.status_code == 409 and detail.get("code") in RELAY_REFUSED:
        raise HTTPException(status_code=409, detail=t(RELAY_REFUSED[detail["code"]]))
    if detail.get("code") == "change_not_applied":
        raise HTTPException(status_code=409, detail=t("subscriptions.err_stripe_change_not_applied"))
    raise HTTPException(status_code=502, detail=t("error.connector_sync_error", service="Stripe", detail=(
        detail.get("message") or str(_body(resp).get("detail") or f"Stripe answered {resp.status_code}"))))


def _body(resp: httpx.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _detail(resp: httpx.Response) -> dict:
    detail = _body(resp).get("detail")
    return detail if isinstance(detail, dict) else {}


async def _celerp_bill_in_stripe_period(session, company_id, state: dict) -> bool:
    """Celerp holds a bill in a period from ``stripe_until`` on: one handing back gives Stripe."""
    schedule = Schedule.from_state(state)
    first = billing.first_celerp_period(schedule, date.fromisoformat(str(state["stripe_until"])))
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
    bill (billing.bill_refusal, as every door that chooses how an agreement bills asks)."""
    company_id = company.id
    state = proj.state
    if not state.get("stripe_subscription_id"):
        raise HTTPException(status_code=404, detail=t("subscriptions.err_not_found"))
    billing.refuse_unscheduled(state, proj.entity_id)
    if owner == "celerp":
        if state.get("stripe_until"):
            raise HTTPException(status_code=409, detail=t("subscriptions.err_takeover_made"))
        if (exc := term_error("generation_mode", mode)) is not None:
            raise billing.schedule_refusal(422, exc) from exc
        # Stripe names the day only once asked; today stands in for it, as no check reads the day.
        changes = {"generation_mode": mode, "stripe_until": (await company_today(session, company_id)).isoformat()}
        await billing.require_mode_consent(session, company_id, actor.id, state, {**state, **changes}, changes)
        if (refused := await billing.bill_refusal(session, company, proj.entity_id, state, changes, actor)) is not None:
            raise refused
        await session.refresh(proj)
        return
    if (refused := await hand_back_refusal(session, company_id, state)) is not None:
        raise refused


async def hand_back_refusal(session, company_id, state: dict) -> HTTPException | None:
    """Why billing cannot go back to Stripe now (the 409 to raise), or None when it can: only
    before ``stripe_until`` and while Celerp holds no bill in a period from it. Every door
    that offers a hand-back (the confirm, its preview, a sync notice) asks here."""
    until = state.get("stripe_until")
    if not until or date.fromisoformat(str(until)) <= await company_today(session, company_id):
        return HTTPException(status_code=409, detail=t("subscriptions.err_hand_back_closed"))
    if await _celerp_bill_in_stripe_period(session, company_id, state):
        return HTTPException(status_code=409, detail=t("subscriptions.err_celerp_billed_stripe_period"))
    return None


_TERMS_DIFFER = {"schedule": "subscriptions.err_takeover_schedule_differs",
                 "lines": "subscriptions.err_takeover_terms_differ"}


def _stripe_terms(state: dict, held: dict) -> dict:
    """The terms Stripe holds for the agreement, read afresh with the relay's answer (its
    currency and every item), as the preview shows and binds them: refused (409 naming the way
    out) unless they are the agreement's, so Celerp never takes over billing on terms Stripe no
    longer charges."""
    from celerp_docs.doc_service import StripeListed
    from celerp_subscriptions.stripe_link import priced, stripe_terms, terms_differ

    if not isinstance(held.get("items"), list):
        raise HTTPException(status_code=502, detail=t("error.connector_sync_error", service="Stripe",
                                                      detail="the answer holds no subscription items"))
    try:
        terms = stripe_terms({"currency": held.get("currency"), "items": {"data": held["items"], "has_more": False}})
    except StripeListed as exc:
        raise HTTPException(status_code=409, detail=t(_TERMS_DIFFER["schedule"])) from exc
    if (differ := terms_differ(state, terms)) is not None:
        raise HTTPException(status_code=409, detail=t(_TERMS_DIFFER[differ]))
    return {**terms["schedule"], "currency": terms["currency"], "lines": priced(terms["line_items"])}


async def _preview(session, company_id, proj: Projection, owner: str, mode: str | None, stop_date: date | None,
                   terms: dict | None) -> dict:
    """What the confirm writes: the day Celerp bills from and the lines (each with its amount),
    tax and total of the first period it bills in the agreement's currency (none when handing
    back), with Stripe's terms they were checked against (_stripe_terms), bound with the shared
    preview digest."""
    from celerp_docs import routes as docs_routes

    shown = {"owner": owner, "mode": mode, "stop_date": stop_date.isoformat() if stop_date else None,
             "first_period": None, "lines": [], "tax": None, "total": None, "currency": None, "terms": terms}
    if stop_date is not None:
        state = proj.state
        schedule = Schedule.from_state(state)
        k = billing.first_celerp_period(schedule, stop_date)
        company = await locked_company(session, company_id)
        currency = billing.agreement_currency(state, company)
        lines = billing.period_lines(state, schedule, k, currency)
        money_inputs = {f: state[f] for f in HEADER_MONEY_FIELDS if f in state}
        money = document_money({**money_inputs, "currency": currency}, lines, currency, keep_unrated_tax=True)
        shown |= {"first_period": {"period_index": k, "start": schedule.start(k).isoformat(),
                                   "end": schedule.service_end(k).isoformat()},
                  "lines": [{**li, "amount": to_stored_float(document_line_amount(li, currency) or 0)} for li in lines],
                  "tax": money["tax"], "total": money["total"], "currency": currency}
    shown["binding"] = docs_routes.preview_binding([proj], Bound(owner=owner, mode=mode, stop_date=shown["stop_date"],
                                                                              terms=terms))
    return shown


@asynccontextmanager
async def _owner_turn(session, company_id, entity_id: str):
    """One change of who bills the agreement at a time, the company lock left free meanwhile: an
    advisory lock on a connection of its own, held until its transaction ends with the block."""
    bind = session.bind
    async with (bind if isinstance(bind, AsyncEngine) else bind.engine).begin() as conn:
        await conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                           {"k": f"billing-owner:{company_id}:{entity_id}"})
        yield


async def _unlocked(session, actor) -> None:
    """End the transaction, freeing the company lock before the relay is asked and dropping
    anything staged; the request's user, expired with it, is read again."""
    await session.rollback()
    if actor in session:
        await session.refresh(actor)


async def _admitted(session, company_id, entity_id: str, owner: str, mode: str | None, key: str,
                    actor, *, replay: bool) -> tuple[Projection | None, dict | None]:
    """Under the company lock: the first answer of the same request (``replay``), else the
    agreement as committed, past the refusals made before Stripe is asked. A request whose
    change Stripe was left without (``billing_owner_change``) is refused as Stripe not holding it
    (409): Stripe applies a request key once. One that asked Stripe for what it held already is
    made again, as its write under the key changes nothing in Stripe."""
    company = await locked_company(session, company_id)
    if replay and (prior := await find_event_by_idempotency(session, company_id, key)) is not None:
        return None, prior.metadata_["result"]
    proj = await billing.locked_agreement(session, company_id, entity_id, scheduled=False)
    change = proj.state.get("billing_owner_change") or {}
    if (replay and change.get("key") == key and change.get("state") == "unchanged"
            and change.get("held_cancel") != change.get("cancel")):
        raise HTTPException(status_code=409, detail=t("subscriptions.err_stripe_change_not_applied"))
    await _refuse(session, company, proj, owner, mode, actor)
    return proj, None


def _stripe_day(end: int, tz) -> date:
    from celerp_docs.doc_service import _stripe_day as day
    return date.fromisoformat(day(end, tz, "period end"))


async def _write_final(session, company_id, entity_id: str, owner: str, mode: str | None, stop: date | None,
                       marker: dict, actor_id) -> dict:
    """Write the agreement's change once Stripe holds the new owner, under the confirm's key, with
    the change of who bills marked done in the same event, and return the answer."""
    result = {"owner": owner, "stripe_until": stop.isoformat() if stop else None,
              "generation_mode": mode if owner == "celerp" else "manual_due"}
    done = {**marker, "state": "done"}
    if owner == "celerp":
        await billing.write_agreement(session, company_id, entity_id,
                                      {"stripe_until": result["stripe_until"], "generation_mode": mode,
                                       "billing_owner_change": done},
                                      actor_id, key=marker["key"], metadata={"result": result})
    else:
        await billing.write_agreement(session, company_id, entity_id,
                                      {"generation_mode": "manual_due", "billing_owner_change": done},
                                      actor_id, drop=("stripe_until",), key=marker["key"], metadata={"result": result})
    return result


async def _mark(session, company_id, entity_id: str, marker: dict, state: str, actor_id) -> None:
    """Record the change of who bills in ``state`` and commit it."""
    await locked_company(session, company_id)
    await billing.write_agreement(session, company_id, entity_id,
                                  {"billing_owner_change": {**marker, "state": state}}, actor_id)
    await session.commit()


async def _reconciled(session, company_id, entity_id: str, actor, actor_id) -> None:
    """Settle a change of who bills that an earlier confirm left asked of Stripe with no outcome
    recorded (the process ended or the request was cancelled between Stripe's write and the
    commit): Stripe is read, never written. When Stripe holds what the change asked, whether or
    not it held it already before, the change is recorded as made, under that confirm's key (so
    its retry answers as the first try would), with Stripe's current period end; otherwise it is
    recorded as Stripe left as it was. Stripe unreadable refuses the turn (its HTTPException),
    the change left asked."""
    await locked_company(session, company_id)
    proj = await billing.locked_agreement(session, company_id, entity_id, scheduled=False)
    marker = proj.state.get("billing_owner_change") or {}
    if marker.get("state") != "started":
        return
    sub_id = proj.state["stripe_subscription_id"]
    tz = await company_timezone(session, company_id)
    await _unlocked(session, actor)
    held = await _stripe(company_id, sub_id, cancel=marker["cancel"],
                         request_key=marker["request_key"], preview=True)
    if bool(held.get("cancel_at_period_end")) != marker["cancel"]:
        await _mark(session, company_id, entity_id, marker, "unchanged", actor_id)
        return
    stop = _stripe_day(held["current_period_end"], tz) if marker["cancel"] else None
    await locked_company(session, company_id)
    await _write_final(session, company_id, entity_id, marker["owner"], marker["mode"], stop, marker, actor_id)
    await session.commit()


async def change_billing_owner(session, company_id, entity_id: str, *, owner: str, mode: str | None,
                               request_key: str, dry_run: bool, binding: str | None, actor) -> dict:
    """Preview (``dry_run``) or confirm who bills an agreement imported from Stripe. Taking over
    sets ``stripe_until`` to the end of Stripe's current period and the chosen mode; handing back
    drops it and leaves billing by hand. Taking over reads Stripe's terms afresh (_stripe_terms:
    409 naming the way out unless they are the agreement's). The confirm needs the preview's
    ``binding`` (422 without one, 409 when the agreement, Stripe's period end or Stripe's terms
    moved since) and asks Stripe once; a
    Stripe write whose answer is refused or lost, or a write or commit refused after it, is
    undone in Stripe after every try of it (an undo that fails leaves the Stripe end
    listed by the next sync), so the confirm commits here. The same ``request_key`` repeats the
    first answer. The company lock is never held while the relay is asked: changes of who bills
    one agreement take turns (_owner_turn), and the agreement is read again under the lock after
    each answer, so a change made meanwhile refuses the confirm (409) and undoes its Stripe write.
    The change is recorded on the agreement before Stripe is asked (``billing_owner_change``),
    so a confirm cut off between Stripe's write and its commit is settled from Stripe at the
    next turn (_reconciled), and a commit whose answer was lost but which landed is kept, never
    undone in Stripe."""
    key, actor_id = f"billing-owner:{entity_id}:{request_key}", actor.id
    async with _owner_turn(session, company_id, entity_id):
        await _reconciled(session, company_id, entity_id, actor, actor_id)
        proj, prior = await _admitted(session, company_id, entity_id, owner, mode, key, actor, replay=not dry_run)
        if prior is not None:
            return prior
        sub_id, cancel = proj.state["stripe_subscription_id"], owner == "celerp"
        tz = await company_timezone(session, company_id)
        await _unlocked(session, actor)

        def day(end: int) -> date | None:
            return _stripe_day(end, tz) if cancel else None

        held = await _stripe(company_id, sub_id, cancel=cancel, request_key=request_key, preview=True)
        stop = day(held["current_period_end"])
        proj, _ = await _admitted(session, company_id, entity_id, owner, mode, key, actor, replay=False)
        terms = _stripe_terms(proj.state, held) if cancel else None
        shown = await _preview(session, company_id, proj, owner, mode, stop, terms)
        if dry_run:
            return shown
        if not binding:
            raise HTTPException(status_code=422, detail=t("subscriptions.err_takeover_preview_missing"))
        if binding != shown["binding"]:
            raise HTTPException(status_code=409, detail=t("subscriptions.err_takeover_preview_differs"))
        marker = {"key": key, "request_key": request_key, "owner": owner, "mode": mode, "cancel": cancel,
                  "held_cancel": bool(held.get("cancel_at_period_end"))}
        await billing.write_agreement(session, company_id, entity_id,
                                      {"billing_owner_change": {**marker, "state": "started"}}, actor_id)
        # Bound again past that write of its own, so only a change made by someone else refuses.
        binding = (await _preview(session, company_id, await billing.locked_agreement(
            session, company_id, entity_id, scheduled=False), owner, mode, stop, terms))["binding"]
        await session.commit()
        try:
            # Inside the undo: Stripe may have applied a write whose answer is refused or lost.
            answer = await _stripe(company_id, sub_id, cancel=cancel, request_key=request_key, preview=False)
            if day(answer["current_period_end"]) != stop:
                raise HTTPException(status_code=409, detail=t("subscriptions.err_takeover_preview_differs"))
            proj, _ = await _admitted(session, company_id, entity_id, owner, mode, key, actor, replay=False)
            now = _stripe_terms(proj.state, answer) if cancel else None
            if (await _preview(session, company_id, proj, owner, mode, stop, now))["binding"] != binding:
                raise HTTPException(status_code=409, detail=t("subscriptions.err_takeover_preview_differs"))
            result = await _write_final(session, company_id, entity_id, owner, mode, stop, marker, actor_id)
            await session.commit()
        except Exception:
            # The company lock freed first; nothing read here may fail ahead of the undo.
            await session.rollback()
            # A commit whose answer was lost may have landed: then the change stands, not undone.
            # Failing to tell leaves the change asked, for the next turn to settle from Stripe.
            if (landed := await find_event_by_idempotency(session, company_id, key)) is not None:
                landed = landed.metadata_["result"]
                await session.rollback()
                return landed
            # Back to what Stripe held at the preview; nothing to undo when the write changed nothing.
            undone = True
            if marker["held_cancel"] != cancel:
                try:
                    await _stripe(company_id, sub_id, cancel=not cancel, request_key=request_key, preview=False,
                                  undo=True)
                except Exception:
                    # Left asked: the next turn settles it from Stripe (_reconciled), and the next
                    # sync lists a Stripe end Celerp does not bill after (stripe_link._follow).
                    undone = False
                    log.warning("undoing the Stripe change on %s failed", sub_id, exc_info=True)
            if undone:
                await _mark(session, company_id, entity_id, marker, "unchanged", actor_id)
            raise
    return result
