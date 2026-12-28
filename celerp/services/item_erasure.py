# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Removing items without a trace: deleting a draft that was a mistake, undoing an
import, clearing sample items nobody used.

An item may only vanish when nothing else depends on it. ``depended_on`` is the one
test of that (a document or list line, a journal entry, a movement or note in another
record, a file kept on the item), ``referrers`` names the records that mention an item,
and ``erase_items`` is the one way of removing an item and its history. Callers check
what their own operation allows first, then erase, in one transaction. An import never
holds an item: ``release_from_imports`` takes a deleted item out of the imports that
list it, so undoing the rest still works.

Erasing never changes a locked period: an item with a ledger row dated on or before the
company's lock date is refused (``erase.locked_period``) until the period is unlocked.

An erased item that came from a connector stays erased: its connector identity is kept
in the company settings, and a later sync of that record writes nothing."""
from __future__ import annotations

import re

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import refusal
from celerp.db import among
from celerp.models.import_batch import ImportBatch
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from celerp.services.company_lock import lock_company, locked_company

_CHUNK = 200
_UUID = "[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"

# The connector identities (state "idempotency_key") of erased items, sorted.
ERASED_CONNECTOR_ITEMS = "erased_connector_items"


_FILE_KEYS = ("files", "attachments", "preview_image_id")

# The state fields that name a record to a person, most specific first.
_LABEL_KEYS = ("doc_number", "sku", "name")


async def depended_on(session: AsyncSession, company_id, needles: dict[str, list[str]], *,
                      besides=(), own_files: dict[str, set[str]] | None = None) -> set[str]:
    """The ids in ``needles`` something else depends on: another record mentions them
    (outside the records in ``besides``), or a file is kept on them other than the ones
    in ``own_files``, which the caller removes with the item."""
    return set(await _mentions(session, company_id, needles, besides=besides)) | await holding_files(
        session, company_id, needles, own_files=own_files)


def _keeps_file(state: dict, own: set[str]) -> bool:
    if state.get("attachments"):
        return True
    if any(f.get("id") not in own for f in state.get("files") or []):
        return True
    return bool(state.get("preview_image_id")) and state["preview_image_id"] not in own


async def holding_files(session: AsyncSession, company_id, entity_ids, *,
                        own_files: dict[str, set[str]] | None = None) -> set[str]:
    """The given ids that keep a file, besides the ones in ``own_files``."""
    own_files = own_files or {}
    ordered = sorted(set(entity_ids))
    found: set[str] = set()
    for start in range(0, len(ordered), _CHUNK):
        states = await session.execute(sa.select(Projection.entity_id, Projection.state).where(
            Projection.company_id == company_id, Projection.entity_id.in_(ordered[start:start + _CHUNK])))
        found |= {eid for eid, state in states if _keeps_file(state or {}, own_files.get(eid, set()))}
    return found


async def referrers(session: AsyncSession, company_id, entity_ids) -> dict[str, list[str]]:
    """For each given id another record mentions, the sorted labels of those records:
    a document's number, an item's SKU, else the record's name or id."""
    mentions = await _mentions(session, company_id, {e: [e] for e in entity_ids})
    named = sorted(set().union(*mentions.values())) if mentions else []
    labels: dict[str, str] = {}
    for start in range(0, len(named), _CHUNK):
        for eid, state in (await session.execute(sa.select(Projection.entity_id, Projection.state).where(
                Projection.company_id == company_id, Projection.entity_id.in_(named[start:start + _CHUNK])))).all():
            labels[eid] = next((str(state[k]) for k in _LABEL_KEYS if (state or {}).get(k)), eid)
    return {eid: sorted({labels.get(r, r) for r in found}) for eid, found in mentions.items()}


