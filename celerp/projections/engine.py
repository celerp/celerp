# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

from __future__ import annotations

import json
import logging
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import delete, func, insert, select, tuple_
from sqlalchemy.exc import IntegrityError

from celerp.accounting_roles import KeyedRefusal, catalog_refusal
from celerp.inventory_codes import (
    BarcodeConflictError,
    RfidEpcConflictError,
    is_barcode_unique_violation,
    is_rfid_epc_unique_violation,
)
from celerp.db import among
from celerp.json_text import dump_json
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection, strip_numbers

from celerp.projections.handlers.system import apply_system_event
from celerp.projections.handlers.tax_return import PREFIX as TAX_RETURN_PREFIX, apply_tax_return_event
from celerp.projections.retired import RETIRED
from celerp.services.money import books_currency, held, live_write

log = logging.getLogger(__name__)

# The events that bring an item into being; every other item event changes one that exists.
ITEM_BIRTHS = frozenset({"item.created", "item.snapshot"})

# The events no module owns: each one's projection is its data merged onto the record's
# state, whichever modules are enabled. Any other event is replayed only by a retired
# handler or by the projection handler of the module that owns it. A schema in the event
# catalog says an event may be written, never how a rebuild must apply it.
MERGE_EVENTS = frozenset({
    "payment_batch.recorded", "line_action.recorded",
    "sub.created", "sub.updated", "sub.paused", "sub.cancelled", "sub.resumed",
    "sub.generated", "sub.expired",
})

# The kernel's own events, applied whichever modules are loaded.
_KERNEL_PREFIX = "sys."

# Where a rebuild under older projection rules keeps the amounts a record held (rebuild
# keep_booked): the metadata of the record's last ledger entry, which no projection handler
# reads, so a release without this key replays that entry as it always did.
BOOKED_KEY = "booked_values"
# How many ledger entries or records a rebuild reads at once, so its memory does not grow
# with the ledger and no query carries more ids than the database driver accepts.
REPLAY_BATCH = 1000


def reported(rows: list, what: str):
    """``rows`` one by one, with their progress logged in the rebuild's words, which the
    desktop app waits on: a start with many to handle is never taken for a hung one."""
    for done, row in enumerate(rows, start=1):
        yield row
        if done % 100 == 0 or done == len(rows):
            log.info("Rebuilding records: %d of %d %s", done, len(rows), what)


def _not_found(entity_type: str) -> HTTPException:
    return HTTPException(status_code=404, detail=catalog_refusal(
        "inventory.err_item_not_found" if entity_type == "item" else "error.record_not_found"))


def _resolve_module_handler(dotted: str):
    """Import and return a handler callable from a 'module.path:function' string.

    Returns None on any resolution failure so a single bad projection_handler
    slot cannot stop the engine from picking up its siblings.
    """
    from celerp.modules.slots import resolve_handler

    try:
        return resolve_handler(dotted)
    except Exception as exc:
        log.error("ProjectionEngine: cannot resolve module handler %r: %s", dotted, exc)
        return None


def _get_module_handlers() -> dict[str, object]:
    """Return prefix -> handler dict built from registered projection_handler slots.

    Called on each _apply() so newly-loaded modules are picked up without restart.
    """
    from celerp.modules.slots import get as get_slot
    handlers: dict[str, object] = {}
    for contrib in get_slot("projection_handler"):
        prefix = contrib.get("prefix")
        handler_path = contrib.get("handler")
        if not prefix or not handler_path:
            log.warning("projection_handler slot missing 'prefix' or 'handler': %r", contrib)
            continue
        fn = _resolve_module_handler(handler_path)
        if fn is not None:
            handlers[prefix] = fn
    return handlers


@dataclass(frozen=True)
class Transition:
    """What one event did to its entity, read under the row lock that applied it: the
    state before (None for a new entity) and the state after."""

    before: dict | None
    after: dict


