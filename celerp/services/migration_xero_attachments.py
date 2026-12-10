# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Read Xero through Celerp's read-only Xero app on the relay, as one fetch machine with two jobs.

The snapshot job reads an organisation's books before any migration exists: the owner
signs in to Xero, sees which organisation the sign-in chose and starts the fetch. Each
read of each resource is written into a reserved scan as it arrives and the progress is
saved after it, so a Xero limit or a restart resumes at the first unread page. Once every
resource is read, the pages become one xero-snapshot.json that the scan store scans like
an upload. A stop or a failure deletes what was stored.

The attachments job runs after a Xero migration. A Xero export set carries no attachments. After the import, the owner signs in to Xero
once through Celerp's read-only Xero app on the relay, sees which organisation the sign-in
chose and starts the fetch. Celerp then lists the invoices, bills and credit notes that
have files, finds each one among the documents the migration imported by the key the
export set gave it, and attaches its files only when Xero's date, currency, total and
contact are the document's imported values. Documents that were not imported or differ
are listed with their file count and reason, never downloaded. Once files came from one
organisation, a sign-in to another is refused.

The fetch is resumable: the listing cursor is saved after each page and every file is
attached under an idempotency key from its Xero id, so a retry, a restart or fetching
again never attaches a file twice. A Xero limit pauses the fetch until it resets.
Finishing or stopping closes the Xero access at the relay."""
from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import uuid
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import httpx
from fastapi import HTTPException
from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.events.engine import find_event_by_idempotency
from celerp.json_text import dump_json
from celerp.importers.adapters.exports import xero
from celerp.importers.adapters.exports.xero import (PAGE_SIZE, PAGED, READ_PARAMS, REFUSABLE, SNAPSHOT_RESOURCES, TRIAL_BALANCE,
                                                     collection, document_key, year_end, year_ends)
from celerp.models.company import Company, User
from celerp.models.ledger import LedgerEntry
from celerp.models.migration import (
    MigrationAttachmentFetch,
    MigrationCleanupTask,
    MigrationRelayClose,
    MigrationEntityMap,
    MigrationRun,
    MigrationStatus,
)
from celerp.models.projections import Projection
from celerp.notifications import service as notification_service
from celerp.services import cloud_entitlement
from celerp.services import migration_scan_store as store
from celerp.services.attachments import FILE_ATTACHED_EVENTS, attach_file, store_file
from celerp.services.company_handoff_sender import cloud_json
from celerp.services.company_lock import hold_company, lock_company
from celerp.services.migration_core_sink import stage_file_cleanup
from celerp.services.money import round_money
from celerp.services.migrations import _close_at_relay_again, _try_xact_lock, run_cleanup_task
from ui.i18n import refusal_text, t

logger = logging.getLogger(__name__)

KINDS = ("Invoices", "CreditNotes")
ATTACHMENTS, SNAPSHOT = "attachments", "snapshot"
SNAPSHOT_FILE = "xero-snapshot.json"
LIVE = ("signing_in", "fetching", "waiting")
# Import statuses that move on by themselves to finished or ended.
_RUN_MOVING = (MigrationStatus.PREPARING.value, MigrationStatus.READY.value, MigrationStatus.RUNNING.value,
               MigrationStatus.RECONCILING.value, MigrationStatus.CANCEL_REQUESTED.value)
OPEN = (*LIVE, "confirming")  # holds Xero access at the relay; "confirming" waits for the owner
LOOP_S = 60
RETRY_S = 300
RETRY_LIMIT = 36  # failures that may pass, in a row, before the read ends: 3 hours
DOWNLOAD_S = 120
SALES_TYPES = ("ACCREC", "ACCRECCREDIT")


def document_keys(kind: str, doc: dict) -> list[str]:
    """The keys an import from a Xero export set gave this document, most specific first:
    ``S:`` for sales and ``P:`` for purchases, then its number, with the contact appended when
    the number was not unique. A document without a number was exported without one."""
    number = str(doc.get("CreditNoteNumber" if kind == "CreditNotes" else "InvoiceNumber") or "").strip()
    if not number:
        return []
    key = f"{'S' if doc.get('Type') in SALES_TYPES else 'P'}:{number}"
    contact = str((doc.get("Contact") or {}).get("Name") or "").strip()
    return [f"{key}|{contact}", key] if contact else [key]


def _document_id(kind: str, doc: dict) -> str:
    return str(doc.get("CreditNoteID" if kind == "CreditNotes" else "InvoiceID") or "")


def _idempotency_key(run_id: uuid.UUID, attachment_id: str) -> str:
    return f"xero-attachment:{run_id}:{attachment_id}"


def _next_operation(seed: uuid.UUID, current: uuid.UUID | None) -> uuid.UUID:
    """A fetch's operation id follows from the one before it (the first from *seed*: the
    run, or for a snapshot the user), so a start whose answer was lost, or two starts at
    once, ask the relay under the same id and it continues the same sign-in."""
    return uuid.uuid5(current or seed, "xero-attachments")


def _maker():
    import celerp.db  # resolved per call: the engine is replaced in tests and on reconfigure
    return lambda: AsyncSession(bind=celerp.db.engine, expire_on_commit=False)


async def _cloud(method: str, path: str, **kw) -> dict:
    return await cloud_json(method, path, unconfirmed="migration.xero_att_unconfirmed",
                            account_needed="migration.xero_att_account_needed", **kw)


async def _relay_fetch_status(method: str, cloud_id: str) -> tuple[int | None, str | None]:
    """The one plain status call on a relay fetch (GET to look, DELETE to close): the HTTP
    status and the fetch status the relay showed. (None, None) when it gave no answer or
    no account key is stored; a status of None when the answer carried none. Never asked
    again here: each caller decides what an answer means."""
    try:
        answer = await cloud_entitlement.authenticated_request(method, f"/xero-attachments/{cloud_id}")
    except (httpx.HTTPError, TimeoutError):
        return None, None
    if answer is None:
        return None, None
    try:
        status = answer.json().get("status") if answer.is_success else None
    except (ValueError, AttributeError):
        status = None
    return answer.status_code, status


async def closed_at_relay(cloud_id: str) -> bool:
    """Ask the relay to close a Xero access; whether it confirmed the access closed (a 2xx
    whose fetch shows "closed"), or no longer knows the fetch (404). No answer, no stored
    account key, a fetch still shown open, or any other answer is not a close."""
    code, status = await _relay_fetch_status("DELETE", cloud_id)
    return code == 404 or status == "closed"


async def owe_closes(cloud_ids: Iterable[str | None], session: AsyncSession) -> None:
    """Record, in *session*'s transaction, each relay fetch whose close is owed: written by
    the same transaction that ends or deletes the reads holding them, so the close is owed
    exactly when that commits, whatever stops the process after. A transaction rolled back
    leaves its reads open and owes nothing. close_owed asks the relay once it commits; the
    fetch loop and the startup sweep ask again until the relay confirms."""
    owed = sorted({cloud_id for cloud_id in cloud_ids if cloud_id})
    if owed:
        await session.execute(
            pg_insert(MigrationRelayClose).values([{"cloud_id": c} for c in owed]).on_conflict_do_nothing())


async def close_owed(cloud_ids: Iterable[str | None]) -> int:
    """Ask the relay to close each owed access, with nothing held, and forget each close it
    confirms. Returns how many are still owed: those are asked again every fetch loop round
    and at startup (sweep_cleanup_tasks), and never keep the owner from what they did."""
    owed = sorted({cloud_id for cloud_id in cloud_ids if cloud_id})
    closed = [cloud_id for cloud_id in owed if await closed_at_relay(cloud_id)]
    if closed:
        async with _maker()() as s:
            await s.execute(delete(MigrationRelayClose).where(MigrationRelayClose.cloud_id.in_(closed)))
            await s.commit()
    if len(closed) < len(owed):
        logger.warning("The relay did not confirm %d Xero access close(s); asked again next round",
                       len(owed) - len(closed))
    return len(owed) - len(closed)


async def end_reads(session: AsyncSession, which, *, stop: bool = False) -> list[str]:
    """End the Xero reads *which* selects, the one way a read ends whatever ends it: its Stop,
    a company reset or a restore over the company, a discard, or its login removed. Deletes
    their rows, or with *stop* keeps each open one as stopped for its page, and owes each
    one's relay close in this transaction. Returns the scans they stored, for forget_scans
    once the transaction has ended."""
    if stop:
        ending = (update(MigrationAttachmentFetch).where(which, MigrationAttachmentFetch.status.in_(OPEN))
                  .values(status="stopped", next_attempt_at=None))
    else:
        ending = delete(MigrationAttachmentFetch).where(which)
    ended = (await session.execute(ending.returning(MigrationAttachmentFetch.cloud_id,
                                                    MigrationAttachmentFetch.scan_token))).all()
    await owe_closes([cloud_id for cloud_id, _ in ended], session)
    return [scan for _, scan in ended if scan]


async def forget_scans(scans: Iterable[str]) -> None:
    """Delete what each scan of *scans* holds once no read keeps it, after the transaction that
    ended the reads, committed or not: a read whose ending rolled back is still open and keeps
    its scan, and a finished read keeps the scan it assembled."""
    scans = sorted(set(scans))
    if not scans:
        return
    async with _maker()() as s:
        kept = set((await s.scalars(select(MigrationAttachmentFetch.scan_token).where(
            MigrationAttachmentFetch.scan_token.in_(scans),
            MigrationAttachmentFetch.status.in_((*OPEN, "done"))))).all())
    for scan in scans:
        if scan not in kept:
            store.delete_scan(scan)


async def end_login_reads(session: AsyncSession, user_id: uuid.UUID) -> list[str]:
    """End every Xero read *user_id* started (end_reads). The caller holds the login's row
    (provisioning.hold_owner), as every start does before it writes, so none is written
    meanwhile."""
    return await end_reads(session, MigrationAttachmentFetch.started_by_user_id == user_id)


def _of_company(company_id: uuid.UUID):
    """Every Xero read *company_id* started, whoever started it: its snapshot reads and its
    imports' attachment fetches."""
    runs = select(MigrationRun.id).where(MigrationRun.company_id == company_id)
    return or_(MigrationAttachmentFetch.started_in_company_id == company_id,
               MigrationAttachmentFetch.migration_run_id.in_(runs))


