# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Stripe subscriptions as agreements Stripe bills. Each single-interval subscription is one
agreement keyed by its ``stripe_subscription_id``; while Stripe bills it, its status and an
end-of-period cancel follow Stripe, and every Stripe invoice of it is placed on the period it
bills (anything that fits no open period waits in history review). Once Celerp takes the
billing over (billing.ownership), nothing of Stripe's is followed again; who bills it on which
day is only a notice (overlap). A change of who bills left moving is settled from Stripe by the
sync (takeover.settle_moving). Every agreement change goes through write_agreement."""
from __future__ import annotations

import uuid
from datetime import date, timedelta

from sqlalchemy import select

from celerp.models.projections import Projection
from celerp.services.doc_balance import amount_due
from celerp.services.money import to_float, CURRENCY
from celerp_subscriptions.billing import CELERP, MOVING, doc_state, ownership, periods_of, write_agreement
from celerp_subscriptions.periods import BILLED, Schedule
from celerp.connectors.base import CREATED
from celerp.events.types import EventType
from celerp_subscriptions.metrics import SALES

UNMAPPABLE = "connectors.stripe_unmappable"
PRICE_CURRENCY = "connectors.stripe_price_currency"

# Stripe's (interval, interval_count) as an agreement's frequency; a day count is custom.
_FREQUENCIES = {("month", 1): "monthly", ("month", 3): "quarterly", ("month", 12): "annually",
                ("year", 1): "annually", ("week", 1): "weekly", ("week", 2): "biweekly"}


# The subscription statuses under which Stripe charges its periods (a trial is a modifier of
# its own), and the final ones, after which it charges none. Any other (paused, unpaid,
# incomplete) charges nothing until the customer or the business acts in Stripe.
BILLING_STATUSES = frozenset({"active", "past_due", "trialing"})
_ENDED_STATUSES = frozenset({"canceled", "incomplete_expired"})


def _status(sub: dict) -> str:
    """The agreement status of a subscription's Stripe status: active only while Stripe charges
    its periods, cancelled once it ended, else paused."""
    held = sub.get("status")
    return "active" if held in BILLING_STATUSES else "cancelled" if held in _ENDED_STATUSES else "paused"


def _schedule_terms(sub: dict) -> dict:
    """The frequency fields of a subscription's one licensed price, or StripeListed: a
    subscription whose body embeds only the first page of its items is never read as
    holding just those."""
    from celerp.connectors.stripe import LIST_IN_PART
    from celerp_docs.doc_service import StripeListed

    if (sub.get("items") or {}).get("has_more"):
        raise StripeListed(LIST_IN_PART)
    items = (sub.get("items") or {}).get("data") or []
    recurring = ((items[0].get("price") or {}).get("recurring") or {}) if len(items) == 1 else {}
    interval, count = recurring.get("interval"), recurring.get("interval_count")
    if recurring.get("usage_type") != "licensed" or type(count) is not int or count < 1:
        raise StripeListed(UNMAPPABLE)
    if (interval, count) in _FREQUENCIES:
        return {"frequency": _FREQUENCIES[(interval, count)]}
    if interval == "day":
        return {"frequency": "custom", "custom_interval_days": count}
    raise StripeListed(UNMAPPABLE)


def _lines(sub: dict, currency: str) -> list[dict]:
    """One line per item at what Stripe charges for it a period in the subscription's
    ``currency``: a package price (``transform_quantity``) charges its unit amount per package
    of ``divide_by``, rounded as the price says, so the line counts packages. StripeListed for a
    package Stripe cannot hold, and for a price in another currency: its unit amount is not what
    Stripe bills in this one."""
    from celerp.services.money import to_stored_float
    from celerp_docs.doc_service import StripeListed, _stripe_money

    lines = []
    for item in sub["items"]["data"]:
        price = item.get("price") or {}
        product = price.get("product")
        name = (product.get("name") if isinstance(product, dict) else None) or price.get("nickname") or price.get("id") or ""
        if str(price.get(CURRENCY) or "").upper() != currency:
            raise StripeListed(PRICE_CURRENCY)
        qty = item.get("quantity") if item.get("quantity") is not None else 1
        if (pack := price.get("transform_quantity")) is not None:
            size = pack.get("divide_by") if isinstance(pack, dict) else None
            if type(size) is not int or size < 1 or type(qty) is not int or pack.get("round") not in ("up", "down"):
                raise StripeListed(UNMAPPABLE)
            qty = -(-qty // size) if pack["round"] == "up" else qty // size
        lines.append({"line_id": str(uuid.uuid4()), "name": name, "description": name, "quantity": qty,
                      "unit_price": to_stored_float(_stripe_money(price.get("unit_amount"), currency))})
    return lines


def _modifiers(sub: dict) -> list[str]:
    """What Stripe changes in what a period of ``sub`` charges beyond its lines, by name, in
    MODIFIERS order: a discount or coupon (on the subscription, an item or its customer), tax (rates on the
    subscription or an item, or automatic tax), a trial that is not over before the current
    period starts, an update waiting for payment, and a subscription schedule."""
    items = (sub.get("items") or {}).get("data") or []
    start = min((i.get("current_period_start") for i in items if type(i.get("current_period_start")) is int),
                default=0)
    customer = sub.get("customer") if isinstance(sub.get("customer"), dict) else {}
    held = {"discount": bool(sub.get("discounts") or sub.get("discount") or any(i.get("discounts") for i in items)
                             or customer.get("discount")),
            "tax": bool(sub.get("default_tax_rates") or (sub.get("automatic_tax") or {}).get("enabled")
                        or any(i.get("tax_rates") for i in items)),
            "trial": type(sub.get("trial_end")) is int and sub["trial_end"] > start,
            "pending_update": bool(sub.get("pending_update")),
            "stripe_schedule": bool(sub.get("schedule"))}
    return [m for m in MODIFIERS if held[m]]


# Every commercial modifier Stripe can apply to a subscription (_modifiers). Celerp mirrors none.
MODIFIERS = ("discount", "tax", "trial", "pending_update", "stripe_schedule")
# The subscription fields that change when or whether Stripe bills its periods, whatever their
# lines charge: collection paused (any behaviour), invoicing early at a usage threshold, and
# invoicing pending items on an interval of their own. Celerp mirrors none.
BILLING_BEHAVIOURS = ("pause_collection", "billing_thresholds", "pending_invoice_item_interval")


def _period_items(sub: dict) -> list[dict]:
    """``sub``'s items, as Stripe embeds them or as the relay's answer lists them."""
    items = sub.get("items")
    return items if isinstance(items, list) else (items or {}).get("data") or []


def cancellation(sub: dict) -> dict:
    """When Stripe ends ``sub``, normalised: the current period end (``period_end``) and the moment
    it ends (``ends_at``: its cancellation date, else the period end when it cancels at the period
    end, else None). Stripe holds an end-of-period cancel as the flag, as a cancellation date at
    that end, or both: each is the same decision."""
    end = sub.get("current_period_end") or next((i.get("current_period_end") for i in _period_items(sub)), None)
    return {"period_end": end, "ends_at": sub.get("cancel_at") or (end if sub.get("cancel_at_period_end") else None)}


def custom_cancel(sub: dict) -> bool:
    """Whether Stripe ends ``sub`` on a day of its own rather than at the end of its current
    period (cancellation)."""
    ends_at = cancellation(sub)["ends_at"]
    return ends_at is not None and ends_at not in {
        sub.get("current_period_end"), *(i.get("current_period_end") for i in _period_items(sub))}


def _billing(sub: dict) -> list[str]:
    """What changes when or whether Stripe bills ``sub``'s periods, by name: a status it does
    not bill under ("status"), a cancellation on a day of its own (custom_cancel: "cancel_at"),
    then each billing behaviour it holds."""
    return ([*(["status"] if sub.get("status") not in BILLING_STATUSES else []), *(["cancel_at"] if custom_cancel(sub) else []),
             *(f for f in BILLING_BEHAVIOURS if sub.get(f))])


def stripe_terms(sub: dict) -> dict:
    """The terms Celerp bills an imported subscription on, as Stripe holds them: its schedule
    (the frequency fields), its currency, its lines, the commercial modifiers Stripe applies
    to them (_modifiers) and what changes when or whether it bills (_billing). StripeListed
    when they cannot be read."""
    from celerp_docs.doc_service import _stripe_currency, _stripe_refusals_listed

    with _stripe_refusals_listed():
        code = _stripe_currency(sub, "subscription")
        return {"schedule": _schedule_terms(sub), CURRENCY: code, "line_items": _lines(sub, code),
                "modifiers": _modifiers(sub), "billing": _billing(sub)}


def priced(lines) -> list[list[float]]:
    """What each line charges (quantity, unit price), in one order: the lines' commercial terms."""
    return sorted([float(li.get("quantity") or 0), to_float(li.get("unit_price") or 0)]
                  for li in lines or [] if isinstance(li, dict))


