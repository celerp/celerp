# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Ledger doctor - audit and repair tool for data integrity.

Checks:
1. missing_jes       - Docs with no corresponding journal entries
1b. uncaused_recognition_jes - Sales/receiving JEs on a doc that was never finalized or received
2. duplicate_jes     - Live JEs repeating another live JE's posting of the same doc (report only)
3. ghost_events      - Multiple doc.created events for the same entity_id
4. orphan_projections - Projections with no backing ledger events
5. stale_projections  - Projection state diverges from replayed ledger events
6. unbalanced_jes    - Journal entries where debit != credit
7. zero_amount_jes   - JEs with all-zero entries (noise)
8. physical_code_conflicts - Barcodes / RFID EPCs held by more than one item (report only)

Usage:
    POST /admin/doctor              -> dry-run (report only)
    POST /admin/doctor?fix=true     -> apply repairs
    POST /admin/doctor?checks=missing_jes,unbalanced_jes  -> run specific checks only
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.db import get_lifecycle_session_ctx, get_session
from celerp.held_back import held_back
from celerp.events.engine import emit_event
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from celerp.projections.engine import ProjectionEngine
from celerp.services.auth import get_current_company_id, get_current_user
from celerp.services.company_lock import lock_company
from celerp.services.permissions import carry_authority, require_permission
from celerp.services.money import money_text, money_total, to_decimal, to_float, to_stored_float
from celerp.services.je_keys import je_idempotency_key, je_void_data
from celerp.services.physical_codes import physical_code_conflicts
from ui.i18n import refusal_text
from ui.i18n import t

router = APIRouter()
logger = logging.getLogger(__name__)

ALL_CHECKS = [
    "missing_jes",
    "uncaused_recognition_jes",
    "duplicate_jes",
    "ghost_events",
    "orphan_projections",
    "stale_projections",
    "unbalanced_jes",
    "zero_amount_jes",
    "legacy_item_prices",
    "inverted_doc_dates",
    "fractional_piece_quantities",
    "contact_file_schema",
    "physical_code_conflicts",
    "posting_origins",
    "stock_on_books",
]


# --- Individual checks ---

_UNEXPECTED_ERROR = (
    "This could not be repaired because of an unexpected error, which is recorded in the "
    "server log. The other repairs in this run were kept."
)


def _refusal_reason(exc: HTTPException) -> str:
    """Why a refused repair was not made, in the reader's language."""
    return refusal_text(exc.detail) or str(exc.detail)


async def _repair_one(session: AsyncSession, detail: dict, label: str, *steps) -> bool:
    """Run one repair, its *steps* in turn, on its own savepoint: a refusal or an unexpected
    error is reported on *detail* and undoes only that repair's writes, never the run's other
    repairs. An unexpected error is logged with *label* and the exception, never shown in the reply."""
    try:
        async with session.begin_nested():
            for step in steps:
                await step()
    except HTTPException as exc:
        detail["blocked_reason"] = _refusal_reason(exc)
        return False
    except ValueError as exc:
        detail["blocked_reason"] = str(exc)
        return False
    except Exception:
        logger.exception("Doctor could not repair %s", label)
        detail["blocked_reason"] = _UNEXPECTED_ERROR
        return False
    return True