async def end_company_reads(session: AsyncSession, company_id: uuid.UUID) -> list[str]:
    """End every Xero read *company_id* started, open or ended (end_reads). The caller holds
    the company FOR UPDATE, which a start's hold_company waits for, so none is written
    meanwhile."""
    return await end_reads(session, _of_company(company_id))


async def open_company_reads(session: AsyncSession, company_id: uuid.UUID) -> list[tuple[str, int]]:
    """The open Xero reads a reset of *company_id* would end: each starter's name and how many."""
    rows = await session.execute(
        select(User.name, func.count()).select_from(MigrationAttachmentFetch)
        .join(User, User.id == MigrationAttachmentFetch.started_by_user_id)
        .where(_of_company(company_id), MigrationAttachmentFetch.status.in_(OPEN))
        .group_by(User.name).order_by(User.name))
    return [(name, n) for name, n in rows.all()]


def _require_xero(run: MigrationRun) -> None:
    if run.source_system != "xero":
        raise HTTPException(status_code=409, detail=t("migration.xero_att_only_xero"))
    if run.status not in (MigrationStatus.READY_TO_FINALIZE.value, MigrationStatus.COMPLETED.value):
        raise HTTPException(status_code=409, detail=t("migration.xero_att_not_imported"))


async def _row(session: AsyncSession, run_id: uuid.UUID) -> MigrationAttachmentFetch | None:
    return await session.scalar(
        select(MigrationAttachmentFetch).where(MigrationAttachmentFetch.migration_run_id == run_id))


async def _locked_row(session: AsyncSession, run: MigrationRun) -> MigrationAttachmentFetch | None:
    """The fetch as committed, held under the run company's lock, which judges the request again first."""
    await lock_company(session, run.company_id)
    return await session.scalar(
        select(MigrationAttachmentFetch).where(MigrationAttachmentFetch.migration_run_id == run.id)
        .with_for_update().execution_options(populate_existing=True))


async def view(session: AsyncSession, run: MigrationRun) -> dict:
    """The fetch as the owner sees it: its status, the organisation, the files attached of
    those found, the documents not imported, and while signing in the Xero sign-in link."""
    row = await _row(session, run.id)
    if row is None:
        return {"status": "none", "organisation": "", "error": "", "attached": 0, "total": 0, "unmatched": [],
                "resume_at": None}
    progress = row.progress or {}
    out = {"status": row.status, "operation_id": str(row.operation_id), "organisation": row.organisation,
           "error": row.error, "attached": int(progress.get("attached", 0)), "total": int(progress.get("total", 0)),
           "unmatched": list(progress.get("unmatched", [])), "resume_at": _resume_at(row)}
    return await _with_authorize_url(row, out)


def _resume_at(row: MigrationAttachmentFetch) -> str | None:
    return row.next_attempt_at.isoformat() if row.status == "waiting" and row.next_attempt_at else None


async def _with_authorize_url(row: MigrationAttachmentFetch, out: dict) -> dict:
    """*out* with the Xero sign-in link while the fetch waits for the sign-in."""
    if row.status == "signing_in" and row.cloud_id:
        try:
            out["authorize_url"] = (await _cloud("GET", f"/xero-attachments/{row.cloud_id}")).get("authorize_url")
        except Exception:  # the link is shown again on the next poll
            logger.info("Xero sign-in link for fetch %s not available right now", row.cloud_id)
    return out


def _reviewed(row: MigrationAttachmentFetch | None, operation: uuid.UUID) -> MigrationAttachmentFetch | None:
    """*row* when it still holds the operation the person reviewed. Every start after a fetch
    ended, and every sign-in to another organisation, is a new operation in the same row, and
    an operation's organisation is written once, by its sign-in. So a confirm or stop from a
    page showing an earlier operation is refused, never applied to the one that replaced it."""
    if row is not None and row.operation_id != operation:
        raise HTTPException(status_code=409, detail=t("migration.xero_att_operation_changed"))
    return row


async def _confirm_row(session: AsyncSession, row: MigrationAttachmentFetch | None, operation: uuid.UUID) -> None:
    """Bind the fetch to the organisation its sign-in chose, as the owner saw it in
    *operation*, and start reading. Refused when no sign-in is waiting for it."""
    row = _reviewed(row, operation)
    if row is None or row.status != "confirming" or not row.tenant_id:
        raise HTTPException(status_code=409, detail=t("migration.xero_att_confirm_gone"))
    row.bound_tenant_id, row.bound_organisation = row.tenant_id, row.organisation
    row.status, row.error, row.next_attempt_at = "fetching", "", None
    await session.commit()


