# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Which ledger entries belong to a record (a Document or a List), and which post on a lot.

One rule, for every reader and writer: an entry belongs to the record its source keys name
exactly, as written in its ledger metadata, and posts on the lot its metadata names (lot_names). An entry id is never split or prefix-matched to
decide it: a number is free text, so one record's number can begin with another's.
"""
from __future__ import annotations

import re

from sqlalchemy import func, or_, select

SOURCE_KEYS = ("doc_id", "cn_id", "dn_id", "from_doc_id", "list_id")


# A write-off's cost corrections recorded by 2.8.0 named their scope as the List: the List id,
# ":cost:", the 24-hex restatement identity and the lot, under entry id
# je:auto:{scope}:writeoff_cost:0. The ledger is append-only, so those entries are read
# back to the List their scope began with (source_meta) rather than rewritten; the List is all
# before the last such marker, so a List whose own number holds ":cost:" keeps it. Nothing else
# writes that shape: a correction now names its List exactly and keeps its scope in the entry id.
_LEGACY_COST_SCOPE = re.compile(r"(?P<list_id>.+):cost:[0-9a-f]{24}:.+")


# A lot's value postings (lot_origin.book_lot_value) name the lot as lot_id; a consigned lot a
# customer returned, bought on a bill, as item_id under the bill's trigger. Those recorded by
# releases before lot_id was written named the lot only in the entry id,
# je:auto:{lot}:value-changed:{ledger id} or je:auto:{lot}:cost-restated:{restatement}; they are
# read back by that whole shape (lot_names) rather than rewritten, as the ledger is append-only.
LOT_VALUE_TRIGGERS = ("item.value-changed", "item.cost_restated")
_LEGACY_LOT_VALUE = re.compile(r"je:auto:(?P<lot>.+):(?:value-changed:\d+|cost-restated:[^:]+)")


def source_meta(entity_id: str, meta: dict) -> dict:
    """An entry's ledger metadata with each source key naming its record: the source keys as
    written, except a 2.8.0 write-off cost correction, whose list_id is read back to its List."""
    list_id = meta.get("list_id")
    if (isinstance(list_id, str) and entity_id == f"je:auto:{list_id}:writeoff_cost:0"
            and (legacy := _LEGACY_COST_SCOPE.fullmatch(list_id))):
        return {**meta, "list_id": legacy["list_id"]}
    return meta


def names_record(entity_id: str, meta: dict, record_id: str) -> bool:
    """Whether a ledger entry's source keys (source_meta) name ``record_id``."""
    source = source_meta(entity_id, meta)
    return any(source.get(key) == record_id for key in SOURCE_KEYS)


def linked_events(record_id: str, dialect_name: str):
    """The ledger rows that may name ``record_id``: every source key matched with the native
    indexed PG containment op, plus the 2.8.0 cost corrections by their entry id. A superset;
    names_record settles which of them name it."""
    from celerp.events.types import EventType
    from celerp.models.ledger import LedgerEntry

    if dialect_name == "postgresql":
        from sqlalchemy import cast
        from sqlalchemy.dialects.postgresql import JSONB

        metadata = cast(LedgerEntry.metadata_, JSONB)
        named = [metadata.contains({key: record_id}) for key in SOURCE_KEYS]
    else:
        named = [LedgerEntry.metadata_[key].as_string() == record_id for key in SOURCE_KEYS]
    legacy = LedgerEntry.entity_id.startswith(f"je:auto:{record_id}:cost:", autoescape=True)
    return or_(*named, legacy)


def after_row(after: int) -> tuple:
    """The condition keeping ledger rows after row ``after``; none when it is 0, so a lookup of a
    record's whole history keeps to the journal-entry index instead of a scan along the ledger's
    row ids (a prepared statement's generic plan cannot know the bound is 0)."""
    from celerp.models.ledger import LedgerEntry

    return (LedgerEntry.id > after,) if after else ()


