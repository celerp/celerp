# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""The records a document or list was created from, and the ones created from it.

Only the direct parent and children, read from the links the records store:

- a quotation (list) converted into a document: ``converted_to`` on the list,
  ``source_list_id`` on the document;
- a consignment out (memo) invoiced: ``converted_to`` on the memo, ``source_memo_id`` on the invoice;
- a credit note or supplier credit note: ``original_doc_id`` on the note (its parent); the parent
  finds its notes by query;
- a delivery note (shipping list): ``source_docs`` on the list; each source finds it by query.

The proforma and purchase order references a document carries (``source_proforma_ref``,
``source_po_ref``) are numbers, not links, so they come back as text. Payments are not records
here, and no chain is walked. Every query is scoped to the company, and a link to a record the
company does not hold (gone, or another company's) is left out, number and all.
"""
from __future__ import annotations

from sqlalchemy import cast, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.models.projections import Projection

_KINDS = ("doc", "list")
# The most records the reverse lookup reads; a record has a handful of direct children.
_REVERSE_LIMIT = 50


def _row(state: dict, entity_id: str | None, entity_type: str, *, linked: bool = True) -> dict:
    """One related record as the card shows it."""
    kind = (state.get("list_type") or "quotation") if entity_type == "list" else (state.get("doc_type") or "")
    return {
        "id": entity_id,
        "entity_type": entity_type,
        "type": kind,
        "number": state.get("doc_number") or state.get("ref_id") or (entity_id or "").split(":", 1)[-1],
        "date": state.get("issue_date") or state.get("date") or state.get("created_at"),
        "status": state.get("status"),
        "total": state.get("total"),
        "currency": state.get("currency"),
        "linked": linked,
    }


async def _by_ids(session: AsyncSession, company_id, ids: list[str]) -> dict[str, Projection]:
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return {}
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == company_id, Projection.entity_id.in_(ids),
        Projection.entity_type.in_(_KINDS)))).scalars().all()
    return {r.entity_id: r for r in rows}


async def related_records(session: AsyncSession, company_id, row: Projection) -> dict:
    """{"created_from": [...], "created_to": [...]} for one document or list ``row``."""
    state, me = row.state or {}, row.entity_id
    parent_ids = [state.get("source_list_id"), state.get("source_memo_id"), state.get("original_doc_id"),
                  *[d for d in (state.get("source_docs") or []) if isinstance(d, str)]]
    child_ids = [state.get("converted_to")] if isinstance(state.get("converted_to"), str) else []

    found = await _by_ids(session, company_id, [*parent_ids, *child_ids])

    # Reverse links: records that name this one as their source, and the one this was converted from.
    reverse = (await session.execute(select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type.in_(_KINDS), Projection.entity_id != me,
        or_(Projection.state["source_list_id"].as_string() == me,
            Projection.state["source_memo_id"].as_string() == me,
            Projection.state["original_doc_id"].as_string() == me,
            Projection.state["converted_to"].as_string() == me,
            cast(Projection.state["source_docs"], JSONB).contains([me])),
    ).order_by(Projection.entity_id).limit(_REVERSE_LIMIT))).scalars().all()

    created_from: list[dict] = []
    created_to: list[dict] = []
    seen_from: set[str] = set()
    seen_to: set[str] = set()

    def add(target: list[dict], seen: set[str], r: Projection) -> None:
        if r.entity_id not in seen:
            seen.add(r.entity_id)
            target.append(_row(r.state or {}, r.entity_id, r.entity_type))

    for pid in parent_ids:
        if pid and pid in found:
            add(created_from, seen_from, found[pid])
    for r in reverse:
        s = r.state or {}
        if s.get("converted_to") == me:
            add(created_from, seen_from, r)
        else:
            add(created_to, seen_to, r)
    for cid in child_ids:
        if cid in found:
            add(created_to, seen_to, found[cid])

    for key, kind in (("source_proforma_ref", "proforma"), ("source_po_ref", "purchase_order")):
        if state.get(key):
            created_from.append({"id": None, "entity_type": None, "type": kind, "number": str(state[key]),
                                 "date": None, "status": None, "total": None, "currency": None, "linked": False})
    return {"created_from": created_from, "created_to": created_to}