async def _stop_row(session: AsyncSession, row: MigrationAttachmentFetch | None, operation: uuid.UUID) -> None:
    """End the open fetch of *operation*, close its Xero access and delete what a snapshot stored."""
    row = _reviewed(row, operation)
    if row is not None and row.status in OPEN:
        cloud_id = row.cloud_id
        scans = await end_reads(session, MigrationAttachmentFetch.id == row.id, stop=True)
        await session.commit()
        await close_owed([cloud_id])
        await forget_scans(scans)
    else:
        await session.commit()


async def start(session: AsyncSession, run: MigrationRun, user_id: uuid.UUID) -> dict:
    """Start fetching, or return the fetch already under way. Starting while signing in
    returns the same sign-in link; starting after a fetch ended starts a new one. The
    caller turns cloud refusals into HTTP errors (company_handoff_sender.as_http).

    The relay is asked with no lock held. The fetch is then written under the company lock
    only if no other start, confirm, stop or fetch round changed it meanwhile; otherwise it
    is shown as it is now."""
    _require_xero(run)
    row = await _row(session, run.id)
    if row is not None and row.status in ("fetching", "waiting"):
        return await view(session, run)
    seen = None if row is None else (row.operation_id, row.status)
    if row is None or row.status != "signing_in":
        operation = _next_operation(run.id, row.operation_id if row else None)
    else:
        operation = row.operation_id
    created = await _cloud("POST", "/xero-attachments", payload={"operation_id": str(operation)}, expected=201)
    cloud_id = str(created.get("id") or "") or None
    row = await _locked_row(session, run)
    if (None if row is None else (row.operation_id, row.status)) != seen:
        # Nothing written: a relay fetch no read holds is closed, and the locks go before
        # the relay is read again.
        lost = [cloud_id] if row is None or row.cloud_id != cloud_id else []
        await owe_closes(lost, session)
        await session.commit()
        await close_owed(lost)
        return await view(session, run)
    # Signing in to another organisation replaces the read waiting for confirmation: its
    # access is owed a close in the transaction that replaces it.
    replaced = [row.cloud_id] if row is not None and row.status in OPEN and row.cloud_id != cloud_id else []
    await owe_closes(replaced, session)
    if row is None:
        row = MigrationAttachmentFetch(migration_run_id=run.id, started_by_user_id=user_id)
        session.add(row)
    if row.operation_id != operation:
        row.progress, row.organisation, row.error, row.next_attempt_at = {}, "", "", None
        row.tenant_id = None
    row.operation_id, row.status, row.started_by_user_id = operation, "signing_in", user_id
    row.cloud_id = cloud_id
    await session.commit()
    await close_owed(replaced)
    out = await view(session, run)
    out["authorize_url"] = created.get("authorize_url") or out.get("authorize_url")
    return out


async def confirm(session: AsyncSession, run: MigrationRun, operation: uuid.UUID) -> dict:
    """The owner saw the organisation the sign-in chose and starts fetching from it, which
    binds these books to it. Refused when no sign-in is waiting for it."""
    _require_xero(run)
    await _confirm_row(session, await _locked_row(session, run), operation)
    return await view(session, run)


async def stop(session: AsyncSession, run: MigrationRun, operation: uuid.UUID) -> dict:
    """End a fetch in progress and close its Xero access. Files already attached stay."""
    await _stop_row(session, await _locked_row(session, run), operation)
    return await view(session, run)


# ── The snapshot job ─────────────────────────────────────────────────────────

def _started_in(company_id: uuid.UUID | None):
    """A snapshot read belongs to the company it was started from, or to none for a login
    with no company: another company of the same login never sees, takes over or replaces it."""
    column = MigrationAttachmentFetch.started_in_company_id
    return column.is_(None) if company_id is None else column == company_id


async def _snapshot_row(session: AsyncSession, user_id, company_id: uuid.UUID | None, *,
                        lock: bool = False) -> MigrationAttachmentFetch | None:
    """The fetch a start from *company_id* acts on: the company's own, or else the one the
    login started before it had a company, which it can no longer reach and is replaced."""
    column = MigrationAttachmentFetch.started_in_company_id
    query = select(MigrationAttachmentFetch).where(
        MigrationAttachmentFetch.job == SNAPSHOT, MigrationAttachmentFetch.started_by_user_id == user_id,
        _started_in(company_id) if company_id is None else or_(column == company_id, column.is_(None)),
    ).order_by(column.is_(None)).limit(1)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await session.scalar(query)


async def _owned_snapshot(session: AsyncSession, fetch_id: uuid.UUID, owner: store.ScanOwner,
                          company_id: uuid.UUID | None, *, lock: bool = False) -> MigrationAttachmentFetch:
    """The caller's own snapshot fetch, started from the same company; anyone else's is not found."""
    query = select(MigrationAttachmentFetch).where(MigrationAttachmentFetch.id == fetch_id,
                                                   MigrationAttachmentFetch.job == SNAPSHOT,
                                                   MigrationAttachmentFetch.started_by_user_id == owner[1],
                                                   _started_in(company_id))
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = await session.scalar(query)
    if row is None or row.scan_owner != store.owner_json(owner):
        raise HTTPException(status_code=404, detail=t("migration.err_not_found"))
    return row


def _kept_until(row: MigrationAttachmentFetch) -> datetime | None:
    """Until when the scan a finished read assembled is kept: None once it was moved in,
    discarded or expired."""
    return store.kept_until(row.scan_token) if row.status == "done" else None


def _finished_scan(row: MigrationAttachmentFetch) -> str | None:
    """The scan a finished read assembled, while it is kept."""
    return row.scan_token if _kept_until(row) else None


async def _snapshot_view(row: MigrationAttachmentFetch) -> dict:
    """The snapshot fetch as the owner sees it: its status, the organisation, the pages
    read of each resource, once done the scan it opened, and after a failure what to do."""
    progress = row.progress or {}
    out = {"fetch_id": str(row.id), "operation_id": str(row.operation_id), "status": row.status, "organisation": row.organisation, "error": row.error,
           "pages": {r: int(progress[r]) for r in SNAPSHOT_RESOURCES if progress.get(r)},
           "resume_at": _resume_at(row), "scan_token": _finished_scan(row),
           "kept_until": kept.date().isoformat() if (kept := _kept_until(row)) else None,
           "next_action": progress.get("next_action", "connect") if row.status == "failed" else None}
    return await _with_authorize_url(row, out)