async def record_entry_ids(session, company_id, record_id: str, trigger: str | None = None,
                           after: int = 0) -> list[str]:
    """The ids of the journal entries ``record_id`` posted (only those created under ``trigger``
    when given, and after ledger row ``after``), sorted."""
    from celerp.events.types import EventType
    from celerp.models.ledger import LedgerEntry

    rows = (await session.execute(select(LedgerEntry.entity_id, LedgerEntry.metadata_).where(
        LedgerEntry.company_id == company_id,
        LedgerEntry.event_type == EventType.ACC_JOURNAL_ENTRY_CREATED,
        *after_row(after),
        linked_events(record_id, session.get_bind().dialect.name),
    ))).all()
    return sorted({entity_id for entity_id, meta in rows
                   if (trigger is None or (meta or {}).get("trigger") == trigger)
                   and names_record(entity_id, meta or {}, record_id)})


async def last_event_id(session, company_id, entity_id: str, event_type: str) -> int:
    """The ledger id of ``entity_id``'s last ``event_type`` event (an undo), 0 when it has none."""
    from celerp.models.ledger import LedgerEntry

    return (await session.execute(select(func.max(LedgerEntry.id)).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_id == entity_id,
        LedgerEntry.event_type == event_type))).scalar_one_or_none() or 0


async def standing_receipts(session, company_id, record_id: str, received: str, undone: str) -> list[dict]:
    """The data of ``record_id``'s ``received`` events since its last ``undone`` event, in ledger
    order: the receipts that stand, as their own events record them. Every reader of what a
    record's receipts brought in (an undo, a return's attribution) reads them here, never from
    the record's stored fields, so a projection out of step with its ledger changes nothing."""
    from celerp.models.ledger import LedgerEntry

    last_undo = await last_event_id(session, company_id, record_id, undone)
    return [data or {} for data in (await session.execute(select(LedgerEntry.data).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_id == record_id,
        LedgerEntry.event_type == received, *after_row(last_undo),
    ).order_by(LedgerEntry.id))).scalars().all()]


async def lots_created_by(session, company_id, record_id: str, key: str, after: int = 0,
                          event_type: str = "item.created") -> dict[str, dict]:
    """The lots ``record_id``'s own events created (or, given ``event_type``, otherwise moved,
    such as a write-off disposing them) after ledger row ``after``: lot id -> that entry's data,
    in ledger order. A lot is the record's when that entry names the record under ``key`` in its
    metadata, as the record's own step wrote it; what the record's stored fields list is state,
    so a reversal acts on these and never on a lot it names."""
    from celerp.models.ledger import LedgerEntry

    rows = (await session.execute(select(LedgerEntry.entity_id, LedgerEntry.data).where(
        LedgerEntry.company_id == company_id,
        LedgerEntry.event_type == event_type,
        *after_row(after),
        LedgerEntry.metadata_[key].as_string() == record_id,
    ).order_by(LedgerEntry.id))).all()
    return {entity_id: data or {} for entity_id, data in rows}


def lot_names(entity_id: str, meta: dict) -> str | None:
    """The lot a ledger entry posts on, as its metadata names it: lot_id, a consigned return's
    item_id, or for a value posting a release recorded without lot_id, its whole entry id shape."""
    if meta.get("lot_id"):
        return meta["lot_id"]
    if meta.get("trigger") == "doc.converted_to_bill":
        return meta.get("item_id")
    if meta.get("trigger") in LOT_VALUE_TRIGGERS and (legacy := _LEGACY_LOT_VALUE.fullmatch(entity_id)):
        return legacy["lot"]
    return None


async def lot_entry_ids(session, company_id, lot_ids, after: int = 0) -> list[str]:
    """The ids of the journal entries created after ledger row ``after`` that post on any of
    ``lot_ids`` (lot_names), sorted."""
    from celerp.events.types import EventType
    from celerp.models.ledger import LedgerEntry

    lots = set(lot_ids)
    if not lots:
        return []
    trigger = LedgerEntry.metadata_["trigger"].as_string()
    rows = (await session.execute(select(LedgerEntry.entity_id, LedgerEntry.metadata_).where(
        LedgerEntry.company_id == company_id,
        LedgerEntry.event_type == EventType.ACC_JOURNAL_ENTRY_CREATED,
        *after_row(after),
        trigger.in_((*LOT_VALUE_TRIGGERS, "doc.converted_to_bill")),
    ))).all()
    return sorted({entity_id for entity_id, meta in rows if lot_names(entity_id, meta or {}) in lots})
