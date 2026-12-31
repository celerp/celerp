# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""The journal entries as the ledger reads them.

An entry voided in place posts nothing. An entry voided out of a locked period stays
posted in its own period and its reversal posts on ``reversed_on``
(posting_dates.void_reversal), so every report and reconciliation sees the same lines.
"""
from __future__ import annotations

import uuid

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.models.projections import Projection

# The id of the reversal row journal_rows adds for an entry voided out of a locked period.
REVERSAL_SUFFIX = ":reversal"


async def journal_rows(
    session: AsyncSession, company_id: uuid.UUID, *, include_void: bool = False,
    entry_ids: list[str] | None = None, account: str | None = None, days: tuple[str, str] | None = None,
    skip_ids=None,
) -> list[tuple[str, dict, str]]:
    """All journal entry projections as (entity_id, state, date) tuples, in posting order.

    date is the entry's effective ISO date (YYYY-MM-DD, "" when the entry has none).
    Posted entries only by default; include_void=True adds voided entries for views
    that must show the full record (the journal). Deliberately not date-filtered:
    the general ledger buckets one scan into opening (before date_from) and period
    ranges, so callers apply their own date filtering. A caller that needs only the
    entries with a line on one ``account``, or only the rows dated within ``days``
    (first and last ISO date, inclusive), narrows the read in SQL with them; one that
    already counts some entries passes ``skip_ids``, a select of row ids, and an entry it
    returns is not read (one voided out of a locked period still is: its reversal row has
    another id).
    """
    query = select(Projection).where(
        Projection.company_id == company_id,
        Projection.entity_type == "journal_entry",
    )
    if account is not None:
        query = query.where(text(
            "EXISTS (SELECT 1 FROM json_array_elements(projections.state -> 'entries') AS line "
            "WHERE line ->> 'account' = :ledger_account)").bindparams(ledger_account=account))
    if days is not None:
        day = func.substr(func.coalesce(Projection.state["ts"].as_string(),
                                        Projection.state["created_at"].as_string()), 1, 10)
        query = query.where(or_(day.between(*days), Projection.state["reversed_on"].as_string().between(*days)))
    if skip_ids is not None:
        query = query.where(or_(Projection.entity_id.notin_(skip_ids),
                                Projection.state["reversed_on"].as_string().isnot(None)))
    if entry_ids is not None:
        ids = sorted(set(entry_ids))
        if not ids:
            return []
        rows = []
        for start in range(0, len(ids), 500):
            rows.extend((await session.execute(
                query.where(Projection.entity_id.in_(ids[start:start + 500]))
            )).scalars().all())
    else:
        rows = (await session.execute(query)).scalars().all()
    out: list[tuple[str, dict, str]] = []
    # Posting order (the first event's time, rebuilt alike on replay; entries posted in one
    # transaction share that time, so then the event number): a reader sorting these by date
    # alone lists entries of one day in the order they were posted, the same on every read
    # and in every copy of the books.
    for row in sorted(rows, key=lambda r: (r.created_at is None, r.created_at or 0, r.version, r.entity_id)):
        out.extend(entry_rows(row.entity_id, row.state, include_void=include_void))
    return out if days is None else [r for r in out if days[0] <= r[2] <= days[1]]


def entry_rows(entity_id: str, state: dict, *, include_void: bool = False) -> list[tuple[str, dict, str]]:
    """One journal entry as the ledger reads it: (row id, state, date) tuples.

    A posted entry is one row; an entry voided in place is none (or itself, with
    include_void); an entry voided out of a locked period is the original on its own
    day plus its reversal row ``<id>:reversal`` on reversed_on.
    """
    status = state.get("status")
    ts_raw = state.get("ts") or state.get("created_at") or ""
    day = str(ts_raw)[:10] if ts_raw else ""
    if status == "void" and state.get("reversed_on"):
        # Voided out of a locked period: the entry stays posted in its own period and
        # its reversal posts on reversed_on (posting_dates.void_reversal).
        return [
            (entity_id, {**state, "status": "posted"}, day),
            (f"{entity_id}{REVERSAL_SUFFIX}", reversal_state(entity_id, state), state["reversed_on"]),
        ]
    if status != "posted" and not (include_void and status == "void"):
        return []
    return [(entity_id, state, day)]

_SWAPPED = {"debit": "credit", "credit": "debit", "fx_debit": "fx_credit", "fx_credit": "fx_debit"}


def reversal_state(entity_id: str, state: dict) -> dict:
    """The reversal of a journal entry on its reversed_on date: every line through the
    same account and roles with debit and credit swapped."""
    memo = state.get("memo") or ""
    return {
        **state,
        "status": "posted",
        "ts": state["reversed_on"],
        "memo": f"Reversal of {memo}" if memo else "Reversal",
        "reverses": entity_id,
        "entries": [{_SWAPPED.get(k, k): v for k, v in line.items()} for line in state.get("entries") or []],
    }