async def start_snapshot(session: AsyncSession, owner: store.ScanOwner, company_id: uuid.UUID | None) -> dict:
    """Start reading the books from Xero, or return the fetch already open or finished. A
    login holds one fetch in each company it starts from (and one with no company); a
    finished read is returned until it is moved in or discarded, and starting after that,
    or after a fetch that stopped or failed, starts a new one in its place. The scan the pages go into is reserved
    first, so a store that cannot write refuses the start before Xero is asked. The caller
    turns cloud refusals into HTTP errors (company_handoff_sender.as_http).

    The relay is asked with no lock held. The fetch is then written only if no other start,
    confirm, stop or fetch round changed it meanwhile; otherwise it is shown as it is now."""
    user_id = owner[1]
    row = await _snapshot_row(session, user_id, company_id)
    if row is not None and row.scan_owner == store.owner_json(owner) and (row.status in OPEN or _finished_scan(row)):
        return await _snapshot_view(row)
    seen = None if row is None else (row.operation_id, row.status)
    # The first operation follows from the login and the company, so two companies never
    # ask the relay under the same id and never continue each other's sign-in.
    operation = _next_operation(uuid.uuid5(user_id, str(company_id)), row.operation_id if row else None)
    await session.rollback()  # nothing is held while the store and the relay are asked
    token = store.reserve(owner)
    try:
        created = await _cloud("POST", "/xero-attachments", payload={"operation_id": str(operation)}, expected=201)
    except BaseException:
        store.delete_scan(token)
        raise
    cloud_id = str(created.get("id") or "") or None

    async def lost(current: MigrationAttachmentFetch | None) -> dict:
        """Nothing written: the scan reserved is deleted and a relay fetch no read holds is
        owed a close, then the locks go."""
        store.delete_scan(token)
        unheld = [cloud_id] if current is None or current.cloud_id != cloud_id else []
        await owe_closes(unheld, session)
        await session.commit()
        await close_owed(unheld)
        if current is None:
            raise HTTPException(status_code=409, detail=t("migration.xero_att_confirm_gone"))
        return await _snapshot_view(current)

    # The company is held until the read is written: a reset either waits for it and then
    # finds the read open, or went first and this start keeps nothing.
    if company_id is not None and not await hold_company(session, company_id):
        return await lost(None)
    # The login's row serialises its starts: one snapshot fetch per login in each company. A
    # login removed meanwhile keeps nothing.
    if await session.scalar(select(User.id).where(User.id == user_id).with_for_update(key_share=True)) is None:
        return await lost(None)
    row = await _snapshot_row(session, user_id, company_id, lock=True)
    if row is not None and (row.operation_id, row.status) != seen:
        return await lost(row)
    previous, replaced = None, []
    if row is None:
        row = MigrationAttachmentFetch(job=SNAPSHOT, started_by_user_id=user_id)
        session.add(row)
    else:
        # An open read this start replaces is owed its close in the replacing transaction.
        previous = row.scan_token
        replaced = [row.cloud_id] if row.status in OPEN and row.cloud_id != cloud_id else []
        await owe_closes(replaced, session)
    row.started_in_company_id = company_id
    row.operation_id, row.status, row.cloud_id = operation, "signing_in", cloud_id
    row.scan_owner, row.scan_token = store.owner_json(owner), token
    # The company's fiscal year start is kept for an organisation that gives Xero no year end.
    settings = await session.scalar(select(Company.settings).where(Company.id == company_id)) if company_id else None
    row.progress = {"fiscal_year_start": (settings or {}).get("fiscal_year_start")} if company_id else {}
    row.organisation, row.error, row.tenant_id, row.next_attempt_at = "", "", None, None
    row.bound_tenant_id, row.bound_organisation = None, ""
    await session.commit()
    if previous is not None and previous != token:
        store.delete_scan(previous)
    await close_owed(replaced)
    out = await _snapshot_view(row)
    out["authorize_url"] = created.get("authorize_url") or out.get("authorize_url")
    return out


async def snapshot_view(session: AsyncSession, fetch_id: uuid.UUID, owner: store.ScanOwner,
                        company_id: uuid.UUID | None) -> dict:
    return await _snapshot_view(await _owned_snapshot(session, fetch_id, owner, company_id))


async def confirm_snapshot(session: AsyncSession, fetch_id: uuid.UUID, owner: store.ScanOwner,
                           company_id: uuid.UUID | None, operation: uuid.UUID) -> dict:
    """The owner saw the organisation the sign-in chose and starts reading from it."""
    row = await _owned_snapshot(session, fetch_id, owner, company_id, lock=True)
    await _confirm_row(session, row, operation)
    return await _snapshot_view(row)


async def stop_snapshot(session: AsyncSession, fetch_id: uuid.UUID, owner: store.ScanOwner,
                        company_id: uuid.UUID | None, operation: uuid.UUID) -> dict:
    """End the fetch, close its Xero access and delete the pages read so far. On a finished
    read this is its Discard: the scan it assembled goes and the next start signs in again."""
    row = await _owned_snapshot(session, fetch_id, owner, company_id, lock=True)
    if _reviewed(row, operation).status == "done":
        scan, row.status = row.scan_token, "stopped"  # its Xero access was closed when it finished
        await session.commit()
        await forget_scans([scan])
    else:
        await _stop_row(session, row, operation)
    return await _snapshot_view(row)


async def _attached_any(session: AsyncSession, run_id: uuid.UUID) -> bool:
    """Whether a file fetched for this migration was attached."""
    return await session.scalar(select(LedgerEntry.id).where(
        LedgerEntry.idempotency_key.startswith(_idempotency_key(run_id, ""), autoescape=True)).limit(1)) is not None


def _xero_date(doc: dict) -> str | None:
    """The document's date as YYYY-MM-DD, from DateString or Xero's /Date(ms)/ form."""
    from celerp.connectors.xero import xero_when
    if isinstance(doc.get("DateString"), str) and len(doc["DateString"]) >= 10:
        return doc["DateString"][:10]
    when = xero_when(doc.get("Date"))
    return when.date().isoformat() if when else None


def _total(value, currency: str) -> Decimal | None:
    try:
        return round_money(Decimal(str(value)), currency) if value is not None and currency else None
    except (InvalidOperation, ValueError):
        return None


def differences(doc: dict, imported: dict) -> list[str]:
    """The fields of Xero's *doc* that differ from the *imported* document's source values:
    date, currency, total and contact. A value missing on either side differs."""
    currency = str(imported.get("currency") or "").upper()
    same = {
        "date": _xero_date(doc) is not None and _xero_date(doc) == imported.get("issue_date"),
        "currency": bool(currency) and str(doc.get("CurrencyCode") or "").upper() == currency,
        "total": _total(doc.get("Total"), currency) is not None
        and _total(doc.get("Total"), currency) == _total(imported.get("total"), currency),
        "contact": bool(imported.get("contact_name")) and str((doc.get("Contact") or {}).get("Name") or "")
        .strip().casefold() == str(imported["contact_name"]).strip().casefold(),
    }
    return [field for field, ok in same.items() if not ok]


# ── Fetching ─────────────────────────────────────────────────────────────────

class _Pause(Exception):
    """Stop this round: the fetch was saved with its new status and when to try again."""


class _PartMissing(Exception):
    """A stored page of *resource* the snapshot is assembled from is missing or unreadable."""

    def __init__(self, resource: str) -> None:
        super().__init__(resource)
        self.resource = resource


