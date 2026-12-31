# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.db import get_session
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from celerp.services.auto_je import IMPORTED_ISSUE_STATUSES
from celerp.services.lot_origin import RETIRED, booked_value, held_value
from celerp.services.business_time import business_timezone, business_today
from celerp.services.expiry import EXPIRING_DAYS, lot_expiry
from celerp.services.holdings import memo_holdings
from celerp.services.ledger_display import shown_in_history
from celerp.services.doc_balance import CREDITED_DOC_TYPES, is_awaiting_payment, is_overdue_document, outstanding_balance, sent_unissued
from celerp.services.auth import get_current_company_id, get_current_user, get_current_role
from celerp.services.permissions import get_current_company_settings
from celerp.services.record_quantities import INCOMPLETE_RUN_STATUSES
from celerp.services.reorder import is_below_reorder
from celerp.services.money import books_currency, doc_rate, money_net, money_text, money_total, to_base

router = APIRouter(dependencies=[Depends(get_current_user)])


@router.get("/kpis", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True, "x-celerp-agent-result-permissions": ["edit_inventory", "view_documents", "view_inventory", "view_inventory_costs"], "x-celerp-agent-field-visibility": True}, summary="Show the dashboard figures, such as sales, unpaid invoices and stock value.")
async def get_kpis(company_id=Depends(get_current_company_id), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), session: AsyncSession = Depends(get_session)) -> dict:
    rows = (await session.execute(select(Projection).where(Projection.company_id == company_id))).scalars().all()
    items = [r for r in rows if r.entity_type == "item"]
    docs = [r for r in rows if r.entity_type == "doc"]
    mfg = [r for r in rows if r.entity_type == "mfg_order"]
    contacts = [r for r in rows if r.entity_type == "contact"]
    deals = [r for r in rows if r.entity_type == "deal"]
    subscriptions = [r for r in rows if r.entity_type == "doc" and r.state.get("doc_type") in {"subscription_invoice", "subscription_po"}]

    today = business_today(settings.get("timezone"))
    now = today.isoformat()
    expiry = [e for e in (lot_expiry(i.state, today, EXPIRING_DAYS) for i in items) if e is not None]
    month_prefix = now[:7]  # "YYYY-MM"
    year_prefix = now[:4]   # "YYYY"

    # Receivables and payables: what the invoices and purchase orders awaiting payment still owe,
    # the same documents the invoice list's Awaiting Payment and Overdue cards count.
    def _owed(doc_type: str) -> list[Projection]:
        return [d for d in docs if d.state.get("doc_type") == doc_type and is_awaiting_payment(doc_type, d.state.get("status"))]

    books = books_currency(settings)

    def _balance(rows: list[Projection]) -> str:
        return money_text(money_total(outstanding_balance(d.state) for d in rows), books)

    ar_docs = _owed("invoice")
    overdue_docs = [d for d in ar_docs if is_overdue_document(d.state, now)]
    ar_outstanding = _balance(ar_docs)
    ap_outstanding = _balance(_owed("purchase_order"))

    # Inventory: item counts and the retail total come from the canonical valuation
    # endpoint. Inventory value is what the company's stock holds on the books
    # (lot_origin.booked_value, each lot to the cent), archived and expired stock it keeps included, shown only
    # to a role that may see costs.
    from celerp_inventory.routes import ItemListFilters, get_valuation as _get_valuation
    valuation = await _get_valuation(filters=ItemListFilters(), attr_filters=[], company_id=company_id,
                                     role=role, settings=settings, session=session)
    held = [(i, held_value(i)) for i in items]
    total_value_cost = money_text(money_total(booked_value(i, books) for i, v in held if v is not None) if "cost_total" in valuation else 0, books)
    total_value_retail = valuation.get("retail_total", 0.0)
    active_item_count_inv = valuation.get("active_item_count", 0)

    # Stock on hand in the catalog, for the per-item KPI sub-fields.
    active_items = [i for i, v in held if v is not None and str(i.state.get("status") or "").lower() not in RETIRED]

    # Out on memo: the items whose status says so, valued at what their issued memos' lines charge
    # (holdings.memo_holdings, the same figure the inventory list totals for one customer).
    issued_memos = [(d.entity_id, d.state) for d in docs
                    if d.state.get("doc_type") == "memo" and str(d.state.get("status") or "").lower() not in ("draft", "void")]
    on_memo = memo_holdings([(i.entity_id, i.state) for i in items], issued_memos, books)

    # Revenue: issued invoices less issued credit memos, each in the books' currency at its own
    # rate, by month / year of issue_date or finalized_at
    def _doc_month(d: "Projection") -> str:
        ts = d.state.get("issue_date") or d.state.get("finalized_at") or ""
        return str(ts)[:7]

    revenue_docs = [d for d in docs if d.state.get("doc_type") in CREDITED_DOC_TYPES
                    and d.state.get("status") in IMPORTED_ISSUE_STATUSES[d.state["doc_type"]] and not sent_unissued(d.state)]

    def _revenue(d: "Projection"):
        """None for a document whose rate is unknown or invalid: never added as the books' currency."""
        try:
            rate = doc_rate(d.state, books)
        except ValueError:
            rate = None
        if rate is None:
            return None
        total = to_base(d.state.get("total"), rate, books)
        return money_net(0, total) if d.state["doc_type"] == "credit_note" else total

    dated_revenue = [(_doc_month(d), _revenue(d)) for d in revenue_docs]
    revenue = [(month, amount) for month, amount in dated_revenue if amount is not None]
    revenue_mtd = money_text(money_total(amount for month, amount in revenue if month == month_prefix), books)
    revenue_ytd = money_text(money_total(amount for month, amount in revenue if month.startswith(year_prefix)), books)

    # Revenue trend: invoiced revenue per month for the last 6 months (oldest -> current),
    # for the dashboard line chart. Months with no sales show as 0 so the axis stays continuous.
    def _month_minus(n: int) -> str:
        y, m = int(year_prefix), int(month_prefix[5:7]) - n
        while m <= 0:
            m += 12
            y -= 1
        return f"{y:04d}-{m:02d}"

    trend_months = [_month_minus(n) for n in range(5, -1, -1)]
    rev_by_month: dict[str, list] = {}
    for mk, amount in revenue:
        rev_by_month.setdefault(mk, []).append(amount)
    revenue_trend = [{"month": mk, "total": money_text(money_total(rev_by_month.get(mk, ())), books)} for mk in trend_months]
    # Documents of the months shown that no revenue figure holds, for want of a rate.
    revenue_without_rate = sum(1 for month, amount in dated_revenue if amount is None
                               and (month in trend_months or month.startswith(year_prefix)))

    # Records whose finishing event was recorded since the company's month began.
    month_start = datetime(today.year, today.month, 1, tzinfo=business_timezone(settings.get("timezone")))
    finished_mtd = set((await session.execute(select(LedgerEntry.entity_id).where(
        LedgerEntry.company_id == company_id, LedgerEntry.ts >= month_start,
        LedgerEntry.event_type.in_(("mfg.order.completed", "crm.deal.won"))))).scalars())

    return {
        "inventory": {
            "total_items": active_item_count_inv,
            "total_value_cost": total_value_cost,
            "total_value_retail": total_value_retail,
            "items_expiring_30d": sum(1 for e in expiry if not e.expired),
            "items_expired": sum(1 for e in expiry if e.expired),
            "items_on_memo": sum(1 for i in items if str(i.state.get("status") or "").lower() == "memo_out"),
            "memo_out_value": money_text(money_total(v for v in on_memo.values() if v is not None), books),
            "items_reserved": sum(1 for i in active_items if float(i.state.get("reserved_quantity", 0) or 0) > 0),
            "items_in_production": sum(1 for i in active_items if i.state.get("is_in_production")),
            "low_stock_items": sum(1 for i in active_items if is_below_reorder(i.state)),
        },
        "sales": {
            "revenue_mtd": revenue_mtd,
            "revenue_ytd": revenue_ytd,
            "revenue_trend": revenue_trend,
            "revenue_without_rate": revenue_without_rate,
            "invoices_outstanding": len(ar_docs),
            "invoices_overdue": len(overdue_docs),
            "ar_outstanding": ar_outstanding,
            "ar_overdue": _balance(overdue_docs),
        },
        "purchasing": {
            "spend_mtd": money_text(money_total((d.state.get("total") for d in docs if d.state.get("doc_type") == "purchase_order" and _doc_month(d) == month_prefix)), books),
            "pending_pos": sum(1 for d in docs if d.state.get("doc_type") == "purchase_order" and d.state.get("status") not in {"received", "void"}),
            "ap_outstanding": ap_outstanding,
        },
        "manufacturing": {
            "orders_in_progress": sum(1 for o in mfg if o.state.get("status") == "in_progress"),
            "orders_completed_mtd": sum(1 for o in mfg if o.state.get("status") == "completed" and o.entity_id in finished_mtd),
            "orders_overdue": sum(1 for o in mfg if o.state.get("due_date") and o.state.get("due_date") < now and o.state.get("status") in INCOMPLETE_RUN_STATUSES),
        },
        "crm": {
            "total_contacts": len(contacts),
            "active_deals": sum(1 for d in deals if d.state.get("status") not in {"won", "lost"}),
            "deals_won_mtd": sum(1 for d in deals if d.state.get("status") == "won" and d.entity_id in finished_mtd),
            "deal_value_pipeline": money_text(money_total((d.state.get("value") for d in deals if d.state.get("status") not in {"won", "lost"})), books),
        },
        "subscriptions": {
            "active_count": sum(1 for s in subscriptions if s.state.get("status") == "active"),
        },
    }