async def _mentions(session: AsyncSession, company_id, needles: dict[str, list[str]], *,
                    besides=()) -> dict[str, set[str]]:
    """For each id in ``needles`` that another record mentions, the ids of those
    records: any of the id's needles appears in the state or id of a record, or in the
    data of a ledger row, outside the ids themselves and the records in ``besides``."""
    own = set(needles) | set(besides)
    pairs = [(eid, n) for eid, ns in needles.items() for n in ns if n]
    found: dict[str, set[str]] = {}
    if len(pairs) > _CHUNK:
        # Reading every record again for each chunk takes time with the square of a large
        # import, so the needles that hold a UUID, as item ids do, are found in one read.
        by_uuid: dict[str, list[tuple[str, str]]] = {}
        rest = []
        for pair in pairs:
            held = re.search(_UUID, pair[1])
            (by_uuid.setdefault(held.group(), []) if held else rest).append(pair)
        pairs = rest
        for other, text in await _texts_holding(session, company_id, list(by_uuid), own) if by_uuid else ():
            for held in set(re.findall(_UUID, text)) & by_uuid.keys():
                for eid, n in by_uuid[held]:
                    if n in text:
                        found.setdefault(eid, set()).add(other)
    for start in range(0, len(pairs), _CHUNK):
        chunk = pairs[start:start + _CHUNK]
        terms = sorted({n for _, n in chunk})
        state_text = sa.cast(Projection.state, sa.Text)
        data_text = sa.cast(LedgerEntry.data, sa.Text)
        texts = [(eid, f"{eid}\n{text}") for eid, text in (await session.execute(
            sa.select(Projection.entity_id, state_text).where(
                Projection.company_id == company_id,
                sa.or_(*(state_text.contains(t, autoescape=True) for t in terms), *(Projection.entity_id.contains(t, autoescape=True) for t in terms)),
            ))).all() if eid not in own]
        texts += [(eid, text) for eid, text in (await session.execute(
            sa.select(LedgerEntry.entity_id, data_text).where(
                LedgerEntry.company_id == company_id, sa.or_(*(data_text.contains(t, autoescape=True) for t in terms)),
            ))).all() if eid not in own]
        for eid, n in chunk:
            hits = {other for other, text in texts if n in text}
            if hits:
                found.setdefault(eid, set()).update(hits)
    return found


async def _texts_holding(session: AsyncSession, company_id, uuids: list[str], own: set[str]) -> list[tuple[str, str]]:
    """The id and text of each record and ledger row outside ``own`` that holds one of ``uuids``."""
    def listed(values):
        return sa.select(sa.func.unnest(sa.literal(list(values), ARRAY(sa.Text))))

    texts: list[tuple[str, str]] = []
    for model, key, text in (
            (Projection, Projection.entity_id, Projection.entity_id + "\n" + sa.cast(Projection.state, sa.Text)),
            (LedgerEntry, LedgerEntry.id, sa.cast(LedgerEntry.data, sa.Text))):
        held = sa.func.regexp_matches(text, _UUID, "g").table_valued(
            sa.column("held", ARRAY(sa.Text))).render_derived().lateral()
        # A join, not a test per row: PostgreSQL would list the ids again for every record.
        holding = sa.select(key).join(held, sa.true()).where(
            model.company_id == company_id, model.entity_id.not_in(listed(own)), held.c.held[1].in_(listed(uuids)))
        texts += [(eid, body) for eid, body in (await session.execute(sa.select(model.entity_id, text).where(
            model.company_id == company_id, key.in_(holding.correlate(None))))).all()]
    return texts


async def release_from_imports(session: AsyncSession, company_id, entity_ids) -> None:
    """Take the given items out of every active import that lists them, so undoing the
    rest of the import still works. Runs inside the caller's transaction, which holds the
    company lock, and does not commit."""
    ids = set(entity_ids)
    if not ids:
        return
    batch_text = sa.cast(ImportBatch.entity_ids, sa.Text)
    for batch in (await session.execute(sa.select(ImportBatch).where(
            ImportBatch.company_id == company_id, ImportBatch.status == "active",
            sa.or_(*(batch_text.contains(f'"{e}"', autoescape=True) for e in sorted(ids))),
    ).with_for_update().execution_options(populate_existing=True))).scalars().all():
        kept = [e for e in batch.entity_ids or [] if e not in ids]
        if len(kept) != len(batch.entity_ids or []):
            batch.entity_ids = kept


