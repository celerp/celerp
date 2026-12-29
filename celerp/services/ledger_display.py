# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Presentation fields for ledger entries, shared by every activity feed.

One place decides how an entry reads to a person: the time in the company's
business timezone, the record's name and document type, and who made the change
(a user of this installation, the name a company backup carried for it, or the app itself
for work nobody started by hand).
Stored entries are never changed.
"""

from __future__ import annotations

import re

from sqlalchemy import and_, false, func, or_, select

from celerp.models.projections import Projection
from celerp.services.business_time import business_timezone


# Event types the system writes for itself: History and the activity feed leave them out.
SYSTEM_EVENT_TYPES = frozenset({
    "acc.journal_entry.created",
    "acc.journal_entry.posted",
    "acc.journal_entry.voided",
    "acc.journal_entry.fund_changed",
    "payment_batch.recorded",
    "line_action.recorded",
    "sys.migration.applied",
    "sys.older_stock.placed",
    "sys.older_stock.corrected",
    "sys.online_fee.noticed",
    "sys.online_fee.withdrawn",
    "sys.reconciled_mark.marked",
    "sys.reconciled_mark.unmarked",
    # Fixed assets bookkeeping: the movement each one belongs to is the feed entry.
    "fa.op.recorded",
    "fa.op.undone",
    "fa.src.claimed",
    "fa.src.released",
    "fa.run.prepared",
    "fa.run.posted",
    "fa.run.reversed",
    "fa.import.recorded",
    "fa.import.row",
    # A reminder's notice being sent; the notice itself is what the member sees.
    "fa.reminder.told",
})

# metadata_.reason values that mark an event as a mechanical side-effect of a
# split/transform/merge operation. These rows are suppressed from the activity feed
# because the parent operation event (item.split / item.transform / item.merged) already
# provides a clean summary.
OPERATION_NOISE_REASONS = frozenset({
    "consumed_by_split",
    "consumed_by_transform",
    "from_split",
    "from_transform",
    "from_merge",
    # The mother's per-field reductions during a split (qty/cost/weight/pieces). The
    # item.split summary already shows them as one coherent before -> after entry.
    "split_parent",
})

# Origin markers emitted on a split/transform CHILD. They ARE the child's first history
# entry, so they must render on the child's own page; on the dashboard they de-dup against
# the mother's summary event and are suppressed there.
ORIGIN_EVENT_TYPES = frozenset({
    "item.split_from",
    "item.transformed_from",
})

def shown_in_history(entity_id: str | None = None):
    """The one rule for the ledger entries History and the activity feed show, as a filter on
    ledger entries: never the events the system writes for itself, the mechanical steps of a
    split, transform or merge, or a lot created by one; a lot's origin row only in that lot's
    own History (``entity_id``)."""
    from celerp.models.ledger import LedgerEntry

    meta = LedgerEntry.metadata_
    reason = func.coalesce(meta["reason"].as_string(), "")
    from_parent = func.coalesce(meta["parent_id"].as_string(), "").notin_(("", "null", "false", "0", "{}", "[]"))
    origin = LedgerEntry.event_type.in_(ORIGIN_EVENT_TYPES)
    return and_(
        LedgerEntry.event_type.notin_(SYSTEM_EVENT_TYPES),
        or_(and_(origin, LedgerEntry.entity_id == entity_id if entity_id else false()),
            and_(~origin, reason.notin_(OPERATION_NOISE_REASONS),
                 ~and_(LedgerEntry.event_type == "item.created", from_parent))),
    )


def run_reference(order_id: str) -> str:
    """A production run as people see it: WO- and the first eight characters of its id."""
    return "WO-" + str(order_id).split(":")[-1][:8]


_RUN_ID = re.compile(r"mfg:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def readable_memo(memo: str) -> str:
    """A journal memo as people read it: a production run named by its internal id, as
    older releases posted it, reads as the run's reference. The stored memo is unchanged."""
    return _RUN_ID.sub(lambda m: run_reference(m.group(0)), memo)


def _zone(settings: dict | None):
    try:
        return business_timezone((settings or {}).get("timezone"))
    except ValueError:
        return business_timezone(None)


def entry_ts(entry, settings: dict | None) -> str:
    """The entry's instant as ISO text in the company's business timezone."""
    ts = entry.ts
    if not hasattr(ts, "isoformat"):
        return str(ts)
    if ts.tzinfo is None:
        return ts.isoformat()
    return ts.astimezone(_zone(settings)).isoformat()