def _booked_fields() -> dict[str, tuple[str, ...]]:
    """Entity type (a projection_handler prefix less its dot) -> the state fields its module
    names as amounts the books carry ("booked_fields")."""
    from celerp.modules.slots import get as get_slot

    return {c["prefix"].rstrip("."): tuple(c["booked_fields"])
            for c in get_slot("projection_handler") if c.get("booked_fields")}


def _held(state: dict, fields) -> dict:
    """What ``state`` holds of ``fields``; a field it lacks is None."""
    return {f: state.get(f) for f in fields}


def _put_booked(state: dict, booked: dict) -> None:
    """Set the amounts ``booked`` names on ``state``; None removes the field."""
    for field, value in booked.items():
        if value is None:
            state.pop(field, None)
        else:
            state[field] = value


def _merge(state: dict, _event_type: str, data: dict) -> dict:
    return {**state, **data}


def core_event(event_type: str) -> bool:
    """Whether core applies ``event_type`` whichever modules are installed: a retired
    event, one merged onto its record, or one under a prefix core handles itself."""
    from celerp.modules.slots import KERNEL_PROJECTION_PREFIXES

    return (event_type in RETIRED or event_type in MERGE_EVENTS
            or any(event_type.startswith(p) for p in KERNEL_PROJECTION_PREFIXES))


def _replay_handler(event_type: str):
    """The one answer to "can this build apply this event as it is meant to": the retired
    handler, the registered projection handler that owns its prefix, or the plain merge for
    a MERGE_EVENTS event; None when nothing here can (its module is not enabled)."""
    if event_type in RETIRED:
        retired = RETIRED[event_type]
        return lambda state, _event_type, data: retired(state, data)
    if event_type.startswith(_KERNEL_PREFIX):
        return apply_system_event
    if event_type.startswith(TAX_RETURN_PREFIX):
        return apply_tax_return_event
    for prefix, fn in _get_module_handlers().items():
        if event_type.startswith(prefix):
            return fn
    return _merge if event_type in MERGE_EVENTS else None


class UnhandledEventsError(KeyedRefusal):
    """The ledger holds events this build cannot replay as written (ProjectionEngine.unreplayable)."""

    def __init__(self, event_types: set[str]):
        from celerp.modules.loader import modules_owning_events

        self.event_types = sorted(event_types)
        super().__init__("error.unhandled_events", modules=", ".join(modules_owning_events(event_types)),
                         events=", ".join(self.event_types))