def terms_differ(state: dict, terms: dict) -> str | None:
    """Where the agreement's terms are not Stripe's ``terms`` (stripe_terms): "schedule" (its
    frequency fields or currency), "lines" (what a line charges), the first of _billing
    or commercial modifier (MODIFIERS) Stripe applies (an agreement holds
    none), or None when they are the same."""
    if any(state.get(k) != v for k, v in terms["schedule"].items()) or state.get(CURRENCY) != terms[CURRENCY]:
        return "schedule"
    if priced(state.get("line_items")) != priced(terms["line_items"]):
        return "lines"
    return next(iter([*terms["billing"], *terms["modifiers"]]), None)


def _ends(sub: dict, tz, today: date) -> date | None:
    """The day Stripe's billing stops: the day it ended or ends (``today`` when Stripe
    names no day), else the day after the period an end-of-period cancel keeps; None while it
    runs on."""
    from celerp_docs.doc_service import _stripe_day

    if sub.get("status") in _ENDED_STATUSES:
        moment = sub.get("ended_at") or sub.get("canceled_at")
        return _stripe_day(moment, tz, "end_date") if moment else today
    if sub.get("cancel_at"):
        return _stripe_day(sub["cancel_at"], tz, "cancel_date")
    if sub.get("cancel_at_period_end"):
        end = sub["items"]["data"][0].get("current_period_end")
        return _stripe_day(end, tz, "period_end")
    return None