async def locked_history(session: AsyncSession, company_id, entity_ids) -> tuple[str | None, set[str]]:
    """The company's lock date and the given ids with a ledger row dated on or before it.

    A row is dated by the date its data records (``ts``, ``issue_date`` or ``date``), else
    by when it was written, as a business day in the company's timezone."""
    from datetime import date as _date, datetime as _datetime

    from celerp.models.company import Company
    from celerp.services.business_time import business_date_at, business_date_of

    company = await session.get(Company, company_id)
    settings = (company.settings or {}) if company else {}
    lock = settings.get("lock_date")
    ids = sorted(set(entity_ids))
    if not lock or not ids:
        return lock, set()
    lock_day = _date.fromisoformat(lock)
    tz = settings.get("timezone")
    recorded = sa.func.coalesce(LedgerEntry.data["ts"].as_string(), LedgerEntry.data["issue_date"].as_string(),
                                LedgerEntry.data["date"].as_string())
    found: set[str] = set()
    for start in range(0, len(ids), _CHUNK):
        for eid, day, ts in (await session.execute(sa.select(LedgerEntry.entity_id, recorded, LedgerEntry.ts).where(
                LedgerEntry.company_id == company_id, LedgerEntry.entity_id.in_(ids[start:start + _CHUNK])))).all():
            if eid in found:
                continue
            try:
                when = business_date_of(day, tz) if day else (
                    business_date_at(ts, tz) if isinstance(ts, _datetime) else business_date_of(ts, tz))
            except ValueError:
                continue
            if _date.fromisoformat(when) <= lock_day:
                found.add(eid)
    return lock, found


async def require_unlocked_history(session: AsyncSession, company_id, entity_ids) -> None:
    """Refuse when any of the items has history inside the locked period."""
    lock, locked = await locked_history(session, company_id, entity_ids)
    if locked:
        raise HTTPException(status_code=409, detail=refusal(
            "erase.locked_period",
            f"Nothing was erased. {len(locked)} of the selected items have history dated on or before "
            f"{lock}, when the books are locked. Unlock the period in Settings > Accounting, erase them, "
            "then lock the period again.",
            count=len(locked), lock_date=lock))


async def erase_items(session: AsyncSession, company_id, entity_ids) -> None:
    """Remove the items and every ledger row of theirs, under the company's lock taken
    first. Runs inside the caller's transaction and does not commit; the caller has
    already checked they may go. Refused
    when any of them has history inside the locked period (``require_unlocked_history``)."""
    ids = sorted(set(entity_ids))
    if not ids:
        return
    await lock_company(session, company_id)
    await require_unlocked_history(session, company_id, ids)
    keys = {(state or {}).get("idempotency_key") for (state,) in (await session.execute(
        sa.select(Projection.state).where(Projection.company_id == company_id, among(Projection.entity_id, ids))))}
    # A file import's own row keys (celerp_inventory.services.import_operation_key) name nothing a connector syncs.
    keys = {k for k in keys if k and not k.startswith("import:")}
    if keys:
        company = await locked_company(session, company_id)
        settings = dict(company.settings or {})
        settings[ERASED_CONNECTOR_ITEMS] = sorted(keys | set(settings.get(ERASED_CONNECTOR_ITEMS, [])))
        company.settings = settings
    await session.execute(sa.delete(Projection).where(
        Projection.company_id == company_id, among(Projection.entity_id, ids)))
    await session.execute(sa.delete(LedgerEntry).where(
        LedgerEntry.company_id == company_id, among(LedgerEntry.entity_id, ids)))


def erased_from_connector(settings: dict, idem_key: str) -> bool:
    """True when the item a connector knows by ``idem_key`` was erased here."""
    return idem_key in settings.get(ERASED_CONNECTOR_ITEMS, ())