class ProjectionEngine:
    @staticmethod
    def replayable(event_type: str) -> bool:
        """Whether this build can replay a historical ledger event with its own semantics."""
        return _replay_handler(event_type) is not None

    @staticmethod
    async def unreplayable(session, company_id=None) -> set[str]:
        """The ledger's event types (one company's, or every company's) this build cannot replay."""
        query = select(LedgerEntry.event_type).distinct()
        if company_id is not None:
            query = query.where(LedgerEntry.company_id == company_id)
        return {t for t in (await session.execute(query)).scalars() if not ProjectionEngine.replayable(t)}

    @staticmethod
    def _apply(state: dict, event_type: str, data: dict) -> dict:
        handler = _replay_handler(event_type)
        if handler is None:
            raise ValueError(f"No enabled module applies {event_type} events")
        return handler(state, event_type, data)

    @staticmethod
    def replay(state: dict, entry: LedgerEntry) -> dict:
        """The state after ``entry``: a document or List line stored without a line id gets
        the id derived from its record id and position, and the record's numbers are stored
        stripped (strip_numbers), so every build of the state agrees. An entry that keeps the
        amounts its record held (BOOKED_KEY) leaves them as they were booked. The fold is never
        where an amount comes in (held): what it works out is stored as worked out."""
        with held():
            next_state = ProjectionEngine._apply(state, entry.event_type, entry.data)
        booked = (getattr(entry, "metadata_", None) or {}).get(BOOKED_KEY)
        if booked is not None:
            _put_booked(next_state, booked)
        if entry.entity_type in ("doc", "list"):
            # Imported here: document_lines imports lot_origin, which imports this module.
            from celerp.services.document_lines import fill_line_ids
            fill_line_ids(next_state, entry.entity_id)
            strip_numbers(next_state, entry.entity_id)
        return next_state

    @staticmethod
    def _next_fields(state: dict, entry: LedgerEntry, fallback_version: int) -> dict:
        next_state = ProjectionEngine.replay(state, entry)
        now = datetime.now(timezone.utc)

        location_id = next_state.get("location_id")
        if isinstance(location_id, str):
            try:
                import uuid as _uuid

                location_id = _uuid.UUID(location_id)
            except Exception:
                location_id = None

        expires_at = next_state.get("expires_at")
        if isinstance(expires_at, str):
            try:
                expires_at = datetime.fromisoformat(expires_at)
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
            except Exception:
                expires_at = None

        return {
            "state": next_state,
            "version": entry.id or fallback_version,
            "location_id": location_id,
            "updated_at": now,
            "is_on_memo": next_state.get("is_on_memo"),
            "is_on_marketplace": next_state.get("is_on_marketplace"),
            "is_sync_to_shopify": next_state.get("is_sync_to_shopify"),
            "is_in_production": next_state.get("is_in_production"),
            "is_expired": next_state.get("is_expired"),
            "expires_at": expires_at,
            "consignment_flag": next_state.get("consignment_flag"),
        }

    @staticmethod
    async def _locked_projection(session, entry: LedgerEntry) -> Projection | None:
        # FOR UPDATE serializes concurrent events on one entity: each applier
        # bases its state on the previous committed write instead of a shared
        # stale read, where whichever commit lands last would silently drop the
        # other's fields even though the ledger holds both events. Callers often
        # hold an unlocked copy of this row in the session's identity map from a
        # validation read, and session.get would return that stale object without
        # locking or re-reading; populate_existing overwrites it with the freshly
        # locked row.
        result = await session.execute(
            select(Projection)
            .where(Projection.company_id == entry.company_id, Projection.entity_id == entry.entity_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def apply_event(session, entry: LedgerEntry) -> Transition:
        """Apply a new event. An event of one kind on a record of another kind (an item
        change on a document's ID, an item creation over a contact's) is refused as not
        found: that ID holds no record of the event's kind. Replay (rebuild) keeps applying
        such rows from older ledgers unchanged, so a rebuild still reproduces the history
        it was given. A new event's projection is a live write (live_write): a lot value it
        forms is checked as computed, against the minor unit of the company's books (of every
        currency when the company row cannot be read, never a guessed one), which a
        rebuild of stored history is not."""
        from celerp.models.company import Company

        projection = await ProjectionEngine._locked_projection(session, entry)
        ProjectionEngine._refuse_other_kind(entry, projection)
        company = await session.get(Company, entry.company_id)
        with live_write(books_currency(company.settings or {}) if company else None):
            return await ProjectionEngine._write(session, entry, projection)

    @staticmethod
    def _refuse_other_kind(entry: LedgerEntry, projection: Projection | None) -> None:
        if projection is not None and projection.entity_type != entry.entity_type:
            raise _not_found(entry.entity_type)

    @staticmethod
    def _changes_missing_item(entry: LedgerEntry, projection: Projection | dict | None) -> bool:
        """A change, not a birth, to an item with no projection: writing it would make
        an item out of the change alone."""
        return projection is None and entry.entity_type == "item" and entry.event_type not in ITEM_BIRTHS

    @staticmethod
    async def _write(session, entry: LedgerEntry, projection: Projection | None) -> Transition:
        if projection is None:
            fields = ProjectionEngine._next_fields({}, entry, 0)
            try:
                # SAVEPOINT so losing a concurrent first-event insert race rolls
                # back only this insert (same shape as the idempotency dedup in
                # emit_event), then retries as an update on the winner's row.
                async with session.begin_nested():
                    session.add(
                        Projection(
                            company_id=entry.company_id,
                            entity_id=entry.entity_id,
                            entity_type=entry.entity_type,
                            created_at=entry.ts or fields["updated_at"],
                            **fields,
                        )
                    )
                    await session.flush()
                return Transition(before=None, after=fields["state"])
            except IntegrityError as exc:
                # Only the (company_id, entity_id) primary-key race is a benign
                # concurrent-first-insert to retry as an update on the winner's row.
                # A stale physical-code unique index left by an earlier release is a real
                # conflict - surface it so the API maps it to 409 rather than swallowing it
                # as a PK race.
                if is_barcode_unique_violation(exc):
                    raise BarcodeConflictError((fields.get("state") or {}).get("barcode")) from exc
                if is_rfid_epc_unique_violation(exc):
                    raise RfidEpcConflictError((fields.get("state") or {}).get("rfid_epc")) from exc
                constraint = getattr(getattr(exc, "orig", None), "constraint_name", None)
                if constraint not in (None, "projections_pkey"):
                    raise
                projection = await ProjectionEngine._locked_projection(session, entry)
                if projection is None:
                    raise
                ProjectionEngine._refuse_other_kind(entry, projection)
        before = deepcopy(projection.state or {})
        fields = ProjectionEngine._next_fields(projection.state, entry, projection.version)
        for column, value in fields.items():
            setattr(projection, column, value)
        # Flush inside a SAVEPOINT so a stale physical-code unique index on an UPDATE
        # (not only a first insert) surfaces as a CodeConflictError -> 409 instead of
        # escaping to the outer commit masked as a 500. Unrelated integrity errors
        # re-raise unchanged.
        try:
            async with session.begin_nested():
                await session.flush()
        except IntegrityError as exc:
            if is_barcode_unique_violation(exc):
                raise BarcodeConflictError((fields.get("state") or {}).get("barcode")) from exc
            if is_rfid_epc_unique_violation(exc):
                raise RfidEpcConflictError((fields.get("state") or {}).get("rfid_epc")) from exc
            raise
        return Transition(before=before, after=fields["state"])

    @staticmethod
    async def rebuild(session, company_id=None, *, keep_booked: bool = False) -> None:
        """Replace the projections with a replay of the ledger. Refused, before anything is
        deleted, when the ledger holds events of a module that is not enabled: replaying
        without its handler would rebuild those records wrong (UnhandledEventsError).
        A replay runs under the lock of every company it replays, which the owning operation
        takes first, so no write lands mid-replay and is lost.

        ``keep_booked``: the records were built by older projection rules, whose amounts the
        journal was booked from. The amount the ledger booked is the one authority for a
        historical event's value, so a replay never re-derives it with this build's
        arithmetic: each record keeps what it held (_keep_booked)."""
        from celerp.models.company import Company
        from celerp.services.company_lock import holds_company_lock
        companies = [company_id] if company_id is not None else \
            (await session.execute(select(Company.id))).scalars().all()
        if not all(holds_company_lock(session, c) for c in companies):
            raise RuntimeError("a company's projections are rebuilt only under its company lock")
        unknown = await ProjectionEngine.unreplayable(session, company_id)
        if unknown:
            raise UnhandledEventsError(unknown)
        fields = _booked_fields() if keep_booked else {}
        held = {(r.company_id, r.entity_id): _held(r.state or {}, fields[r.entity_type])
                async for r in await session.stream(
                    select(Projection.company_id, Projection.entity_id, Projection.entity_type, Projection.state)
                    .where(Projection.company_id.in_(companies), Projection.entity_type.in_(fields))
                    .execution_options(yield_per=REPLAY_BATCH))
                } if fields else {}
        # One delete per company, in id order, so each names the company whose rows it takes.
        for company in sorted(companies, key=str):
            await session.execute(delete(Projection).where(Projection.company_id == company))
        in_scope = LedgerEntry.company_id.in_(companies)
        total = await session.scalar(select(func.count()).select_from(LedgerEntry).where(in_scope))
        # The desktop app reads these lines to show progress while a large company replays.
        log.info("Rebuilding records: %d of %d ledger entries", 0, total)
        done, after, last = 0, 0, {}
        while entries := (await session.execute(
                select(LedgerEntry).where(in_scope, LedgerEntry.id > after)
                .order_by(LedgerEntry.id).limit(REPLAY_BATCH))).scalars().all():
            for company in sorted({e.company_id for e in entries}, key=str):
                await ProjectionEngine._replay_batch(session, company, [e for e in entries if e.company_id == company])
            last.update({key: e.id for e in entries if (key := (e.company_id, e.entity_id)) in held})
            after = entries[-1].id
            done += len(entries)
            log.info("Rebuilding records: %d of %d ledger entries", done, total)
        if last:
            await ProjectionEngine._keep_booked(session, held, last)

    @staticmethod
    async def _replay_batch(session, company_id, entries: list) -> None:
        """Replay ``entries``, ``company_id``'s in ledger order, onto the records they are of:
        each record is read once and written once, whatever the number of its entries. Between
        two entries a state passes through the text it is stored as, so the next entry is given
        what it would read. Entries whose records the database refuses are replayed one after
        another instead, so a conflict is met, and named, at the entry it is in."""
        these = (Projection.company_id == company_id,
                 among(Projection.entity_id, {e.entity_id for e in entries}))
        records = {r.entity_id: dict(r._mapping)
                   for r in await session.execute(select(*Projection.__table__.columns).where(*these))}
        for entry in entries:
            record = records.get(entry.entity_id)
            # A change to an item with no birth before it is skipped, as a live write refuses
            # it live: replaying it would bring back a removed item as a ghost.
            if ProjectionEngine._changes_missing_item(entry, record):
                continue
            fields = ProjectionEngine._next_fields(record["state"] if record else {}, entry, 0)
            if record is None:
                record = records[entry.entity_id] = {
                    "company_id": company_id, "entity_id": entry.entity_id, "entity_type": entry.entity_type,
                    "created_at": entry.ts or fields["updated_at"], "is_available": None}
            record.update(fields, state=json.loads(dump_json(fields["state"])))
        if not records:
            return
        try:
            async with session.begin_nested():
                # Taken out first, so a code one record gave up and another took is never held twice.
                await session.execute(delete(Projection).where(*these))
                await session.execute(insert(Projection), list(records.values()))
        except IntegrityError:
            for entry in entries:
                projection = await ProjectionEngine._locked_projection(session, entry)
                if not ProjectionEngine._changes_missing_item(entry, projection):
                    await ProjectionEngine._write(session, entry, projection)

    @staticmethod
    async def _keep_booked(session, held: dict, last: dict) -> None:
        """Give each replayed record back the amounts it held before the replay, where they
        differ, and keep them on its last ledger entry (``last``, by id; BOOKED_KEY) so every
        later replay, a restore of a backup included, gives the same record. A rerun finds
        nothing to keep."""
        replayed = list(last)
        for start in range(0, len(replayed), REPLAY_BATCH):
            keys = replayed[start:start + REPLAY_BATCH]
            rows = (await session.execute(select(Projection).where(
                tuple_(Projection.company_id, Projection.entity_id).in_(keys)))).scalars()
            for row in rows:
                key = (row.company_id, row.entity_id)
                booked = held[key]
                if _held(row.state or {}, booked) == booked:
                    continue
                entry = await session.get(LedgerEntry, last[key])
                entry.metadata_ = {**(entry.metadata_ or {}), BOOKED_KEY: booked}
                state = dict(row.state or {})
                _put_booked(state, booked)
                row.state = state
            await session.flush()