def _maker(actor_id, automatic: bool, backup_name, actor_map: dict[str, str]) -> dict:
    """Who made an entry, for display, and ``actor_key``: the same maker as the History's Who
    filter names it ("auto", a user id, or "h:<name>" for a name a company backup carried)."""
    if automatic:
        return {"actor_name": actor_map.get(str(actor_id), ""), "actor_automatic": True, "actor_key": "auto"}
    if actor_id and str(actor_id) in actor_map:
        return {"actor_name": actor_map[str(actor_id)], "actor_key": str(actor_id)}
    if not actor_id and backup_name:
        return {"actor_name": str(backup_name), "actor_historical": True, "actor_key": f"h:{backup_name}"}
    return {"actor_name": str(actor_id) if actor_id else "", "actor_key": str(actor_id) if actor_id else ""}


def _actor(entry, actor_map: dict[str, str]) -> dict:
    metadata = entry.metadata_ if isinstance(entry.metadata_, dict) else {}
    carried = metadata.get("backup_actor")
    backup_name = carried.get("name") if isinstance(carried, dict) else None
    return _maker(entry.actor_id, bool(metadata.get("automatic")), backup_name, actor_map)


async def _actor_names(actor_ids, session) -> dict[str, str]:
    if not actor_ids:
        return {}
    from celerp.models.company import User
    return {str(uid): uname for uid, uname in (await session.execute(
        select(User.id, User.name).where(User.id.in_(list(actor_ids))))).all()}


async def actor_choices(makers, session) -> list[dict]:
    """Every distinct maker of (actor id, automatic, backup name), as ``display_fields`` shows it."""
    names = await _actor_names({a for a, _, _ in makers if a}, session)
    found = {}
    for actor_id, automatic, backup_name in makers:
        maker = _maker(actor_id, bool(automatic), backup_name, names)
        found.setdefault(maker["actor_key"], maker)
    return [found[k] for k in sorted(found)]


# The field an event changes by its own kind, where its data lists no changed fields.
EVENT_FIELDS = {"item.status.set": "status", "item.transferred": "location_id", "item.quantity.adjusted": "quantity"}


# The values one changed field is recorded with, before and after.
CHANGE_VALUES = ("old", "new")


def map_location_ids(value, name, key: str = ""):
    """``value`` with ``name(id)`` in place of every location id in it: the text of a
    ``..._location_id`` field, or of its old and new value, at any depth."""
    if isinstance(value, dict):
        return {k: map_location_ids(v, name, key if k in CHANGE_VALUES else k) for k, v in value.items()}
    if isinstance(value, list):
        return [map_location_ids(v, name, key) for v in value]
    return name(value) if isinstance(value, str) and key.endswith("location_id") else value


async def statuses_before(rows, company_id, entity_id: str, session) -> dict[int, str]:
    """{entry id: the status the record had before it} for the status changes in ``rows``, one
    record's entries. A status change stores the new status only, and many kinds of event set
    one, so the record is replayed up to the newest of them."""
    from celerp.models.ledger import LedgerEntry
    from celerp.projections.engine import ProjectionEngine

    wanted = {r.id for r in rows if r.event_type == "item.status.set"}
    if not wanted:
        return {}
    found, state = {}, {}
    for e in (await session.execute(select(LedgerEntry).where(
            LedgerEntry.company_id == company_id, LedgerEntry.entity_id == entity_id,
            LedgerEntry.id <= max(wanted)).order_by(LedgerEntry.id))).scalars():
        if e.id in wanted and state.get("status"):
            found[e.id] = state["status"]
        if ProjectionEngine.replayable(e.event_type):
            state = ProjectionEngine.replay(state, e)
    return found


async def display_fields(rows, company_id, session) -> list[dict]:
    """Per row: the record's name and document type, who made the change, and the names of the
    locations its data holds by id."""
    from celerp.models.company import Location

    ids: list[set[str]] = [set() for _ in rows]
    for r, named in zip(rows, ids):
        map_location_ids(r.data, named.add)
    locations = {str(i): name for i, name in (await session.execute(
        select(Location.id, Location.name).where(Location.company_id == company_id))).all()} if any(ids) else {}
    entity_ids = list({r.entity_id for r in rows})
    states: dict[str, dict] = {}
    if entity_ids:
        for eid, state in (await session.execute(
            select(Projection.entity_id, Projection.state).where(
                Projection.company_id == company_id, Projection.entity_id.in_(entity_ids),
            )
        )).all():
            states[eid] = state or {}
    actor_map = await _actor_names({r.actor_id for r in rows if r.actor_id}, session)
    fields = []
    for r, named in zip(rows, ids):
        state = states.get(r.entity_id, {})
        fields.append({
            "name": state.get("name") or state.get("sku") or state.get("doc_number") or state.get("ref_id")
            or state.get("title") or "",
            "doc_type": state.get("doc_type") or "",
            "location_names": {i: locations[i] for i in named if i in locations},
            **_actor(r, actor_map),
        })
    return fields
