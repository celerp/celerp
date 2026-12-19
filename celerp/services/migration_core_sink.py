# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Migration sink for the CIF groups the kernel owns, plus the helpers every sink shares.

Sinks turn the import services' per-record outcomes (`celerp.importers.results`)
into entity mappings. Sinks never commit: the runner owns the transaction of
every batch.
"""

from __future__ import annotations

import asyncio
import hashlib
import mimetypes
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import Refused, catalog_refusal
from celerp.events.engine import find_event_by_idempotency
from celerp.importers.adapters.base import ScanError
from celerp.importers.results import ImportOutcome, RecordOutcome, keyed_reason
from celerp.importers.schema import (
    CIFAttachment,
    CIFCompanyProfile,
    CIFCurrency,
    CIFLocation,
    CIFSourceRecord,
    CIFTaxCode,
    ReconciliationExpectations,
)
from celerp.services.locations import make_default_location
from celerp.importers.sinks import (
    DestinationMeasurement,
    SinkBatchResult,
    SinkContext,
    SinkEntityMapping,
    SinkError,
)
from celerp.models.company import Company, Location, User
from celerp.tax_regimes import tax_name_key, with_taxes
from celerp.models.migration import MigrationCleanupTask, MigrationEntityMap
from celerp.models.projections import Projection
from celerp.services.attachments import FILE_ATTACHED_EVENTS, attach_file, item_file_role, store_file
from celerp.services.company_lock import locked_company
from celerp.services.currencies import CURRENCY_CODES
from celerp.services.money import currency_dp

def deterministic_id(context: SinkContext, kind: str, external_id: str) -> uuid.UUID:
    """The same Celerp id for the same source record on every attempt of one run."""
    return uuid.uuid5(context.run_id, f"{kind}:{external_id}")


@dataclass(frozen=True)
class ActingMember:
    """The user a migration writes as, with their role and the company settings it is checked against."""
    user: User
    role: str
    settings: dict


async def acting_member(context: SinkContext) -> ActingMember:
    """The migrating user as a member of the target company; a non-member cannot write."""
    session = context.session
    from celerp.services.auth import usable_company_link
    link = await usable_company_link(session, context.user_id, context.company_id)
    user = await session.get(User, context.user_id)
    company = await session.get(Company, context.company_id)
    if link is None or user is None or not user.is_active or company is None:
        raise PermissionError("The migrating user is not a member of the company.")
    return ActingMember(user, link.role, dict(company.settings or {}))


async def mapped_targets(
    context: SinkContext, target_entity_type: str, external_ids: Iterable[str | None]
) -> dict[str, str]:
    """Source external id -> Celerp id for records this run already imported."""
    wanted = {e for e in external_ids if e}
    if not wanted:
        return {}
    rows = (await context.session.execute(
        select(MigrationEntityMap.source_external_id, MigrationEntityMap.target_entity_id).where(
            MigrationEntityMap.migration_run_id == context.run_id,
            MigrationEntityMap.target_entity_type == target_entity_type,
            MigrationEntityMap.source_external_id.in_(wanted),
        )
    )).all()
    return {ext: target for ext, target in rows}


async def run_targets(context: SinkContext, target_entity_type: str) -> dict[str, str]:
    """Celerp id -> source external id, for every record of one entity type this run imported."""
    rows = (await context.session.execute(
        select(MigrationEntityMap.target_entity_id, MigrationEntityMap.source_external_id).where(
            MigrationEntityMap.migration_run_id == context.run_id,
            MigrationEntityMap.target_entity_type == target_entity_type,
        )
    )).all()
    return {target: ext for target, ext in rows}


def sink_result(
    records: Sequence[CIFSourceRecord], outcomes: Sequence[RecordOutcome], target_entity_type: str
) -> SinkBatchResult:
    """Turn one outcome per record into counts, mappings and errors."""
    if len(records) != len(outcomes):
        raise ValueError("An import service must report exactly one outcome per record.")
    result = SinkBatchResult()
    for record, outcome in zip(records, outcomes):
        if outcome.status in ("created", "skipped", "updated"):
            status = "created" if outcome.status == "created" else "skipped"
            if status == "created":
                result.created += 1
            else:
                result.skipped += 1
            result.mappings.append(SinkEntityMapping(
                record.source_type, record.source_external_id, outcome.entity_type or target_entity_type,
                outcome.entity_id, status,
            ))
        else:
            result.errors.append(sink_error(record, outcome.message or catalog_refusal("migration.record_not_imported")))
    return result


async def import_prepared(
    prepared: Sequence[object | dict],
    write: Callable[[list], Awaitable[ImportOutcome]],
) -> list[RecordOutcome]:
    """Outcomes for records a sink has turned into service inputs.

    `prepared[i]` is the import service's input for the i-th record, or the
    refusal saying why that record cannot be imported. The service writes every ready input
    in one call; the reasons become rejections, keeping one outcome per record
    in input order.
    """
    ready = [p for p in prepared if not isinstance(p, dict)]
    written = iter((await write(ready)).records if ready else [])
    return [RecordOutcome("", "rejected", p) if isinstance(p, dict) else next(written) for p in prepared]


def sink_error(record: CIFSourceRecord, message: str | dict) -> SinkError:
    return SinkError(record.source_type, record.source_external_id, message)


# ── Kernel-owned groups ───────────────────────────────────────────────────────

_GROUP_TARGET = {
    "company": "company",
    "currencies": "currency",
    "tax_codes": "tax",
    "locations": "location",
    "attachments": "attachment",
}


class CoreMigrationSink:
    """Company settings, currencies, tax codes, locations and attachments."""

    key = "celerp"
    groups = frozenset(_GROUP_TARGET)
    batch_size = 500

    async def import_batch(self, context: SinkContext, records: Sequence[CIFSourceRecord]) -> SinkBatchResult:
        result = SinkBatchResult()
        # Company settings change only under the company lock (tax codes, currency, fiscal year).
        company = await locked_company(context.session, context.company_id)
        for record in records:
            target_type, target_id, error = await self._import_one(context, company, record)
            if error is not None:
                result.errors.append(sink_error(record, error))
                continue
            already = await mapped_targets(context, target_type, [record.source_external_id])
            status = "skipped" if already or target_type == "currency" else "created"
            if status == "created":
                result.created += 1
            else:
                result.skipped += 1
            result.mappings.append(SinkEntityMapping(
                record.source_type, record.source_external_id, target_type, target_id, status,
            ))
        return result

    async def _import_one(
        self, context: SinkContext, company: Company, record: CIFSourceRecord
    ) -> tuple[str, str, dict | None]:
        if isinstance(record, CIFCompanyProfile):
            return "company", str(company.id), _apply_company_profile(company, record)
        if isinstance(record, CIFCurrency):
            return "currency", record.code, _check_currency(record.code)
        if isinstance(record, CIFTaxCode):
            return "tax", record.name, _apply_tax_code(company, record)
        if isinstance(record, CIFLocation):
            location_id, error = await _import_location(context, record)
            return "location", str(location_id), error
        if isinstance(record, CIFAttachment):
            file_id, error = await _import_attachment(context, record)
            return "attachment", file_id, error
        return "", "", catalog_refusal("migration.record.wrong_group", record_type=type(record).__name__)

    async def reconcile(
        self, context: SinkContext, expectations: ReconciliationExpectations
    ) -> list[DestinationMeasurement]:
        # Every reconciliation measure belongs to a domain sink.
        return []


class AttachmentStorageError(Exception):
    """The storage backend failed to store a migrated file; nothing links it."""

    def __init__(self, file_name: str) -> None:
        super().__init__(f"The file {file_name} could not be stored. Check the file storage, then resume the migration.")


def attachment_file_id(run_id: uuid.UUID, source_external_id: str, sha256: str) -> str:
    """The stored id of a migrated file, from its run, its source identity and its content
    hash: a retry stores the same file under the same id, never a second copy."""
    return str(uuid.uuid5(run_id, f"attachment:{source_external_id}:{sha256}"))


async def stage_file_cleanup(session: AsyncSession, company_id: uuid.UUID, run_id: uuid.UUID,
                             file_id: str, mime: str, key: str) -> uuid.UUID:
    """Record a migrated file for deletion, committed on its own before the file is written,
    so a file whose transaction never commits is always found and removed. The transaction
    that links the file deletes the returned task. Each call records a new task, so its
    insert waits on no other transaction while the caller's holds its locks; a task left by
    a retried batch deletes the file only while no committed record links it."""
    task = MigrationCleanupTask(id=uuid.uuid4(), company_id=company_id, run_ids=[str(run_id)],
                                attachment={"file_id": file_id, "mime": mime, "idempotency_key": key})
    task_id = task.id
    async with AsyncSession(bind=session.bind) as s:
        s.add(task)
        await s.commit()
    return task_id


async def _import_attachment(context: SinkContext, record: CIFAttachment) -> tuple[str, dict | None]:
    """Store one source file and attach it to the imported record it belongs to, as the
    upload routes do. Returns the stored file id, or the reason the file was not attached.

    The adapter sends only files for records that can hold them, so a file for any other
    record is a defect in the adapter: it fails the batch rather than being skipped. The
    file is stored under an id derived from its identity and content, after a cleanup task
    naming it is committed; the batch that links it deletes the task (the runner does, after
    its checkpoint), so a file whose batch rolls back is removed by the runner or the startup sweep."""
    key = context.idempotency_key(record, "attached")
    replay = await find_event_by_idempotency(context.session, context.company_id, key)
    if replay is not None:
        return replay.data["file_id"], None
    target = (await context.session.execute(
        select(MigrationEntityMap.target_entity_type, MigrationEntityMap.target_entity_id).where(
            MigrationEntityMap.migration_run_id == context.run_id,
            MigrationEntityMap.source_type == record.target_source_type,
            MigrationEntityMap.source_external_id == record.target_source_external_id,
        )
    )).one_or_none()
    if target is None:
        return "", catalog_refusal("migration.record.file_target_not_imported")
    entity_type, entity_id = target
    if entity_type not in FILE_ATTACHED_EVENTS:
        raise ValueError(f"A {entity_type.replace('_', ' ')} cannot hold files; the adapter sent a file for one.")
    row = await context.session.get(Projection, {"company_id": context.company_id, "entity_id": entity_id})
    if row is None:
        return "", catalog_refusal("migration.record.file_target_gone")
    try:
        content = await asyncio.to_thread(context.read_attachment, record.source_external_id)
    except ScanError as exc:
        return "", catalog_refusal("migration.record.file_refused", refusal=keyed_reason(exc))
    if hashlib.sha256(content).hexdigest() != record.sha256:
        return "", catalog_refusal("migration.record.file_hash_mismatch")
    mime = record.declared_content_type or mimetypes.guess_type(record.file_name)[0] or "application/octet-stream"
    file_id = attachment_file_id(context.run_id, record.source_external_id, record.sha256)
    task_id = await stage_file_cleanup(context.session, context.company_id, context.run_id, file_id, mime, key)
    try:
        meta = await store_file(str(context.company_id), content, record.file_name, mime, att_id=file_id)
    except ValueError as exc:
        return "", catalog_refusal("migration.record.file_refused", refusal=keyed_reason(exc))
    except Exception as exc:
        raise AttachmentStorageError(record.file_name) from exc
    document_tag, is_hero = None, None
    if entity_type == "item":
        is_hero, document_tag = item_file_role(row.state.get("files", []), mime, as_hero=record.item_image)
    await attach_file(context.session, context.company_id, entity_type, entity_id, meta, context.user_id,
                      source="migration", idempotency_key=key, document_tag=document_tag, is_hero=is_hero)
    context.linked_cleanup_tasks.append(task_id)
    return meta["id"], None


def _check_currency(code: str) -> dict | None:
    if code.upper() not in CURRENCY_CODES:
        return catalog_refusal("migration.record.currency_unsupported", code=code)
    return None


def _apply_company_profile(company: Company, profile: CIFCompanyProfile) -> dict | None:
    currency = profile.base_currency.upper()
    error = _check_currency(currency)
    if error:
        return error
    if profile.money_precision is not None and profile.money_precision != currency_dp(currency):
        return catalog_refusal("migration.record.currency_decimals", code=currency,
                               source=profile.money_precision, celerp=currency_dp(currency))
    settings = dict(company.settings or {})
    settings["currency"] = currency
    if profile.fiscal_year_start_month is not None:
        settings["fiscal_year_start"] = f"{profile.fiscal_year_start_month:02d}-01"
    company.settings = settings
    return None


def _apply_tax_code(company: Company, tax: CIFTaxCode) -> dict | None:
    """Add an imported tax code to the company's tax list with its category and side. A code
    already there by name is the same code when one of its rate versions has the imported rate,
    whichever dates it covers: a source states a code at one rate, and a migrated history reaches
    back past rate changes."""
    if tax.category is None:
        return catalog_refusal("migration.record.tax_no_category", name=tax.name, type=tax.source_tax_type)
    rate = float(tax.rate_percent)
    settings = dict(company.settings or {})
    taxes = list(settings.get("taxes") or [])
    for existing in taxes:
        if tax_name_key(existing["name"]) == tax_name_key(tax.name):
            if all(float(version["rate"]) != rate for version in existing.get("versions") or []):
                return catalog_refusal("migration.record.tax_rate_differs", name=tax.name)
            return None
    taxes.append({
        "name": tax.name, "rate": rate, "tax_type": tax.tax_type, "category": tax.category,
        "component": tax.component, "withholding_point": "document" if tax.category == "withholding" else None,
        "is_default": False, "description": "", "is_compound": False, "default_order": 0,
    })
    try:
        company.settings = with_taxes(settings, "sales", taxes)
    except Refused as exc:
        return exc.detail
    except ValueError:
        return catalog_refusal("migration.record.tax_invalid", name=tax.name, rate=rate)
    return None


async def _import_location(context: SinkContext, location: CIFLocation) -> tuple[uuid.UUID, dict | None]:
    location_id = deterministic_id(context, "location", location.source_external_id)
    if await context.session.get(Location, location_id) is not None:
        return location_id, None
    rows = (await context.session.execute(
        select(Location).where(Location.company_id == context.company_id)
    )).scalars().all()
    if any(r.name == location.name for r in rows):
        return location_id, catalog_refusal("migration.record.location_exists", name=location.name)
    created = Location(
        id=location_id,
        company_id=context.company_id,
        name=location.name,
        type="warehouse",
        address={"text": location.address} if location.address else None,
        is_default=False,
    )
    context.session.add(created)
    await context.session.flush()
    if not any(r.is_default for r in rows):
        await make_default_location(context.session, context.company_id, created)
    return location_id, None


SINK = CoreMigrationSink()