@router.get("/activity", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True, "x-celerp-agent-result-permissions": "*"}, summary="List the latest activity across the company, newest first.")
async def get_activity(limit: int = Query(default=15, le=100), company_id=Depends(get_current_company_id), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), session: AsyncSession = Depends(get_session)) -> dict:
    from celerp.services.activity_redaction import readable_events

    stmt = readable_events(select(LedgerEntry).where(LedgerEntry.company_id == company_id,
                                                     shown_in_history()), settings, role)
    rows = (await session.execute(stmt.order_by(LedgerEntry.id.desc()).limit(limit))).scalars().all()
    return {"activities": await _hydrate_entries(rows, company_id, session, settings, role)}


@router.get("/activity/search", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True, "x-celerp-agent-result-permissions": "*"}, summary="Search the company's activity by text, user or record.")
async def search_activity(
    q: str = Query(default=""),
    date_from: str = Query(default=""),
    date_to: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=50, ge=1, le=200),
    company_id=Depends(get_current_company_id),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from sqlalchemy import func
    import sqlalchemy as _sa
    from celerp.services.activity_redaction import event_data_matches, readable_events

    stmt = readable_events(select(LedgerEntry).where(LedgerEntry.company_id == company_id,
                                                     shown_in_history()), settings, role)

    if date_from:
        try:
            dt_from = datetime.fromisoformat(date_from).replace(tzinfo=timezone.utc)
            stmt = stmt.where(LedgerEntry.ts >= dt_from)
        except ValueError:
            pass
    if date_to:
        try:
            dt_to = datetime.fromisoformat(date_to).replace(tzinfo=timezone.utc)
            # Advance by one day so a date-only value includes the full chosen day.
            if "T" not in date_to and " " not in date_to:
                dt_to += timedelta(days=1)
            stmt = stmt.where(LedgerEntry.ts < dt_to)
        except ValueError:
            pass
    if "\x00" in q:
        # The database never stores a NUL byte in text, so such a search names nothing.
        stmt = stmt.where(_sa.false())
    elif q:
        # autoescape: a % or _ in the search is matched as itself, not as a wildcard.
        ql = q.lower()
        stmt = stmt.where(
            _sa.or_(
                _sa.func.lower(LedgerEntry.event_type).contains(ql, autoescape=True),
                _sa.func.lower(LedgerEntry.entity_id).contains(ql, autoescape=True),
                event_data_matches(q, settings, role),
            )
        )

    total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    rows = (await session.execute(
        stmt.order_by(LedgerEntry.id.desc()).offset((page - 1) * per_page).limit(per_page)
    )).scalars().all()

    return {
        "activities": await _hydrate_entries(rows, company_id, session, settings, role),
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": max(1, (total + per_page - 1) // per_page),
    }


async def _hydrate_entries(rows, company_id: str, session, settings: dict | None = None, role: str | None = None) -> list[dict]:
    """Batch-resolve entity names and actor names for a list of LedgerEntry rows."""
    from celerp.services.activity_redaction import serialize_event
    from celerp.services.ledger_display import display_fields

    activities = []
    for e, shown in zip(rows, await display_fields(rows, company_id, session)):
        activities.append({
            **serialize_event(e, settings, role),
            "name": shown["name"] or None,
            "entity_doc_type": shown["doc_type"],
            "location_names": shown["location_names"],
            **{k: v for k, v in shown.items() if k.startswith("actor_")},
        })
    return activities