async def _documents_with_posting_event(
    session: AsyncSession, company_id,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Documents whose own history holds the event that posts their entry.

    Keyed by posting kind: "invoice" for a finalize (or a snapshot import that
    posts an invoice on create), "credit_note" for a snapshot import that posts
    an issued credit note on create, "purchase_order" for a received purchase order
    imported as a snapshot (an earlier release posted its receipt on import; the
    one-time correction of those imports, not this check, owns that entry, and an
    import now posts nothing), "receipt" for goods received on the document (each
    receipt posts its own entry for what it brought in). Only
    a doc.created the import routes recorded as a snapshot import counts; the
    status in any other doc.created payload is not evidence.

    The second map holds documents created already issued with no such record:
    imports from before the record existed look exactly like this, so their
    entries are neither owed nor safe to void without review."""
    from celerp.services.auto_je import IMPORTED_SNAPSHOT, imported_issue_kind

    posted_by: dict[str, set[str]] = {"invoice": set(), "credit_note": set(), "purchase_order": set(), "receipt": set()}
    unrecorded: dict[str, set[str]] = {"invoice": set(), "credit_note": set(), "purchase_order": set()}
    for entity_id, event_type, data, meta in (await session.execute(
        select(
            LedgerEntry.entity_id, LedgerEntry.event_type,
            LedgerEntry.data, LedgerEntry.metadata_,
        ).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.entity_type == "doc",
            LedgerEntry.event_type.in_(("doc.finalized", "doc.received", "doc.created")),
        )
    )).all():
        if event_type == "doc.finalized":
            posted_by["invoice"].add(entity_id)
        elif event_type == "doc.received":
            posted_by["receipt"].add(entity_id)
        else:
            kind = imported_issue_kind(data or {})
            if kind not in posted_by:
                continue
            if (meta or {}).get(IMPORTED_SNAPSHOT):
                posted_by[kind].add(entity_id)
            else:
                unrecorded[kind].add(entity_id)
    return posted_by, unrecorded


def _every_refusal_named(details: list[dict], limit: int = 50) -> list[dict]:
    """A check's details as reported, in order: every one it refused to repair, however
    many, and the first *limit* of the rest. A refusal is something the user has to act on,
    so it is never cut off by the repairable ones listed before it."""
    listed = {id(d) for d in [d for d in details if not d.get("blocked_reason")][:limit]}
    return [d for d in details if d.get("blocked_reason") or id(d) in listed]


async def _check_missing_jes(
    session: AsyncSession, company_id, user_id, *, fix: bool,
) -> dict:
    """Find documents whose expected accounting entry is missing.

    An entry is only expected when the document's own history holds the
    operation that posts it: a finalize for an invoice, or an import that posts
    on create (an invoice; an imported purchase order or bill posts nothing, as
    the opening balances hold it). Status alone is not evidence (a sent draft is
    still a draft)."""
    docs = (await session.execute(
        select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type == "doc",
        ).order_by(Projection.entity_id)
    )).scalars().all()

    existing_keys = set((await session.execute(
        select(LedgerEntry.idempotency_key).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.entity_type == "journal_entry",
        )
    )).scalars().all())

    posted_by, _ = await _documents_with_posting_event(session, company_id)
    from celerp.services.account_roles import current_settings
    from celerp.events.engine import _check_period_lock
    from celerp.services.auto_je import finalized_entry_day, imported_payment_indexes, refuse_unissuable_taxes

    imported_payments = await imported_payment_indexes(session, company_id)
    settings = await current_settings(session, company_id)

    from celerp.models.company import Company
    from celerp.services.money import checked_exchange_rate, require_doc_rate

    company = await session.get(Company, company_id)
    base_currency = (company.settings.get("currency", "USD") if company else "USD")
    missing: list[dict] = []
    fixed = 0

    def _rate_problem(state: dict, payment: dict | None = None) -> str | None:
        try:
            require_doc_rate(state, base_currency)
        except ValueError as exc:
            return str(exc)
        if payment is None:
            return None
        raw = payment.get("conversion_rate")
        if raw in (None, ""):
            return None
        try:
            settlement_rate = checked_exchange_rate(raw)
        except ValueError as exc:
            return f"Payment exchange rate {exc}. Correct the payment rate to continue."
        payment_currency = str(
            payment.get("currency") or state.get("currency") or base_currency
        ).upper()
        if payment_currency == str(base_currency).upper() and settlement_rate != 1:
            return (
                f"{base_currency} is the company currency, so this payment must convert at 1. "
                "Correct the payment rate to continue."
            )
        return None

    def _tax_problem(state: dict) -> str | None:
        try:
            refuse_unissuable_taxes(settings, "invoice", state)
        except HTTPException as exc:
            return str(exc.detail)
        return None

    async def _blocked(detail: dict, state: dict, day, *, payment: dict | None = None) -> bool:
        """The refusals posting this entry would meet (exchange rate, an invoice's taxes, a
        locked period on the day it posts), read before posting so the dry run and the fix
        name the same documents with the same reasons. Recorded on *detail*."""
        problem = _rate_problem(state, payment)
        if problem is None and detail["trigger"] == "finalize":
            problem = _tax_problem(state)
        if problem is None:
            try:
                await _check_period_lock(session, company_id, {"ts": day})
            except HTTPException as exc:
                problem = _refusal_reason(exc)
        if problem:
            detail["blocked_reason"] = problem
        return problem is not None

    async def _repaired(detail: dict, emit) -> bool:
        return await _repair_one(
            session, detail, f"the {detail['trigger']} entry of document {detail['doc_id']}", emit,
        )

    def _waits_on_sale(detail: dict, sale: dict | None) -> bool:
        """A payment entry clears the receivable its document's sale entry raises, so it is
        held back while that sale entry is missing and refused in this run."""
        if sale is None or not sale.get("blocked_reason"):
            return False
        detail["blocked_reason"] = (
            f"Waits on the sale entry of {sale['doc_number']}, which could not be posted. "
            "Resolve that first; this payment entry is repaired on the next run."
        )
        return True

    for doc in docs:
        state = doc.state
        doc_type = state.get("doc_type", "")
        status = state.get("status", "")
        entity_id = doc.entity_id
        doc_number = str(state.get("doc_number") or state.get("ref_id") or entity_id)
        total = to_float(state.get("total", 0) or 0)

        if status in ("void", "draft", "converted", "expired") or total <= 0:
            continue

        if doc_type == "invoice":
            fin_key = je_idempotency_key(entity_id, "invoice.finalized", "c")
            sale = None
            if fin_key not in existing_keys and entity_id in posted_by["invoice"]:
                detail = sale = {"doc_id": entity_id, "doc_number": doc_number, "trigger": "finalize", "total": total}
                missing.append(detail)
                if not await _blocked(detail, state, finalized_entry_day(state)) and fix and await _repaired(
                    detail, lambda: _emit_finalize_je(session, company_id, user_id, entity_id, state),
                ):
                    existing_keys.add(fin_key)
                    fixed += 1

            # What was paid before an import is booked by the paid-before-import entry,
            # so neither the payments the snapshot carried nor its paid amount owe a
            # payment entry.
            opening_paid = je_idempotency_key(entity_id, "imported.paid", "c") in existing_keys
            before_import = imported_payments.get(entity_id, set()) if opening_paid else set()
            bank_all = [
                p for p in (state.get("payments") or [])
                if p.get("method") not in ("credit_note", "applied")
                and p.get("index", 0) not in before_import
            ]
            bank_pays = [p for p in bank_all if p.get("status") == "active"]
            pay_key_prefix = f"je:{entity_id}:invoice.paid:"
            minted = sum(
                1 for key in existing_keys
                if key.startswith(pay_key_prefix) and key.endswith(":c")
            )
            if minted < len(bank_all):
                for pay in bank_pays:
                    idx = pay.get("index", 0)
                    pay_key = je_idempotency_key(entity_id, f"invoice.paid:{idx}", "c")
                    if pay_key in existing_keys:
                        continue
                    detail = {
                        "doc_id": entity_id,
                        "doc_number": doc_number,
                        "trigger": "payment",
                        "amount": pay.get("amount"),
                        "payment_index": idx,
                    }
                    missing.append(detail)
                    if not _waits_on_sale(detail, sale) \
                            and not await _blocked(detail, state, _payment_day(state, pay, settings.get("timezone")), payment=pay) \
                            and fix and await _repaired(detail, lambda: _emit_payment_je(
                        session, company_id, user_id, entity_id,
                        to_float(pay.get("amount") or 0), state,
                        payment_index=idx, payment=pay,
                    )):
                        existing_keys.add(pay_key)
                        fixed += 1
            elif not bank_pays and not (state.get("payments") or []) and not opening_paid:
                amount_paid = to_float(state.get("amount_paid", 0) or 0)
                agg_key = je_idempotency_key(entity_id, "invoice.paid:0", "c")
                if amount_paid > 0 and agg_key not in existing_keys:
                    detail = {
                        "doc_id": entity_id,
                        "doc_number": doc_number,
                        "trigger": "payment",
                        "amount": amount_paid,
                        "payment_index": 0,
                    }
                    missing.append(detail)
                    if not _waits_on_sale(detail, sale) \
                            and not await _blocked(detail, state, _payment_day(state, None, settings.get("timezone"))) \
                            and fix and await _repaired(detail, lambda: _emit_payment_je(
                        session, company_id, user_id, entity_id,
                        amount_paid, state, payment_index=0,
                    )):
                        existing_keys.add(agg_key)
                        fixed += 1

    return {
        "check": "missing_jes",
        "found": len(missing),
        "fixed": fixed,
        "auto_fixable": not any(detail.get("blocked_reason") for detail in missing),
        "details": _every_refusal_named(missing),
    }


# Auto-JE triggers that recognise a document's sale or receipt, and the posting
# kinds one of whose events has to be in the document's own history for the
# entry to be owed. The COGS backfill only ever followed a finalize entry.
_RECOGNITION_CAUSE = {
    "doc.finalized": ("invoice", "credit_note"),
    "doc.cogs_backfill": ("invoice",),
    "doc.received": ("purchase_order", "receipt"),
}


async def _check_uncaused_recognition_jes(
    session: AsyncSession, company_id, user_id, *, fix: bool,
) -> dict:
    """Find recognition JEs with no causal lifecycle event.

    Earlier versions of the missing-JE repair posted from a document's status
    alone, so a document that was never finalized or received (an imported copy
    of someone else's invoice, a sent draft) could carry a sales or receiving
    entry it never earned. Such an entry names a finalize or receipt the
    document's history does not have. The fix voids only those entries; the
    documents and every other entry are left as they are."""
    from celerp.services.auto_je import withdraw_schedule_credits

    caused, unrecorded = await _documents_with_posting_event(session, company_id)
    created = (await session.execute(
        select(LedgerEntry.entity_id, LedgerEntry.metadata_).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.entity_type == "journal_entry",
            LedgerEntry.event_type == "acc.journal_entry.created",
            LedgerEntry.source == "auto_je",
        )
    )).all()

    found: list[dict] = []
    fixed = 0
    for je_id, meta in created:
        meta = meta or {}
        kinds = _RECOGNITION_CAUSE.get(meta.get("trigger"))
        doc_id = meta.get("doc_id")
        if kinds is None or not doc_id or any(doc_id in caused[k] for k in kinds):
            continue
        je = await session.get(Projection, {"company_id": company_id, "entity_id": je_id})
        if je is None or je.state.get("status") != "posted":
            continue
        detail = {"je_id": je_id, "doc_id": doc_id, "trigger": meta["trigger"]}
        found.append(detail)
        if any(doc_id in unrecorded[k] for k in kinds if k in unrecorded):
            detail["blocked_reason"] = (
                "The document was created already issued, as an import made before imports "
                "were recorded, so the entry may be owed. Review it and void it by hand if not."
            )
            continue
        if not fix:
            continue
        if await _repair_one(session, detail, f"entry {je_id} of document {doc_id}", lambda: emit_event(
            session, company_id=company_id, entity_id=je_id,
            entity_type="journal_entry", event_type="acc.journal_entry.voided",
            data=je_void_data("Doctor: no finalize or receipt on the document", je.state),
            actor_id=user_id, location_id=None, source="doctor",
            idempotency_key=f"doctor:void-uncaused:{je_id}",
            metadata_={"voided_by": "doctor", "doc_id": doc_id},
        ), lambda: withdraw_schedule_credits(session, company_id, user_id, doc_id, je_id, "doctor")):
            fixed += 1

    return {
        "check": "uncaused_recognition_jes",
        "found": len(found),
        "fixed": fixed,
        "auto_fixable": not any(d.get("blocked_reason") for d in found),
        "details": _every_refusal_named(found),
    }


_DUPLICATE_SOURCE_KEYS = ("trigger", "doc_id", "payment_index", "cn_id")
_DUPLICATE_WHAT_TO_CHECK = (
    "Both entries record the same posting of this document. Open each one and check "
    "whether one repeats the other. If it does, void the repeated one from its journal "
    "entry page. Doctor never voids it for you."
)


def _je_lines_signature(state: dict) -> tuple:
    return tuple(sorted(
        (str(e.get("account") or ""), str(to_decimal(e.get("debit") or 0).normalize()),
         str(to_decimal(e.get("credit") or 0).normalize()))
        for e in (state.get("entries") or [])
    ))


async def _check_duplicate_jes(
    session: AsyncSession, company_id, user_id, *, fix: bool,
) -> dict:
    """Report live journal entries that repeat another live entry's posting. Report only.

    One journal entry record is one entry: writing it again (a restatement, a rate
    true-up, an account remap) replaces it, so a record is never its own duplicate. A
    duplicate is two or more posted records with the same source (trigger, document,
    payment or credit note) and the same lines, where at least one record sits outside
    the deterministic je:auto:{doc_id}: scheme (canonical per-cycle ids such as a second
    equal receipt are distinct postings by construction). Doctor names both records and
    what to check; it never voids anything, in dry-run or fix mode.
    """
    live = (await session.execute(
        select(Projection.entity_id, Projection.state).where(
            Projection.company_id == company_id,
            Projection.entity_type == "journal_entry",
        )
    )).all()
    states = {eid: st for eid, st in live if (st or {}).get("status") == "posted"}
    if not states:
        return {"check": "duplicate_jes", "found": 0, "fixed": 0, "auto_fixable": False, "details": []}

    latest_meta: dict[str, dict] = {}
    rows = (await session.execute(
        select(LedgerEntry.entity_id, LedgerEntry.metadata_).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.entity_type == "journal_entry",
            LedgerEntry.event_type == "acc.journal_entry.created",
        ).order_by(LedgerEntry.id.asc())
    )).all()
    for eid, meta in rows:
        if eid in states:
            latest_meta[eid] = meta or {}

    groups: dict[tuple, list[str]] = {}
    for eid, state in states.items():
        meta = latest_meta.get(eid) or {}
        if not meta.get("doc_id"):
            continue
        source = tuple(str(meta.get(k)) if meta.get(k) is not None else None for k in _DUPLICATE_SOURCE_KEYS)
        groups.setdefault((source, _je_lines_signature(state)), []).append(eid)

    details = []
    for (source, _lines), members in groups.items():
        if len(members) < 2:
            continue
        doc_id = source[1]
        canonical = f"je:auto:{doc_id}:"
        if all(m.startswith(canonical) for m in members):
            continue
        members.sort(key=lambda m: (not m.startswith(canonical), m))
        for dup in members[1:]:
            details.append({
                "entry_id": members[0],
                "duplicate_entry_id": dup,
                "doc_id": doc_id,
                "trigger": source[0],
                "what_to_check": _DUPLICATE_WHAT_TO_CHECK,
            })

    return {"check": "duplicate_jes", "found": len(details), "fixed": 0, "auto_fixable": False, "details": details[:50]}


async def _check_ghost_events(
    session: AsyncSession, company_id, user_id, *, fix: bool,
) -> dict:
    """Find entity_ids with multiple doc.created events (different idempotency keys)."""
    rows = (await session.execute(
        select(LedgerEntry.entity_id, func.count(LedgerEntry.id).label("cnt")).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.event_type == "doc.created",
        ).group_by(LedgerEntry.entity_id).having(func.count(LedgerEntry.id) > 1)
    )).all()

    ghosts = [{"entity_id": r[0], "count": r[1]} for r in rows]
    # Ghost events are flagged only - auto-fix is dangerous (which is canonical?)
    return {"check": "ghost_events", "found": len(ghosts), "fixed": 0, "auto_fixable": False, "details": ghosts[:50],
            "note": "Ghost events require manual review - cannot auto-determine canonical record"}


async def _check_orphan_projections(
    session: AsyncSession, company_id, user_id, *, fix: bool,
) -> dict:
    """Find projections with no backing ledger events."""
    projections = (await session.execute(
        select(Projection.entity_id, Projection.entity_type).where(
            Projection.company_id == company_id,
        )
    )).all()

    orphans = []
    fixed = 0
    for entity_id, entity_type in projections:
        count = (await session.execute(
            select(func.count(LedgerEntry.id)).where(
                LedgerEntry.company_id == company_id,
                LedgerEntry.entity_id == entity_id,
            )
        )).scalar()
        if count == 0:
            orphans.append({"entity_id": entity_id, "entity_type": entity_type})
            if fix:
                proj = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
                if proj:
                    await session.delete(proj)
                    fixed += 1

    return {"check": "orphan_projections", "found": len(orphans), "fixed": fixed, "auto_fixable": True, "details": orphans[:50]}


async def _check_stale_projections(
    session: AsyncSession, company_id, user_id, *, fix: bool,
) -> dict:
    """Find projections whose state differs from what replaying ledger events would produce."""
    projections = (await session.execute(
        select(Projection).where(Projection.company_id == company_id)
    )).scalars().all()

    stale = []
    fixed = 0
    for proj in projections:
        events = (await session.execute(
            select(LedgerEntry).where(
                LedgerEntry.company_id == company_id,
                LedgerEntry.entity_id == proj.entity_id,
            ).order_by(LedgerEntry.id.asc())
        )).scalars().all()

        if not events:
            continue  # Orphan - handled by orphan_projections check

        replayed: dict = {}
        for ev in events:
            replayed = ProjectionEngine.replay(replayed, ev)

        # Compare key fields (ignore metadata like updated_at)
        if replayed != proj.state:
            diff_keys = [k for k in set(list(replayed.keys()) + list(proj.state.keys()))
                         if replayed.get(k) != proj.state.get(k)]
            stale.append({
                "entity_id": proj.entity_id,
                "entity_type": proj.entity_type,
                "diff_keys": diff_keys[:10],
            })
            if fix:
                proj.state = replayed
                fixed += 1

    return {"check": "stale_projections", "found": len(stale), "fixed": fixed, "auto_fixable": True, "details": stale[:50]}


async def _check_unbalanced_jes(
    session: AsyncSession, company_id, user_id, *, fix: bool,
) -> dict:
    """Find journal entries where sum(debit) != sum(credit)."""
    jes = (await session.execute(
        select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type == "journal_entry",
        )
    )).scalars().all()

    from celerp.services.auto_je import company_currency
    base = await company_currency(session, company_id)
    unbalanced = []
    for je in jes:
        state = je.state
        if state.get("status") == "void":
            continue
        entries = state.get("entries", [])
        total_debit = money_total(e.get("debit") for e in entries)
        total_credit = money_total(e.get("credit") for e in entries)
        if abs(total_debit - total_credit) >= Decimal("0.01"):
            unbalanced.append({
                "entity_id": je.entity_id,
                "total_debit": money_text(total_debit, base),
                "total_credit": money_text(total_credit, base),
                "diff": money_text(total_debit - total_credit, base),
            })
    # Never auto-fix accounting data
    return {"check": "unbalanced_jes", "found": len(unbalanced), "fixed": 0, "auto_fixable": False, "details": unbalanced[:50],
            "note": "Unbalanced JEs require manual correction - will not auto-fix accounting data"}


async def _check_zero_amount_jes(
    session: AsyncSession, company_id, user_id, *, fix: bool,
) -> dict:
    """Find journal entries where all entries are zero (noise)."""
    jes = (await session.execute(
        select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type == "journal_entry",
        )
    )).scalars().all()

    zeros = []
    fixed = 0
    for je in jes:
        state = je.state
        if state.get("status") == "void":
            continue
        entries = state.get("entries", [])
        total = money_total(abs(to_decimal(e.get("debit"))) + abs(to_decimal(e.get("credit"))) for e in entries)
        if total < 0.01:
            zeros.append({"entity_id": je.entity_id})
            if fix:
                # Find the ledger event and void it
                ledger_events = (await session.execute(
                    select(LedgerEntry).where(
                        LedgerEntry.company_id == company_id,
                        LedgerEntry.entity_id == je.entity_id,
                        LedgerEntry.event_type == "acc.journal_entry.created",
                    )
                )).scalars().all()
                for ev in ledger_events:
                    await emit_event(
                        session, company_id=company_id, entity_id=je.entity_id,
                        entity_type="journal_entry", event_type="acc.journal_entry.voided",
                        data=je_void_data("Doctor: zero-amount JE", ev.data or {}),
                        actor_id=user_id, location_id=None, source="doctor",
                        idempotency_key=f"doctor:void-zero:{ev.idempotency_key}",
                        metadata_={"voided_by": "doctor"},
                    )
                    fixed += 1
                    break  # One void event per JE is enough

    return {"check": "zero_amount_jes", "found": len(zeros), "fixed": fixed, "auto_fixable": True, "details": zeros[:50]}


# --- JE emission helpers (shared with import hook) ---

async def _emit_finalize_je(
    session: AsyncSession, company_id, user_id, doc_id: str, state: dict,
) -> None:
    """Delegate to auto_je.create_for_doc_finalized for DRY compliance.

    A repaired invoice gets the same JE a live finalize posts - revenue, tax,
    and the COGS pair - in the company's base currency.
    """
    from celerp.models.company import Company
    from celerp.services import auto_je as _auto_je

    company = await session.get(Company, company_id)
    base_currency = (company.settings.get("currency", "USD") if company else "USD")
    await _auto_je.create_for_doc_finalized(
        session, company_id=company_id, user_id=user_id, doc_id=doc_id,
        doc=state, base_currency=base_currency,
    )


def _payment_day(state: dict, payment: dict | None, timezone_name: str | None) -> str:
    """The date a repaired payment entry posts on: the payment's own date, else the
    document's issue or creation date, else the company's today."""
    from celerp.services.business_time import business_today

    return str((payment or {}).get("payment_date") or state.get("issue_date") or state.get("created_at")
               or business_today(timezone_name).isoformat())[:10]


async def _emit_payment_je(
    session: AsyncSession,
    company_id,
    user_id,
    doc_id: str,
    amount: float,
    state: dict,
    *,
    payment_index: int = 0,
    payment: dict | None = None,
) -> None:
    from celerp.models.company import Company
    from celerp.services import auto_je as _auto_je
    from celerp.services.money import checked_exchange_rate, require_doc_rate

    payment = payment or {}
    company = await session.get(Company, company_id)
    base_currency = (company.settings.get("currency", "USD") if company else "USD")
    document_rate = require_doc_rate(state, base_currency)
    raw_settlement = payment.get("conversion_rate")
    settlement_rate = checked_exchange_rate(raw_settlement) if raw_settlement not in (None, "") else document_rate
    await _auto_je.create_for_doc_payment(
        session, company_id=company_id, user_id=user_id, doc_id=doc_id,
        amount=amount, payment_index=payment_index,
        bank_account_code=payment.get("bank_account"),
        doc_type=state.get("doc_type", "invoice"),
        payment_date=_payment_day(state, payment, company.settings.get("timezone") if company else None),
        base_currency=base_currency,
        doc_rate=float(document_rate),
        settlement_rate=float(settlement_rate),
    )


async def _check_contact_file_schema(
    session: AsyncSession, company_id, user_id, *, fix: bool,
) -> dict:
    """Find contact file records using the old schema (file_id instead of id,
    content_type instead of mime, or uppercase document_tag values).

    These arise from contact file records created before the schema was
    normalized in the file-management consolidation (2026-05). Fix: rewrite
    the files list on each affected contact via a crm.contact.updated event.
    """
    contacts = (await session.execute(
        select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type == "contact",
        )
    )).scalars().all()

    affected = []
    fixed = 0
    for row in contacts:
        state = row.state
        files = state.get("files") or []
        needs_fix = any(
            "file_id" in f or "content_type" in f or
            (f.get("document_tag", "") != f.get("document_tag", "").lower())
            for f in files
        )
        if not needs_fix:
            continue
        normalized = []
        for f in files:
            nf = dict(f)
            if "file_id" in nf and "id" not in nf:
                nf["id"] = nf.pop("file_id")
            elif "file_id" in nf:
                nf.pop("file_id")
            if "content_type" in nf and "mime" not in nf:
                nf["mime"] = nf.pop("content_type")
            elif "content_type" in nf:
                nf.pop("content_type")
            if nf.get("document_tag"):
                nf["document_tag"] = nf["document_tag"].lower()
            normalized.append(nf)
        affected.append({
            "entity_id": row.entity_id,
            "name": state.get("name") or row.entity_id,
            "file_count": len(files),
        })
        if fix:
            await emit_event(
                session,
                company_id=company_id,
                entity_id=row.entity_id,
                entity_type="contact",
                event_type="crm.contact.updated",
                data={"fields_changed": {"files": {"old": files, "new": normalized}}},
                actor_id=user_id,
                location_id=None,
                source="doctor",
                idempotency_key=f"doctor:contact-file-schema:{row.entity_id}",
            )
            fixed += 1

    return {
        "check": "contact_file_schema",
        "found": len(affected),
        "fixed": fixed,
        "auto_fixable": True,
        "details": affected[:100],
    }


# --- Check dispatcher ---

async def _check_legacy_item_prices(
    session: AsyncSession, company_id, user_id, *, fix: bool,
) -> dict:
    """Find items where prices were stored as price_type/new_price (old seeder format)
    instead of top-level cost_price/retail_price fields. Dashboard shows 0 for these.

    Fix: emit item.pricing.set to map new_price -> the named price field.
    """
    items = (await session.execute(
        select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type == "item",
        )
    )).scalars().all()

    affected = []
    fixed = 0
    for item in items:
        state = item.state
        price_type = state.get("price_type")
        new_price = state.get("new_price")
        if price_type and new_price is not None and state.get(price_type) is None:
            affected.append({"entity_id": item.entity_id, "price_type": price_type, "new_price": new_price})
            if fix:
                await emit_event(
                    session,
                    company_id=company_id,
                    entity_id=item.entity_id,
                    entity_type="item",
                    event_type="item.pricing.set",
                    data={"price_type": price_type, "new_price": to_stored_float(new_price, what="field.new_price")},
                    actor_id=user_id,
                    location_id=None,
                    source="doctor",
                    idempotency_key=f"doctor:legacy-price:{item.entity_id}:{price_type}",
                )
                fixed += 1

    return {"check": "legacy_item_prices", "found": len(affected), "fixed": fixed, "auto_fixable": True, "details": affected[:50]}


async def _check_inverted_doc_dates(
    session: AsyncSession, company_id, user_id, *, fix: bool,
) -> dict:
    """Find docs where due_date is set and is earlier than issue_date.

    These can occur from data imported before backend validation was added (v1.0.10).
    Fix: set due_date = issue_date (the user almost certainly only checked the
    issue date field, so this is the least-surprising repair).
    """
    docs = (await session.execute(
        select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type == "doc",
        )
    )).scalars().all()

    affected = []
    fixed = 0
    for doc in docs:
        state = doc.state
        issue = (state.get("issue_date") or "")[:10]
        due = (state.get("due_date") or "")[:10]
        if not (issue and due):
            continue
        if due >= issue:
            continue
        affected.append({
            "entity_id": doc.entity_id,
            "issue_date": issue,
            "due_date": due,
            "doc_type": state.get("doc_type"),
            "ref_id": state.get("ref_id"),
        })
        if fix:
            await emit_event(
                session,
                company_id=company_id,
                entity_id=doc.entity_id,
                entity_type="doc",
                event_type="doc.updated",
                data={"fields_changed": {"due_date": {"old": due, "new": issue}}},
                actor_id=user_id,
                location_id=None,
                source="doctor",
                idempotency_key=f"doctor:inverted-due-date:{doc.entity_id}",
            )
            fixed += 1

    return {"check": "inverted_doc_dates", "found": len(affected), "fixed": fixed, "auto_fixable": True, "details": affected[:50]}


async def _check_fractional_piece_quantities(
    session: AsyncSession, company_id, user_id, *, fix: bool,
) -> dict:
    """Find inventory items and document line items with fractional quantities for
    units that require whole numbers (decimals=0, e.g. 'piece').

    These arise from fulfillment splits on invoices created before quantity precision
    validation was enforced (v1.0.10). This check is report-only (never auto-fixed)
    because the correct quantity is ambiguous for finalized/voided documents.

    Remediation guidance per finding:
      doc_line (draft)    -> edit the line item quantity before finalizing
      doc_line (final)    -> void and re-issue, or issue a credit note
      item                -> adjust item quantity via the inventory screen
    """
    from decimal import Decimal, ROUND_HALF_UP
    from celerp.services.units import DEFAULT_UNITS, build_unit_map

    # Build unit map (company-specific if configured, else defaults)
    from celerp.models.company import Company
    company = await session.get(Company, company_id)
    units = (company.settings or {}).get("units") if company else None
    unit_map = build_unit_map(units if units else DEFAULT_UNITS)

    # Only units with decimals=0 are affected
    zero_decimal_units: set[str] = {name for name, cfg in unit_map.items() if cfg.get("decimals", 0) == 0}

    def _has_fraction(qty: float) -> bool:
        d = Decimal(str(qty))
        return d != d.to_integral_value(rounding=ROUND_HALF_UP)

    # Build SKU -> sell_by map from item projections (authoritative source)
    items_rows = (await session.execute(
        select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type == "item",
        )
    )).scalars().all()

    sku_sell_by: dict[str, str] = {}
    findings: list[dict] = []

    # Check inventory items first
    for row in items_rows:
        state = row.state
        sell_by = state.get("sell_by") or ""
        sku = state.get("sku") or ""
        if sku and sell_by:
            sku_sell_by[sku] = sell_by
        if sell_by not in zero_decimal_units:
            continue
        qty = float(state.get("quantity") or 0)
        if not _has_fraction(qty):
            continue
        findings.append({
            "kind": "item",
            "item_id": row.entity_id,
            "sku": sku,
            "name": state.get("name") or sku,
            "quantity": qty,
            "sell_by": sell_by,
            "action_required": "adjust_item_quantity",
        })

    # Check document line items
    doc_rows = (await session.execute(
        select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type == "doc",
        )
    )).scalars().all()

    for row in doc_rows:
        state = row.state
        doc_status = state.get("status") or ""
        for li in (state.get("line_items") or []):
            sku = li.get("sku") or ""
            sell_by = li.get("sell_by") or (sku_sell_by.get(sku) if sku else "") or ""
            if sell_by not in zero_decimal_units:
                continue
            qty = float(li.get("quantity") or 0)
            if not _has_fraction(qty):
                continue
            if doc_status in ("draft", "proforma"):
                action = "edit_line_item_quantity"
            elif doc_status in ("void",):
                action = "no_action_needed_doc_voided"
            else:
                action = "void_and_reissue_or_credit_note"
            findings.append({
                "kind": "doc_line",
                "doc_id": row.entity_id,
                "ref_id": state.get("ref_id"),
                "doc_type": state.get("doc_type"),
                "doc_status": doc_status,
                "sku": sku,
                "name": li.get("name") or li.get("description") or sku,
                "quantity": qty,
                "sell_by": sell_by,
                "action_required": action,
            })

    return {
        "check": "fractional_piece_quantities",
        "found": len(findings),
        "fixed": 0,
        "auto_fixable": False,
        "details": findings[:100],
    }


async def _check_physical_code_conflicts(
    session: AsyncSession, company_id, user_id, *, fix: bool,
) -> dict:
    """Find barcodes and RFID / EPC values held by more than one item.

    Older data, imports, and connectors can leave two items sharing a code; a scan
    of that code then asks the user which item they meant. Report only: which item
    keeps the code is the user's decision, so ``fix`` never rewrites anything.
    Editing either item to a new code resolves the finding.
    """
    rows = (await session.execute(
        select(Projection.entity_id, Projection.state).where(
            Projection.company_id == company_id,
            Projection.entity_type == "item",
        )
    )).all()
    conflicts = physical_code_conflicts(rows)
    return {
        "check": "physical_code_conflicts",
        "found": len(conflicts),
        "fixed": 0,
        "auto_fixable": False,
        "details": conflicts[:100],
    }


async def _write_upgrade_report(
    results: list[dict],
    company_id,
    from_version: str,
) -> str:
    """Write a structured JSON upgrade report to disk.

    Returns the absolute path of the written report file.
    """
    from celerp.config import settings as app_settings

    to_version = getattr(app_settings, "version", "unknown")
    now = datetime.now(timezone.utc)
    timestamp = now.strftime("%Y%m%dT%H%M%SZ")

    auto_fixed: dict = {}
    manual_required: dict = {}

    for r in results:
        check = r["check"]
        details = r.get("details") or []
        if not details:
            continue
        if r.get("auto_fixable", False) and r.get("fixed", 0) > 0:
            auto_fixed[check] = details
        elif not r.get("auto_fixable", True) and r.get("found", 0) > 0:
            manual_required[check] = details

    report = {
        "from_version": from_version,
        "to_version": to_version,
        "generated_at": now.isoformat(),
        "company_id": str(company_id),
        "auto_fixed": auto_fixed,
        "manual_attention_required": manual_required,
    }

    # Determine report directory
    data_dir = getattr(app_settings, "data_dir", None) or os.path.expanduser("~/.celerp")
    report_dir = os.path.join(str(data_dir), "upgrade-reports", str(company_id))
    os.makedirs(report_dir, exist_ok=True)
    filename = f"{from_version}-to-{to_version}-{timestamp}.json"
    report_path = os.path.join(report_dir, filename)

    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, default=str)

    return report_path


async def _check_posting_origins(
    session: AsyncSession, company_id, user_id, *, fix: bool,
) -> dict:
    """Find what automatic posting cannot proceed on without a decision: a posting
    account the company needs but has not set or cannot use, and an older document
    whose receivable or payable was recorded on more than one account. Report-only: each needs the user to choose
    an account, never a guess."""
    from celerp.accounting_roles import POSTING_ACCOUNTS_PATH
    from celerp.models.company import Company
    from celerp.services.account_roles import AmbiguousOriginError, current_settings
    from celerp.services.auto_je import _control_role, party_origin
    from celerp.services.posting_readiness import panel

    findings: list[dict] = []
    if not await session.scalar(select(Company.is_migration_staged).where(Company.id == company_id)):
        roles = await panel(session, company_id)
        for row in (roles or {}).get("roles", []):
            if row["required"] and row["status"] != "ready":
                findings.append({"kind": "posting_account", "role": row["role"], "problem": row["problem"]["message"],
                                 "fix": POSTING_ACCOUNTS_PATH})

        settings = await current_settings(session, company_id)
        docs = {row.entity_id: (row.state or {}).get("doc_type") for row in (await session.execute(
            select(Projection).where(Projection.company_id == company_id, Projection.entity_type == "doc")
        )).scalars().all()}
        jes = (await session.execute(select(Projection).where(
            Projection.company_id == company_id, Projection.entity_type == "journal_entry",
            Projection.entity_id.startswith("je:auto:", autoescape=True),
        ))).scalars().all()
        older: set[str] = set()
        for row in jes:
            if all(e.get("account_roles") is not None for e in (row.state or {}).get("entries") or []):
                continue
            rest = row.entity_id[len("je:auto:"):]
            older.update(doc for doc in docs if rest.startswith(f"{doc}:"))
        for doc_id in sorted(older):
            try:
                await party_origin(session, company_id, doc_id, _control_role(docs[doc_id] or ""), settings)
            except AmbiguousOriginError as exc:
                findings.append({"kind": "party_origin", "entity_id": doc_id, "problem": exc.detail})

    return {
        "check": "posting_origins",
        "found": len(findings),
        "fixed": 0,
        "auto_fixable": False,
        "details": findings[:100],
    }


async def _check_stock_on_books(
    session: AsyncSession, company_id, user_id, *, fix: bool,
) -> dict:
    """Find stock the books do not carry: a lot on hand that records no inventory
    account, an inventory account whose balance differs from the stock recorded on it,
    lines on an inventory account that may or may not have been stock, to review, and a
    difference an older-stock placement left on an account for the accountant
    (lot_origin.stock_off_books). Report-only: closing a gap needs the user to decide
    where the value belongs."""
    from celerp.services.lot_origin import stock_off_books

    findings = await stock_off_books(session, company_id)
    return {
        "check": "stock_on_books",
        "found": len(findings),
        "fixed": 0,
        "auto_fixable": False,
        "details": findings[:100],
    }


_CHECK_FNS = {
    "missing_jes": _check_missing_jes,
    "uncaused_recognition_jes": _check_uncaused_recognition_jes,
    "duplicate_jes": _check_duplicate_jes,
    "ghost_events": _check_ghost_events,
    "orphan_projections": _check_orphan_projections,
    "stale_projections": _check_stale_projections,
    "unbalanced_jes": _check_unbalanced_jes,
    "zero_amount_jes": _check_zero_amount_jes,
    "legacy_item_prices": _check_legacy_item_prices,
    "inverted_doc_dates": _check_inverted_doc_dates,
    "fractional_piece_quantities": _check_fractional_piece_quantities,
    "contact_file_schema": _check_contact_file_schema,
    "physical_code_conflicts": _check_physical_code_conflicts,
    "posting_origins": _check_posting_origins,
    "stock_on_books": _check_stock_on_books,
}


@router.post("/doctor", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/doctor"}, summary="Run the Doctor checks on this installation and report what needs fixing.")
async def run_doctor(
    request: Request,
    fix: bool = Query(False, description="Apply repairs (default: dry-run report only)"),
    checks: str | None = Query(None, description="Comma-separated check names (default: all)"),
    rebuild: bool = Query(False, description="Rebuild all projections after fixes"),
    from_version: str | None = Query(None, description="Previous version string - triggers upgrade report when provided with fix=true"),
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_company_settings"),
    request_session: AsyncSession = Depends(get_session),
) -> dict:
    cause = held_back(request.app)
    if fix and cause is not None:
        # Repairs read projections the last start did not bring current.
        raise HTTPException(status_code=503, detail=cause.refusal())
    check_names = [c.strip() for c in checks.split(",")] if checks else ALL_CHECKS
    invalid = [c for c in check_names if c not in _CHECK_FNS]
    if invalid:
        raise HTTPException(status_code=422, detail=t("admin.err_unknown_checks_invalid", invalid=invalid))

    # Doctor is an admin maintenance operation. On a mature database the integrity
    # scans, their repairs, and the full projection rebuild routinely exceed the
    # request-scoped lock and statement timeouts, which would sever the operation
    # mid-repair. Run the whole thing on the unbounded lifecycle session instead,
    # the same engine /ledger/rebuild uses. Repairs run under the company lock, which
    # judges the request's authority again on this session.
    async with get_lifecycle_session_ctx() as session:
        carry_authority(request_session, session)
        if fix:
            await lock_company(session, company_id)
        results = []
        for name in check_names:
            result = await _CHECK_FNS[name](session, company_id, user.id, fix=fix)
            results.append(result)

        if fix:
            await session.commit()

        if rebuild and fix:
            # The repairs' commit released the lock; the replay takes it again.
            await lock_company(session, company_id)
            await ProjectionEngine.rebuild(session, company_id=company_id)
            await session.commit()

        found_count = sum(r["found"] for r in results)
        fixed_count = sum(r["fixed"] for r in results)

        response: dict = {
            "mode": "fix" if fix else "dry-run",
            "checks_run": check_names,
            "total_found": found_count,
            "total_fixed": fixed_count,
            "rebuilt": rebuild and fix,
            "results": results,
            # Why the last start held the records back, with each failed step's error.
            "held_back": cause.report() if cause is not None else None,
        }

        # Write upgrade report when from_version is provided with fix=true
        if fix and from_version:
            report_path = await _write_upgrade_report(results, company_id, from_version)
            response["upgrade_report"] = report_path

    return response


@router.get("/relay/status", openapi_extra={"x-celerp-agent": True}, summary="Show whether the relay that makes this installation reachable from the internet is running.")
async def relay_status(
    _user=Depends(get_current_user),
    _: None = require_permission("manage_company_settings"),
) -> dict:
    """Return the current relay (cloudflared) status.

    Returns:
      {"status": "inactive" | "connecting" | "active" | "error",
       "gateway_connected": bool}
    """
    from celerp.gateway.client import get_client
    client = get_client()
    return {
        "status": client.relay_status if client else "inactive",
        "gateway_connected": client is not None,
    }