def last_period(schedule: Schedule, sub: dict, ends: date | None) -> int | None:
    """The agreement's last period as Stripe's end keeps it: the period holding the day before
    ``ends`` (_ends), the day Stripe's billing stops; None while Stripe bills on, or once the
    subscription ended (its status says so). The sync (_follow) and a takeover (_stripe_terms)
    both carry this one value."""
    if ends is None or sub.get("status") in _ENDED_STATUSES:
        return None
    return schedule.current(ends - timedelta(days=1))


async def upsert_agreement_from_stripe(company_id: str, sub: dict) -> tuple[str, str | None]:
    """Import one Stripe subscription as the agreement Stripe bills, or keep the one imported
    in step, as (outcome, notice): a notice is a line a person should read (a cancel inside a
    period, or a Stripe end before Celerp takes the billing over). A new agreement takes the
    places of the invoices already imported for it. One that cannot be imported raises
    StripeListed with its reason and writes nothing. Idempotency: stripe:subscription:{id}."""
    from celerp.db import SessionLocal
    from celerp.events.engine import emit_event
    from celerp.services.business_time import company_timezone, company_today
    from celerp.services.money import to_stored_float
    from celerp_docs.doc_money import document_money
    from celerp.services.company_lock import locked_company
    from celerp_docs.doc_service import _owner_actor, _stripe_day, _stripe_refusals_listed
    from celerp_docs.sequences import claim_number, draft_counter

    sub_id = str(sub["id"])
    idem_key = f"stripe:subscription:{sub_id}"
    entity_id = f"doc:{idem_key}"
    cid = uuid.UUID(str(company_id))
    terms = stripe_terms(sub)
    contact_id = None
    cust = sub.get("customer")
    if isinstance(cust, str):
        cust = {"id": cust}
    if isinstance(cust, dict) and cust.get("id"):
        from celerp_contacts.services import upsert_contact_from_stripe
        _, contact_id = await upsert_contact_from_stripe(str(cid), cust, sub)
    with _stripe_refusals_listed():
        async with SessionLocal() as session:
            # The company first (loaded under its lock: numbering changes its settings), then the row.
            company = await locked_company(session, cid)
            existing = await session.get(Projection, {"company_id": cid, "entity_id": entity_id}, with_for_update=True)
            tz = await company_timezone(session, cid)
            today = await company_today(session, cid)
            ends = _ends(sub, tz, today)
            if existing is None:
                code, lines = terms[CURRENCY], terms["line_items"]
                anchor = _stripe_day(sub.get("billing_cycle_anchor"), tz, "billing_date").isoformat()
                money = document_money({}, lines, code, keep_unrated_tax=True)
                ref = await claim_number(session, company, draft_counter(SALES, company.settings or {}))
                contact = (await session.get(Projection, {"company_id": cid, "entity_id": contact_id})) if contact_id else None
                data = {"doc_type": SALES, "ref_id": ref, "contact_id": contact_id,
                        "contact_name": ((contact.state or {}).get("name") if contact is not None else None) or sub_id,
                        "line_items": lines, CURRENCY: code, **money, "amount_paid": 0.0,
                        "amount_outstanding": to_stored_float(amount_due(money)), "issue_date": anchor,
                        "start_date": anchor, "anchor_date": anchor, **terms["schedule"], "billing_timing": "advance",
                        "generation_mode": "manual_due", "status": _status(sub), "stripe_subscription_id": sub_id}
                actor = await _owner_actor(session, cid, "the Stripe subscription")
                await emit_event(session, company_id=cid, entity_id=entity_id, entity_type="doc", event_type=EventType.DOC_CREATED,
                                 data=data, actor_id=actor.id, location_id=None, source="subscription",
                                 idempotency_key=idem_key)
                await session.flush()
                row = await session.get(Projection, {"company_id": cid, "entity_id": entity_id})
                _, notice = await _follow(session, cid, row, sub, terms, ends, today)
                await place_stripe_invoices(session, cid, entity_id)
                await session.commit()
                return CREATED, notice
            outcome, notice = await _follow(session, cid, existing, sub, terms, ends, today)
            await session.commit()
    return outcome, notice