class _Fetch:
    """One round of one fetch. Every write is conditional on the fetch still being the
    same operation in a live status, so a stop or a new fetch wins over a round in flight."""

    def __init__(self, run: MigrationRun | None, row: MigrationAttachmentFetch, now: datetime) -> None:
        self.snapshot = row.job == SNAPSHOT
        self.row_id, self.operation, self.cloud_id = row.id, row.operation_id, row.cloud_id
        self.status, self.progress, self.now = row.status, dict(row.progress or {}), now
        self.user_id = row.started_by_user_id
        self.run_id = run.id if run is not None else None
        self.company_id = run.company_id if run is not None else row.started_in_company_id
        self.scan_token = row.scan_token
        self.scan_owner = tuple(row.scan_owner) if row.scan_owner else None
        self.organisation = row.organisation
        self.tenant_id, self.bound_tenant_id = row.tenant_id, row.bound_tenant_id
        self.bound_organisation = row.bound_organisation

    async def save(self, **values) -> bool:
        async with _maker()() as s:
            saved = await self._update(s, values)
            await s.commit()
            return saved

    async def _update(self, s: AsyncSession, values: dict) -> bool:
        """Write *values* in *s* while this operation is still live; whether it was."""
        result = await s.execute(update(MigrationAttachmentFetch).where(
            MigrationAttachmentFetch.id == self.row_id, MigrationAttachmentFetch.operation_id == self.operation,
            MigrationAttachmentFetch.status.in_(LIVE)).values(**values))
        return result.rowcount == 1

    async def still_live(self) -> bool:
        async with _maker()() as s:
            status = await s.scalar(select(MigrationAttachmentFetch.status).where(
                MigrationAttachmentFetch.id == self.row_id, MigrationAttachmentFetch.operation_id == self.operation))
        return status in LIVE

    async def fail(self, message: str, next_action: str = "connect") -> None:
        """End the fetch with *message*; a snapshot also says what the owner does next
        ("sign_in" to Celerp, or "connect" to Xero again) and deletes what it stored."""
        values = {"status": "failed", "error": message, "next_attempt_at": None}
        if self.snapshot:
            values["progress"] = {**self.progress, "next_action": next_action}
        await self.end(values)
        store.delete_scan(self.scan_token)
        raise _Pause

    async def end(self, values: dict, notice=None) -> bool:
        """End this operation with *values* (a terminal status) while it is still live, its
        relay close owed and *notice* written in the same transaction; then ask the relay.
        Whether this round ended it: an operation already ended or replaced owed its close then."""
        async with _maker()() as s:
            ended = await self._update(s, values)
            if ended:
                if notice is not None:
                    await notice(s)
                await owe_closes([self.cloud_id], s)
            await s.commit()
        if ended:
            await close_owed([self.cloud_id])
        return ended

    async def relay(self, path: str, params: dict | None = None, *, total_s: float = 35,
                    refusable: bool = False, file: str | None = None) -> httpx.Response | str:
        """One read through the relay, and the one place an answer is classed. A Xero limit
        pauses the fetch until it resets; a failure that may pass by itself (no answer, a 5xx)
        is asked again (retry_later); a refusal the relay explains (sign-in, access ended)
        ends the fetch with that reason, and a books read a relay released before this app does
        not serve ends it saying the online service is not updated yet; any other answer that is not a 200 is a refusal
        asking again will not lift (refused), and so is an answer too large for the relay to
        pass on (413). The reason, instead of an answer, when the read may go without the
        part: Xero refused a part the snapshot may skip (*refusable*), or the *file* being
        downloaded is too large."""
        try:
            response = await cloud_entitlement.authenticated_request("GET", path, params=params, total_s=total_s)
        except (httpx.HTTPError, TimeoutError):
            await self.retry_later(path)
        if response is None or response.status_code == 401:
            await self.fail(t("migration.xero_att_account_needed"), "sign_in")
        if response.status_code == 429:
            wait = _retry_after(response)
            if response.headers.get("x-rate-limit-problem", "").lower() == "day":
                await self.save(status="waiting", next_attempt_at=self.now + timedelta(seconds=wait),
                                error=t("migration.xero_att_daily_limit"))
            else:
                await self.save(next_attempt_at=self.now + timedelta(seconds=wait))
            raise _Pause
        if response.status_code in (404, 409):
            if not self.snapshot:
                await self.fail(_detail(response) or t("migration.xero_att_ended"))
            behind = response.status_code == 404 and "/api/" in path and await self.relay_knows_sign_in()
            await self.fail(t("migration.xero_snapshot_relay_behind" if behind else "migration.xero_snapshot_not_granted"))
        if response.status_code >= 500:
            await self.retry_later(path)
        if response.status_code == 403:
            return await self.refused(path, t("migration.xero_read_refused", part=_part(path)), skippable=refusable)
        if response.status_code == 413:
            if file is not None:
                return await self.refused(path, t("migration.xero_att_too_large", file=file), skippable=True)
            return await self.refused(path, t("migration.xero_read_too_large", part=_part(path)), skippable=refusable)
        if response.status_code != 200:
            await self.refused(path, t("migration.xero_read_blocked", part=_part(path),
                                       detail=_detail(response) or response.status_code))
        self.progress.pop("retries", None)
        return response

    async def relay_knows_sign_in(self) -> bool:
        """Whether the relay still holds this read's sign-in as connected. A books read the
        relay answers 404 while it does is a read that relay does not serve: it was released
        before this app."""
        code, status = await _relay_fetch_status("GET", self.cloud_id)
        return code == 200 and status == "connected"

    async def read(self, path: str, params: dict | None = None, *, records: str | None = None,
                   refusable: bool = False) -> dict | None:
        """The JSON object one read gave (relay). A 200 Celerp cannot use (not JSON, not an
        object, or without the *records* list asked for) is missing evidence, never no records:
        it is refused. None when Xero refused a part the snapshot may go without."""
        response = await self.relay(path, params, refusable=refusable)
        if isinstance(response, str):
            return None
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or (records is not None and collection(records, body) is None):
            await self.refused(path, t("migration.xero_read_unusable", part=_part(path)))
        return body

    async def refused(self, path: str, message: str, *, skippable: bool = False) -> str:
        """The one end of a read that asking again will not lift by itself. A part the read may
        go without (*skippable*) is passed over and *message* returned: a snapshot records the
        part as not readable (Xero refusing Overpayments or Prepayments) and goes on to the
        next; a file is left unattached with *message* as its reason. Any other ends the fetch
        (fail) with *message*, which names the part, why and what to do; Xero is not asked
        again."""
        if skippable:
            if self.snapshot:
                self.progress["unreadable"] = [*self.progress.get("unreadable", []), _part(path)]
            return message
        await self.fail(message)

    async def retry_later(self, path: str) -> None:
        """A failure that may pass by itself: ask again in RETRY_S, at most RETRY_LIMIT times in
        a row; then the read ends (refused) saying how long it waited."""
        tries = int(self.progress.get("retries", 0)) + 1
        if tries > RETRY_LIMIT:
            await self.refused(path, t("migration.xero_read_no_answer", part=_part(path),
                                       hours=RETRY_S * RETRY_LIMIT // 3600))
        self.progress["retries"] = tries
        await self.save(progress=self.progress, next_attempt_at=self.now + timedelta(seconds=RETRY_S))
        raise _Pause

    async def not_read(self) -> None:
        """The disk did not answer for what the read stored: nothing is let go and the round is
        taken again in RETRY_S, for as long as the scan is kept (its own window ends the read)."""
        await self.save(next_attempt_at=self.now + timedelta(seconds=RETRY_S))
        raise _Pause

    async def signing_in(self) -> bool:
        """Whether the owner has signed in; a sign-in that failed or ran out ends the fetch."""
        if not self.cloud_id:
            await self.fail(t("migration.xero_att_ended"))
        fetch = await self.read(f"/xero-attachments/{self.cloud_id}")
        status = fetch.get("status")
        if status == "connected":
            organisation, tenant = str(fetch.get("organisation") or "")[:200], str(fetch.get("tenant_id") or "")[:64]
            if not tenant:
                await self.fail(t("migration.xero_att_ended"))
            if not self.snapshot and self.bound_tenant_id and tenant != self.bound_tenant_id:
                async with _maker()() as s:
                    attached = await _attached_any(s, self.run_id)
                if attached:
                    await self.fail(t("migration.xero_att_other_org", organisation=organisation or "Xero",
                                      bound=self.bound_organisation or "Xero"))
            # The owner sees the organisation and starts the fetch (confirm).
            await self.save(status="confirming", organisation=organisation, tenant_id=tenant, error="",
                            progress=self.progress, next_attempt_at=None)
            return False
        if status == "signing_in":
            return False
        await self.fail(t("migration.xero_snapshot_not_granted") if self.snapshot
                        else str(fetch.get("error") or "") or t("migration.xero_att_ended"))
        return False

    async def run(self) -> None:
        if self.status == "signing_in":
            await self.signing_in()
            return
        if not self.tenant_id or self.tenant_id != self.bound_tenant_id:
            await self.fail(t("migration.xero_att_other_org", organisation=self.organisation or "Xero",
                              bound=self.bound_organisation or "Xero"))
        if self.status == "waiting":
            await self.save(status="fetching", error="", next_attempt_at=None)
        if self.snapshot:
            await self.read_snapshot()
            return
        self.by_numbers = await self.by_number()
        phase = self.progress.get("phase")
        if phase is None:
            # A new fetch, or one an older version saved with only an attachment cursor: an
            # export-set run surveys every document from the first before attaching any.
            phase = "survey" if self.by_numbers else "attach"
            if self.by_numbers:
                self.progress.update(kind=0, page=1)
        kind_index, page = int(self.progress.get("kind", 0)), int(self.progress.get("page", 1))
        while kind_index < len(KINDS) or phase == "survey":
            if kind_index == len(KINDS):
                # Attaching reads every document again from the first: count from nothing.
                phase, kind_index, page = "attach", 0, 1
                self.progress.update(attached=0, total=0, unmatched=[])
            else:
                kind = KINDS[kind_index]
                rows = collection(kind, await self.read(f"/xero-attachments/{self.cloud_id}/api/{kind}",
                                                        {"page": page}, records=kind))
                if not rows:
                    kind_index, page = kind_index + 1, 1
                elif phase == "survey":
                    await self.survey(kind, rows)
                    page += 1
                else:
                    counts = await self.page(kind, rows)
                    page += 1
                    self.progress = {**self.progress,
                                     "attached": self.progress.get("attached", 0) + counts["attached"],
                                     "total": self.progress.get("total", 0) + counts["total"],
                                     "unmatched": self.progress.get("unmatched", []) + counts["unmatched"]}
            self.progress.update(phase=phase, kind=kind_index, page=page)
            if not await self.save(progress=self.progress, next_attempt_at=None):
                return
        await self.finished()

    def _params(self, resource: str, value) -> dict | None:
        """The parameters of the read at cursor *value*, or None when the resource is read."""
        if resource in PAGED:
            return {"page": str(value or 1), **READ_PARAMS[resource]}
        if resource == TRIAL_BALANCE:
            dates = self._balance_dates()
            return {"date": dates[value or 0].isoformat()} if (value or 0) < len(dates) else None
        return {}

    def _next(self, resource: str, value, body: dict):
        """The cursor after a read of *body*, or None when it was the resource's last read:
        a paged list ends at the first read short of PAGE_SIZE. The organisation sets the
        financial year end (xero.year_end), and the earliest and latest record dates seen set
        the first and last trial balance dates."""
        rows = collection(resource, body) or []
        if resource == "Organisation":
            organisation = rows[0] if rows and isinstance(rows[0], dict) else {}
            self.progress["year_end"] = list(year_end(organisation, self.progress.get("fiscal_year_start"))[0])
        if resource in PAGED:
            from celerp.connectors.xero import xero_when
            seen = [w.date().isoformat() for w in map(xero_when, (r.get("Date") for r in rows if isinstance(r, dict)))
                    if w]
            seen += [self.progress[k] for k in ("first_date", "last_date") if self.progress.get(k)]
            if seen:
                self.progress.update(first_date=min(seen), last_date=max(seen))
            return int(value or 1) + 1 if len(rows) >= PAGE_SIZE else None
        return int(value or 0) + 1 if resource == TRIAL_BALANCE else None

    def _balance_dates(self) -> list[date]:
        """The trial balance dates: each financial year end from the earliest record through
        the last date, the read's date and the last date, so activity the records do not carry
        is corrected up to each. The read's date is the day the trial balances were first asked
        for, kept so a read resumed after midnight asks for the same dates. The last date is the
        latest record's when a record is dated after the read (Xero's trial balance at a date
        counts only records up to it). Records with no date still get the read's date: the
        balances are evidence of their own."""
        ends = self.progress.get("year_end")
        if not ends:
            return []
        today = date.fromisoformat(self.progress.setdefault("read_on", self.now.date().isoformat()))
        first = date.fromisoformat(self.progress.get("first_date") or today.isoformat())
        last = max(today, date.fromisoformat(self.progress.get("last_date") or first.isoformat()))
        return sorted({*year_ends(tuple(ends), first, last), *(on for on in (today, last) if on >= first)})

    async def read_snapshot(self) -> None:
        """Read each resource page by page into the reserved scan, saving the cursor after
        each read, then write the snapshot file and scan it."""
        cursor = self.progress.get("cursor") or {}
        index, value = int(cursor.get("index", 0)), cursor.get("value")
        while index < len(SNAPSHOT_RESOURCES):
            resource = SNAPSHOT_RESOURCES[index]
            params = self._params(resource, value)
            if params is None:
                index, value = index + 1, None
                continue
            body = await self.read(f"/xero-attachments/{self.cloud_id}/api/{resource}", params,
                                   records=resource, refusable=resource in REFUSABLE)
            if body is None:  # refused, and the snapshot may go without it
                index, value = index + 1, None
                self.progress["cursor"] = {"index": index, "value": value}
                if not await self.save(progress=self.progress, next_attempt_at=None):
                    return
                continue
            reads = int(self.progress.get(resource, 0)) + 1
            held = await self.store(_part_name(resource, reads), [dump_json({"params": params, "body": body}).encode()])
            pages = sum(int(self.progress.get(r, 0)) for r in SNAPSHOT_RESOURCES if r != resource) + reads
            if xero.snapshot_bytes(held, pages) > xero.MAX_SNAPSHOT_BYTES:  # could not be imported: no more of the daily limit goes
                await self.fail(str(xero.too_large()))
            value = self._next(resource, value, body)
            self.progress[resource] = reads
            if value is None:
                index += 1
            self.progress["cursor"] = {"index": index, "value": value}
            if not await self.save(progress=self.progress, next_attempt_at=None):
                return
        await self.finish_snapshot()

    async def store(self, name: str, data: Iterable[bytes]) -> int:
        """Write one part of the snapshot from the chunks *data*; the bytes the parts now hold.
        The write, and whatever producing *data* reads, runs in a worker thread so the app keeps
        answering while a snapshot is assembled. A store that cannot write ends the fetch; a
        stop that came first wins."""
        try:
            return await asyncio.to_thread(store.write_part, self.scan_token, name, data, owner=self.scan_owner)
        except store.ScanStoreError as exc:
            if not await self.still_live():
                raise _Pause from exc
            if exc.status_code == 503:
                await self.not_read()
            # Its scan expired: the read ran past the longest a read may take.
            await self.fail(t("migration.xero_snapshot_not_granted") if exc.status_code == 410 else refusal_text(exc.detail))

    async def finish_snapshot(self) -> None:
        """Every page read: assemble xero-snapshot.json from the stored pages and scan it
        under the reserved token. Each step can be taken again: a finish interrupted after
        the scan was recorded opens that scan, and the fetch is marked done, its notice
        written and its Xero access owed a close in one transaction."""
        try:
            if not store.recorded(self.scan_token, owner=self.scan_owner):
                await self.assemble_snapshot()
            await store.scan_reserved(self.scan_token, SNAPSHOT_FILE, owner=self.scan_owner)
        except store.ScanStoreError as exc:
            if exc.status_code == 503:
                await self.not_read()
            await self.fail(refusal_text(exc.detail))
        async def notice(s: AsyncSession) -> None:
            if self.company_id is not None:
                await notification_service.create_keyed(
                    s, self.company_id, "system", "notice.xero_snapshot_fetched",
                    {"organisation": self.organisation}, action_url=f"/setup/new-company/migrate/xero/{self.row_id}")
        if not await self.end({"status": "done", "error": "", "next_attempt_at": None}, notice):
            store.delete_scan(self.scan_token)

    async def assemble_snapshot(self) -> None:
        """Write xero-snapshot.json from the stored pages, one page at a time, so what it
        holds stays near one page whatever the pages come to."""
        progress = {resource: int(self.progress.get(resource, 0)) for resource in SNAPSHOT_RESOURCES}
        head = dump_json({"kind": "xero-snapshot", "organisation_id": self.tenant_id,
                          "fetched_at": datetime.now(timezone.utc).isoformat(), "progress": progress,
                          "fiscal_year_start": self.progress.get("fiscal_year_start"),
                          "unreadable": self.progress.get("unreadable", [])})

        def chunks():
            yield f'{head[:-1]}, "pages": {{'.encode()
            for i, resource in enumerate(SNAPSHOT_RESOURCES):
                yield f'{", " if i else ""}{dump_json(resource)}: ['.encode()
                for n in range(1, progress[resource] + 1):
                    try:
                        page = json.loads(store.read_part(self.scan_token, _part_name(resource, n), owner=self.scan_owner))
                        page = {"params": page["params"], "body": page["body"]}
                    except (KeyError, ValueError, TypeError) as exc:
                        raise _PartMissing(resource) from exc
                    yield f'{", " if n > 1 else ""}{dump_json(page)}'.encode()
                yield b"]"
            yield b"}}"
        try:
            await self.store(SNAPSHOT_FILE, chunks())
        except _PartMissing as missing:
            await self.fail(t("migration.xero_snapshot_part_missing", resource=missing.resource))

    async def page(self, kind: str, rows: list[dict]) -> dict:
        """Attach the files of one page of documents. A page interrupted part way is read
        again from its start: files already attached are recognised and counted once."""
        counts = {"attached": 0, "total": 0, "unmatched": []}
        for doc in rows:
            if not isinstance(doc, dict) or not doc.get("HasAttachments", True):
                continue
            if not await self.still_live():
                raise _Pause
            doc_id = _document_id(kind, doc)
            listed = collection("Attachments", await self.read(
                f"/xero-attachments/{self.cloud_id}/api/{kind}/{doc_id}/Attachments", records="Attachments"))
            files = [f for f in listed if isinstance(f, dict) and f.get("AttachmentID")]
            if not files:
                continue
            number = str(doc.get("CreditNoteNumber" if kind == "CreditNotes" else "InvoiceNumber") or "")
            contact = str((doc.get("Contact") or {}).get("Name") or "")
            target = await self.target(kind, doc, [str(f["AttachmentID"]) for f in files])
            if isinstance(target, str):
                counts["unmatched"].append({"document": number, "contact": contact, "files": len(files),
                                            "reason": target})
                continue
            differ = differences(doc, await self.imported(target))
            if differ:
                counts["unmatched"].append({"document": number, "contact": contact, "files": len(files),
                                            "reason": t("migration.xero_att_mismatch", fields=", ".join(
                                                t(f"migration.xero_att_field_{field}") for field in differ))})
                continue
            for meta in files:
                counts["total"] += 1
                problem = await self.attach(kind, doc_id, target, meta)
                if problem is None:
                    counts["attached"] += 1
                else:
                    counts["unmatched"].append({"document": number, "contact": contact, "files": 1,
                                                "reason": problem})
        return counts

    def _keyed_by_id(self):
        """One document of this run keyed by a typed Xero id (document_key): a snapshot import."""
        return select(MigrationEntityMap.id).where(
            MigrationEntityMap.migration_run_id == self.run_id,
            MigrationEntityMap.target_entity_type.in_(tuple(FILE_ATTACHED_EVENTS)),
            or_(*(MigrationEntityMap.source_external_id.startswith(f"{k}:", autoescape=True) for k in KINDS))).limit(1)

    async def by_number(self) -> bool:
        """Whether this run was imported from an export set, which kept no Xero id."""
        async with _maker()() as s:
            return await s.scalar(self._keyed_by_id()) is None

    async def survey(self, kind: str, rows: list[dict]) -> None:
        """Record which Xero document with files each imported document is found by, before
        any file is attached: an imported document two Xero documents find belongs to neither,
        whatever order Xero lists them in. A page read again records the same claims."""
        claims = self.progress.setdefault("claims", {})
        for doc in rows:
            if not isinstance(doc, dict) or not doc.get("HasAttachments", True):
                continue
            found = await self.resolve(kind, doc)
            if isinstance(found, tuple):
                typed = document_key(kind, _document_id(kind, doc))
                claims[found[1]] = typed if claims.get(found[1], typed) == typed else ""

    async def target(self, kind: str, doc: dict, files: list[str]) -> tuple[str, str] | str:
        """The imported document Xero's *doc*, with the files *files*, is, or why it has none: as
        resolve finds it, and for a run imported from an export set only on positive evidence.
        The survey must have recorded that this Xero document, and no other with files, finds it
        (a document the survey never saw has no such record), and every file this run already
        attached to it must be this document's: named so, or, attached before files were named,
        one of *files*."""
        found = await self.resolve(kind, doc)
        if not isinstance(found, tuple) or not self.by_numbers:
            return found
        typed = document_key(kind, _document_id(kind, doc))
        claim = self.progress.get("claims", {}).get(found[1])
        if claim is None:
            return t("migration.xero_att_not_surveyed")
        if claim != typed:
            return t("migration.xero_att_ambiguous")
        mine = {_idempotency_key(self.run_id, a) for a in files}
        async with _maker()() as s:
            attached = (await s.execute(select(LedgerEntry.metadata_, LedgerEntry.idempotency_key).where(
                LedgerEntry.company_id == self.company_id, LedgerEntry.entity_id == found[1],
                LedgerEntry.idempotency_key.startswith(_idempotency_key(self.run_id, ""), autoescape=True)))).all()
        for metadata, key in attached:
            named = (metadata or {}).get("xero_document")
            if named != typed and (named is not None or key not in mine):
                return t("migration.xero_att_ambiguous")
        return found

    async def resolve(self, kind: str, doc: dict) -> tuple[str, str] | str:
        """The imported document Xero's *doc* is found by, or why it has none. A snapshot import
        keyed each document by its typed Xero id (document_key), so only that key finds it. An
        import from an export set kept no Xero id: its documents are found by number
        (document_keys) only where the number finds exactly one imported document; target then
        asks for the survey's and the attached files' evidence."""
        typed = document_key(kind, _document_id(kind, doc))
        legacy = document_keys(kind, doc)
        async with _maker()() as s:
            found = (await s.execute(select(
                MigrationEntityMap.source_external_id, MigrationEntityMap.target_entity_type,
                MigrationEntityMap.target_entity_id).where(
                MigrationEntityMap.migration_run_id == self.run_id,
                MigrationEntityMap.target_entity_type.in_(tuple(FILE_ATTACHED_EVENTS)),
                MigrationEntityMap.source_external_id.in_([typed, *legacy])))).all()
            by_key = {k: (entity_type, str(entity_id)) for k, entity_type, entity_id in found}
            if typed in by_key:
                return by_key[typed]
            if await s.scalar(self._keyed_by_id()) is not None:
                return t("migration.xero_att_not_imported_doc")
            targets = {by_key[k] for k in legacy if k in by_key}
            if not legacy or len(targets) > 1:
                return t("migration.xero_att_ambiguous")
            if not targets:
                return t("migration.xero_att_not_imported_doc")
        return targets.pop()

    async def imported(self, target: tuple[str, str]) -> dict:
        """The source values this migration imported the *target* document with."""
        async with _maker()() as s:
            data = await s.scalar(select(LedgerEntry.data).where(
                LedgerEntry.company_id == self.company_id, LedgerEntry.entity_id == target[1],
                LedgerEntry.event_type == "doc.created", LedgerEntry.source == "migration").limit(1))
        return data or {}

    async def attach(self, kind: str, doc_id: str, target: tuple[str, str], meta: dict) -> str | None:
        """Download one file and attach it to its document. Returns why it was not attached."""
        attachment_id = str(meta["AttachmentID"])
        name = str(meta.get("FileName") or attachment_id)
        key = _idempotency_key(self.run_id, attachment_id)
        async with _maker()() as s:
            if await find_event_by_idempotency(s, self.company_id, key) is not None:
                return None
        response = await self.relay(
            f"/xero-attachments/{self.cloud_id}/api/{kind}/{doc_id}/Attachments/{attachment_id}", total_s=DOWNLOAD_S,
            file=name)
        if isinstance(response, str):
            return response
        content = response.content
        mime = str(meta.get("MimeType") or "") or mimetypes.guess_type(name)[0] or "application/octet-stream"
        entity_type, entity_id = target
        file_id = str(uuid.uuid5(self.run_id, f"xero-attachment:{attachment_id}"))
        async with _maker()() as s:
            # The run's lock keeps a re-run, a discard and the cleanup sweep away from the
            # file between storing and linking it; a busy run is tried again next round.
            if not await _try_xact_lock(s, self.run_id):
                await s.rollback()
                raise _Pause  # held only for one transaction: the next round finds it free
            run_status = await s.scalar(select(MigrationRun.status).where(MigrationRun.id == self.run_id))
            if run_status not in (MigrationStatus.READY_TO_FINALIZE.value, MigrationStatus.COMPLETED.value):
                await s.rollback()
                if run_status in _RUN_MOVING:
                    raise _Pause  # the import is running again: files attach once it is finished
                await self.fail(t("migration.xero_att_import_ended"))
            if await find_event_by_idempotency(s, self.company_id, key) is not None:
                return None
            if await s.get(Projection, {"company_id": self.company_id, "entity_id": entity_id}) is None:
                return t("migration.xero_att_doc_gone", file=name)
            task_id = await stage_file_cleanup(s, self.company_id, self.run_id, file_id, mime, key)
            try:
                stored = await store_file(str(self.company_id), content, name, mime, att_id=file_id)
            except ValueError as exc:
                await s.execute(delete(MigrationCleanupTask).where(MigrationCleanupTask.id == task_id))
                await s.commit()
                return f"{name}: {exc}"
            await attach_file(s, self.company_id, entity_type, entity_id, stored, self.user_id,
                              source="migration", idempotency_key=key,
                              metadata_={"xero_document": document_key(kind, doc_id)})
            await s.execute(delete(MigrationCleanupTask).where(MigrationCleanupTask.id == task_id))
            # The file is linked only while this operation is still live, read under the
            # fetch's row lock, which a stop, a new operation, a discard and a reset take to
            # end it: one that ended the fetch while the file downloaded wins, and the file
            # goes with the rolled-back link.
            if await s.scalar(select(MigrationAttachmentFetch.id).where(
                    MigrationAttachmentFetch.id == self.row_id, MigrationAttachmentFetch.operation_id == self.operation,
                    MigrationAttachmentFetch.status.in_(LIVE)).with_for_update(read=True)) is None:
                await s.rollback()
                await run_cleanup_task(s, task_id)
                raise _Pause
            await s.commit()
        return None

    async def finished(self) -> None:
        """Mark the fetch done in the same transaction as its notice and its owed relay
        close, so a round interrupted here ends it on the next round with exactly one notice."""
        async def notice(s: AsyncSession) -> None:
            await notification_service.create_keyed(
                s, self.company_id, "system", "notice.xero_attachments_fetched",
                {"attached": self.progress.get("attached", 0), "total": self.progress.get("total", 0),
                 "organisation": self.organisation},
                action_url=f"/migrations/{self.run_id}")
        await self.end({"status": "done", "error": "", "next_attempt_at": None}, notice)


def _part(path: str) -> str:
    """The part of Xero a relay path reads: a resource, or a report by its name."""
    segments = path.partition("/api/")[2].split("/")
    return "/".join(segments[:2] if segments[0] == "Reports" else segments[:1]) or "Xero"


def _part_name(resource: str, n: int) -> str:
    return f"{resource.replace('/', '-')}-{n:05d}.json"


def _retry_after(response: httpx.Response) -> int:
    try:
        return max(int(response.headers.get("retry-after", "60")), 1)
    except ValueError:
        return 60


def _detail(response: httpx.Response) -> str | None:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return None
    return detail if isinstance(detail, str) and detail else None


async def advance(fetch_id: uuid.UUID, *, now: datetime | None = None) -> None:
    """Take one fetch as far as it can go now: check the sign-in, then read (and for the
    attachments job attach) until done, paused by a Xero limit, stopped, or ended with its reason. A second call
    for the same fetch while one is running returns at once."""
    import celerp.db

    now = now or datetime.now(timezone.utc)
    async with celerp.db.engine.connect() as holder:
        key = {"k": f"xero-fetch-round:{fetch_id}"}
        locked = await holder.scalar(text("SELECT pg_try_advisory_lock(hashtext(:k))"), key)
        await holder.commit()
        if not locked:
            return
        try:
            async with _maker()() as s:
                row = await s.get(MigrationAttachmentFetch, fetch_id)
                run = await s.get(MigrationRun, row.migration_run_id) if row and row.migration_run_id else None
            if row is None or row.status not in LIVE or (row.job != SNAPSHOT and run is None):
                return
            if row.next_attempt_at is not None and row.next_attempt_at > now:
                return
            fetch = _Fetch(run, row, now)
            try:
                await fetch.run()
            except _Pause:
                pass
            except Exception:  # never foreseen, so asking again will not lift it: end with the reason
                logger.exception("Xero fetch %s failed", fetch_id)
                try:
                    await fetch.fail(t("migration.xero_read_failed"))
                except _Pause:
                    pass
        finally:
            await holder.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), key)
            await holder.commit()


async def due_fetches(session: AsyncSession, now: datetime) -> list[uuid.UUID]:
    """The live fetches of both jobs whose next round is due."""
    return list((await session.scalars(select(MigrationAttachmentFetch.id).where(
        MigrationAttachmentFetch.status.in_(LIVE),
        (MigrationAttachmentFetch.next_attempt_at.is_(None)) | (MigrationAttachmentFetch.next_attempt_at <= now),
    ))).all())


async def fetch_loop() -> None:
    """Advance every live fetch once a minute, then ask the relay again to close each access
    whose close it has not confirmed. One failing fetch never stops the others."""
    while True:
        await asyncio.sleep(LOOP_S)
        try:
            async with _maker()() as s:
                fetch_ids = await due_fetches(s, datetime.now(timezone.utc))
            for fetch_id in fetch_ids:
                try:
                    await advance(fetch_id)
                except Exception:
                    logger.exception("Xero fetch %s round could not run; tried again next round", fetch_id)
            async with _maker()() as s:
                await _close_at_relay_again(s)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Xero fetch loop round failed")
