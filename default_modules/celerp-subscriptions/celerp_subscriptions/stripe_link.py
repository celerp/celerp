# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Stripe subscriptions as agreements Stripe bills. Each single-interval subscription is one
agreement keyed by its ``stripe_subscription_id``; while Stripe bills it, its status and an
end-of-period cancel follow Stripe, and every Stripe invoice of it is placed on the period it
bills (anything that fits no open period waits in history review). Once Celerp takes the
billing over (``stripe_until``), nothing of Stripe's is followed again; a Stripe end before
that day is only a notice. Every agreement change goes through write_agreement."""
from __future__ import annotations

import uuid
from datetime import date, timedelta

from sqlalchemy import select

from celerp.models.projections import Projection
from celerp_subscriptions.billing import doc_state, periods_of, write_agreement
from celerp_subscriptions.periods import BILLED, Schedule

UNMAPPABLE = "connectors.stripe_unmappable"

# Stripe's (interval, interval_count) as an agreement's frequency; a day count is custom.
_FREQUENCIES = {("month", 1): "monthly", ("month", 3): "quarterly", ("month", 12): "annually",
                ("year", 1): "annually", ("week", 1): "weekly", ("week", 2): "biweekly"}


def _status(sub: dict) -> str:
    return {"canceled": "cancelled", "paused": "paused"}.get(sub.get("status"), "active")


def _schedule_terms(sub: dict) -> dict:
    """The frequency fields of a subscription's one licensed price, or StripeListed."""
    from celerp_docs.doc_service import StripeListed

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
    from celerp.services.money import to_stored_float
    from celerp_docs.doc_service import _stripe_money

    lines = []
    for item in sub["items"]["data"]:
        price = item.get("price") or {}
        product = price.get("product")
        name = (product.get("name") if isinstance(product, dict) else None) or price.get("nickname") or price.get("id") or ""
        qty = item.get("quantity") if item.get("quantity") is not None else 1
        lines.append({"line_id": str(uuid.uuid4()), "name": name, "description": name, "quantity": qty,
                      "unit_price": to_stored_float(_stripe_money(price.get("unit_amount"), currency))})
    return lines


def _ends(sub: dict, tz, today: date) -> date | None:
    """The day Stripe's billing stops: the day it was cancelled or ends (``today`` when Stripe
    names no day), else the day after the period an end-of-period cancel keeps; None while it
    runs on."""
    from celerp_docs.doc_service import _stripe_day

    if sub.get("status") == "canceled":
        moment = sub.get("ended_at") or sub.get("canceled_at")
        return date.fromisoformat(_stripe_day(moment, tz, "end date")) if moment else today
    if sub.get("cancel_at"):
        return date.fromisoformat(_stripe_day(sub["cancel_at"], tz, "cancel date"))
    if sub.get("cancel_at_period_end"):
        end = sub["items"]["data"][0].get("current_period_end")
        return date.fromisoformat(_stripe_day(end, tz, "period end"))
    return None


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
    from celerp_docs.doc_service import _owner_actor, _stripe_currency, _stripe_day, _stripe_refusals_listed
    from celerp_docs.sequences import claim_number, draft_counter

    sub_id = str(sub["id"])
    idem_key = f"stripe:subscription:{sub_id}"
    entity_id = f"doc:{idem_key}"
    cid = uuid.UUID(str(company_id))
    terms = _schedule_terms(sub)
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
            ends = _ends(sub, tz, await company_today(session, cid))
            if existing is not None:
                outcome, notice = await _follow(session, cid, existing, sub, ends)
                await session.commit()
                return outcome, notice
            code = _stripe_currency(sub, "subscription")
            anchor = _stripe_day(sub.get("billing_cycle_anchor"), tz, "billing date")
            lines = _lines(sub, code)
            money = document_money({}, lines, code, keep_unrated_tax=True)
            ref = await claim_number(session, company, draft_counter("subscription_invoice"))
            contact = (await session.get(Projection, {"company_id": cid, "entity_id": contact_id})) if contact_id else None
            data = {"doc_type": "subscription_invoice", "ref_id": ref, "contact_id": contact_id,
                    "contact_name": ((contact.state or {}).get("name") if contact is not None else None) or sub_id,
                    "line_items": lines, "currency": code, **money, "amount_paid": 0.0,
                    "amount_outstanding": to_stored_float(money["total"]), "issue_date": anchor,
                    "start_date": anchor, "anchor_date": anchor, **terms, "billing_timing": "advance",
                    "generation_mode": "manual_due", "status": _status(sub), "stripe_subscription_id": sub_id}
            actor = await _owner_actor(session, cid, "the Stripe subscription")
            await emit_event(session, company_id=cid, entity_id=entity_id, entity_type="doc", event_type="doc.created",
                             data=data, actor_id=actor.id, location_id=None, source="subscription",
                             idempotency_key=idem_key)
            await session.flush()
            row = await session.get(Projection, {"company_id": cid, "entity_id": entity_id})
            _, notice = await _follow(session, cid, row, sub, ends)
            await place_stripe_invoices(session, cid, entity_id)
            await session.commit()
            return "created", notice


async def _follow(session, cid, row, sub: dict, ends: date | None) -> tuple[str, str | None]:
    """Keep an imported agreement in step with its Stripe subscription while Stripe bills it:
    its status, and the last period a Stripe end keeps, with a notice (a cancel inside a period
    keeps the period holding it; one at a period's end names the day nothing bills from). Once Celerp
    bills it from ``stripe_until``, only a notice when Stripe does not end on that day: an end before
    it (nobody bills between), or a later end or none (Stripe and Celerp both bill after it, as when a
    hand-back's answer was lost or Stripe's end was removed in Stripe). Returns (outcome, notice)."""
    state = row.state or {}
    label = state.get("ref_id") or row.entity_id
    if until := state.get("stripe_until"):
        if ends is not None and ends.isoformat() < str(until):
            return "noop", (f"Stripe stopped billing agreement {label} on {ends.isoformat()}, before Celerp "
                            f"takes the billing over on {until}. Nothing was changed.")
        if ends is None or ends.isoformat() > str(until):
            return "noop", (f"Stripe keeps billing agreement {label} after {until}, the day Celerp takes the "
                            f"billing over, so both would bill it. Hand billing back to Stripe, or set the "
                            f"subscription to end at its period end in Stripe.")
        return "noop", None
    schedule = Schedule.from_state(state)
    last, notice = None, None
    if ends is not None and sub.get("status") != "canceled":
        last = schedule.current(ends - timedelta(days=1))
        if schedule.start(schedule.current(ends)) != ends:
            notice = f"Stripe cancels agreement {label} on {ends.isoformat()}, inside a billing period."
        else:
            notice = (f"Stripe stops billing agreement {label} on {ends.isoformat()} and Celerp does not "
                      f"bill it after that day. To keep billing it, use Bill from Celerp instead.")
    before = row.version
    await write_agreement(session, cid, row.entity_id, {"status": _status(sub), "cancel_at_period_end": last}, None)
    await session.flush()
    await session.refresh(row)
    return ("updated" if row.version != before else "noop"), notice


async def place_stripe_invoices(session, company_id, agreement_id: str) -> None:
    """Place each imported Stripe invoice of the agreement's subscription that is not placed
    yet: on the period starting the day its service starts, while that period is open, stamped
    with the agreement and period as a bill the agreement issues is; otherwise it waits in
    history review (a period it starts and that is already claimed is its candidate). Caller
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
        if aligned and not periods.get(str(k)):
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