def overlap(until: date, ends: date | None, today: date) -> str:
    """Who bills an agreement Celerp bills from ``until`` while Stripe's billing of it stops on
    ``ends`` (None while it runs on), as read on ``today``: "clean" (Stripe stops on that day),
    "gap" (Stripe stops before it: nobody bills between), "ahead" (before that day, Stripe would
    bill past it), "both" (from that day on, Stripe still bills too) or "ended" (Stripe billed
    past that day and has stopped). Every notice about it is built from this one state."""
    if ends == until:
        return "clean"
    if ends is not None and ends < until:
        return "gap"
    if ends is not None and ends <= today:
        return "ended"
    return "ahead" if today < until else "both"


# The notice while Stripe and Celerp both bill an agreement (Stripe ahead of the day Celerp bills
# from, or past it), by whether Keep billing in Stripe is admitted; and the one for Stripe's own
# end, by whether it falls inside a billing period.
_BOTH_BILL = {("ahead", False): "subscriptions.stripe_notice_ahead",
              ("ahead", True): "subscriptions.stripe_notice_ahead_keep",
              ("both", False): "subscriptions.stripe_notice_both",
              ("both", True): "subscriptions.stripe_notice_both_keep"}
_STRIPE_ENDS = {True: "subscriptions.stripe_notice_cancel_inside", False: "subscriptions.stripe_notice_stops"}


async def _overlap_notice(session, cid, row, ends: date | None, today: date) -> tuple[str, dict | None]:
    """The sync's notice for an agreement Celerp took over (billing.ownership), from its overlap
    state, naming only steps that work in it: Keep billing in Stripe while the hand-back is
    admitted (takeover.hand_back_refusal), and the Stripe change that leaves one side billing.
    Stripe having billed past the day and stopped is recorded once as ``stripe_ended`` and said
    with that write only. Returns (outcome, notice), the notice a keyed refusal the connector
    card reads in the reader's language."""
    from celerp.accounting_roles import catalog_refusal
    from celerp_subscriptions.takeover import hand_back_refusal

    state = row.state
    label = state.get("ref_id") or row.entity_id
    until = ownership(state).until
    match overlap(until, ends, today):
        case "clean":
            return "noop", None
        case "gap":
            return "noop", catalog_refusal("subscriptions.stripe_notice_gap", label=label, ends=ends, until=until)
        case "ended":
            before = row.version
            await write_agreement(session, cid, row.entity_id, {"stripe_ended": ends.isoformat()}, None)
            await session.flush()
            await session.refresh(row)
            if row.version == before:
                return "noop", None
            return "updated", catalog_refusal("subscriptions.stripe_notice_ended", label=label, ends=ends, until=until)
        case "ahead":
            both = "ahead"
        case _:
            both = "both"
    keep = await hand_back_refusal(session, cid, state) is None
    return "noop", catalog_refusal(_BOTH_BILL[both, keep], label=label, until=until)


async def _follow(session, cid, row, sub: dict, terms: dict, ends: date | None,
                  today: date) -> tuple[str, dict | None]:
    """Keep an imported agreement in step with its Stripe subscription while Stripe bills it:
    its status, its lines when Stripe charges other prices or quantities (``terms``,
    stripe_terms), and the last period a Stripe end keeps, with a notice (a cancel inside a period
    keeps the period holding it; one at a period's end names the day nothing bills from). A
    schedule or currency Stripe changed is not followed: taking the billing over refuses it. Once
    Celerp bills it (billing.ownership), only the notice of who bills it (_overlap_notice); while
    a change of who bills is moving, nothing (its settling reads Stripe itself, settle_moving).
    Returns (outcome, notice), the notice a keyed refusal."""
    from celerp.accounting_roles import catalog_refusal

    state = row.state or {}
    label = state.get("ref_id") or row.entity_id
    owner = ownership(state).owner
    if owner == MOVING:
        return "noop", None
    if owner == CELERP:
        return await _overlap_notice(session, cid, row, ends, today)
    schedule = Schedule.from_state(state)
    notice = None
    if (last := last_period(schedule, sub, ends)) is not None:
        inside = schedule.start(schedule.current(ends)) != ends
        notice = catalog_refusal(_STRIPE_ENDS[inside], label=label, ends=ends)
    changes = {"status": _status(sub), "cancel_at_period_end": last}
    from celerp_docs.doc_money import document_money, figures_from_lines

    if terms_differ(state, terms) == "lines" and figures_from_lines(terms["line_items"], state.get("line_items")):
        from celerp.services.money import to_stored_float

        money = document_money({}, terms["line_items"], terms[CURRENCY], keep_unrated_tax=True)
        changes |= {"line_items": terms["line_items"], **money, "amount_outstanding": to_stored_float(amount_due(money))}
    before = row.version
    await write_agreement(session, cid, row.entity_id, changes, None)
    await session.flush()
    await session.refresh(row)
    return ("updated" if row.version != before else "noop"), notice


async def place_stripe_invoices(session, company_id, agreement_id: str) -> None:
    """Place each imported Stripe invoice of the agreement's subscription that is not placed
    yet: on the period its service covers from its first day to its last, while that period is
    open, stamped with the agreement and period as a bill the agreement issues is; otherwise it
    waits in history review (a period it starts, covered in part or already claimed, is its
    candidate). Caller
    holds the locks and commits."""
    from celerp_docs.doc_service import link_stripe_invoice

    agreement = await doc_state(session, company_id, agreement_id) or {}
    sub_id = agreement.get("stripe_subscription_id")
    if not sub_id:
        return
    schedule = Schedule.from_state(agreement)
    periods = periods_of(agreement)
    review = list(agreement.get("history_review") or [])
    waiting = {r.get("doc_id") for r in review}
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "doc",
        Projection.state["stripe_subscription_id"].as_string() == sub_id,
        Projection.state["doc_type"].as_string() == "invoice",
    ).order_by(Projection.entity_id))).scalars().all()
    for row in sorted(rows, key=lambda r: str((r.state or {}).get("issue_date") or "")):
        doc = row.state or {}
        if doc.get("source_agreement") or row.entity_id in waiting:
            continue
        starts = sorted(str(li["service_start"]) for li in doc.get("line_items") or [] if li.get("service_start"))
        start = date.fromisoformat(starts[0]) if starts else None
        k = schedule.current(start) if start is not None else None
        aligned = k is not None and schedule.start(k) == start
        ends = max((str(li["service_end"]) for li in doc.get("line_items") or [] if li.get("service_end")), default=None)
        if aligned and ends == schedule.end(k).isoformat() and not periods.get(str(k)):
            periods[str(k)] = {"state": BILLED, "doc_id": row.entity_id, "release_count": 0}
            await link_stripe_invoice(session, company_id, row.entity_id, {
                "source_agreement": agreement_id, "period_index": k,
                "service_start": schedule.start(k).isoformat(), "service_end": schedule.service_end(k).isoformat()})
            continue
        review.append({"doc_id": row.entity_id, "candidates": [k] if aligned else []})
    await write_agreement(session, company_id, agreement_id,
                          {"periods": periods, **({"history_review": review} if review else {})}, None)


async def place_stripe_invoice(session, company_id, doc_id: str) -> None:
    """Place one imported Stripe invoice on the agreement of its subscription, when there is
    one (place_stripe_invoices). Caller holds the company lock and commits."""
    from celerp.services.company_lock import lock_projections

    sub_id = ((await doc_state(session, company_id, doc_id)) or {}).get("stripe_subscription_id")
    if not sub_id:
        return
    agreement_id = (await session.execute(select(Projection.entity_id).where(
        Projection.company_id == company_id, Projection.entity_type == "doc",
        Projection.state["stripe_subscription_id"].as_string() == sub_id,
        Projection.state["doc_type"].as_string().startswith("subscription"),
    ))).scalar_one_or_none()
    if agreement_id is not None:
        await lock_projections(session, company_id, [agreement_id])
        await place_stripe_invoices(session, company_id, agreement_id)
