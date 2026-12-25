# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Company migrations: decisions, durable runs, the resumable runner, verification,
finish and discard.

The ``migration_runs`` row is the authoritative state. A run moves only along
``LEGAL_TRANSITIONS``; the runner holds a Postgres session advisory lock keyed to
the run for as long as it works, and every import batch is one transaction that
takes ``lock_company`` before the sink writes, records the entity mappings the
sink returned, and checkpoints the phase cursor and heartbeat. A failed batch
rolls back whole, so a resume continues from the last committed cursor and the
sinks' deterministic ids and idempotency keys make a replayed batch a no-op.

Financial write invariant: each source transaction reaches Celerp through exactly
one CIF group, so it is written once, either as a native document or settlement
or as a journal fallback. The runner records which representation each mapped
record took, as its CIF record states it, in the entity map metadata.
"""

from __future__ import annotations

import asyncio
import contextvars
import csv
import io
import logging
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache, partial

from fastapi import HTTPException
from sqlalchemy import Select, cast, delete, select, text, update
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from celerp import db_catalog
from celerp.accounting_roles import catalog_refusal, field_refusal, refusal, refusal_detail
from celerp.importers.adapters.base import (
    Artifact,
    MigrationDecisions,
    ScanError,
    SourceAdapter,
    SourceRevisionError,
)
from celerp.config import read_config
from celerp.db import sqlstate
from celerp.events.engine import find_event_by_idempotency, write_period_lock
from celerp.importers.adapters.registry import get_adapter
from celerp.importers.schema import (
    HISTORY_CHECK,
    MIGRATION_CIF_VERSION,
    CIFBankTransfer,
    CIFImportManifest,
    CIFJournalEntry,
    CIFMode,
    CoverageClass,
    ReconciliationExpectation,
    ToleranceKind,
    shown_count,
)
from celerp.importers.sinks import (
    SINK_MODULES,
    MigrationBatchError,
    MigrationSink,
    MissingSinkError,
    SinkContext,
    record_identities,
    sink_for,
    validate_batch_result,
)
from celerp.models.accounting import UserCompany
from celerp.models.company import Company, User
from celerp.models.migration import (
    PHASE_ORDER,
    MigrationCleanupTask,
    MigrationRelayClose,
    MigrationEntityMap,
    MigrationPhase,
    MigrationRun,
    MigrationStatus,
    can_transition,
)
from celerp.modules import requirements
from celerp.modules.registry import set_enabled
from celerp.services import attachments
from celerp.services import migration_scan_store as store
from celerp.services import migration_templates
from celerp.services import posting_readiness
from celerp.services.auth import first_usable_company_link, normalize_role
from celerp.services.company_files import delete_company_data
from celerp.services.company_reset import BUSY, lock_without_waiting
from celerp.services.company_lock import judge_without_company_lock, lock_company
from celerp.services.lot_origin import place_company_stock
from celerp.services.csv_export import csv_safe
from celerp.services.permissions import act_for, role_has_permission
from celerp.services.provisioning import add_missing_required_defaults, hold_owner
from ui.i18n import current_lang, refusal_text, set_lang, t
from celerp.accounting_roles import Refused
from celerp.services.money import round_places, to_decimal

logger = logging.getLogger(__name__)

RETENTION_DAYS = 7
STALE_AFTER = timedelta(seconds=120)

NOT_FOUND = "migration.err_not_found"
ALREADY_RUNNING = "migration.err_already_running"
SCAN_ALREADY_STARTED = "migration.err_scan_already_started"
NO_UNFINISHED = "migration.err_no_unfinished"
NOTHING_TO_MIGRATE = "migration.err_nothing_to_migrate"
OLDER_IMPORTER = "migration.err_older_importer"
CHANGED_LOCK_DATE = ("The lock date in the source file has changed since this migration started. "
                     "Restore the original file or start a new migration.")
MISSING_FEATURES = "migration.err_missing_features"
STILL_PREPARING = "migration.err_still_preparing"
FEATURE_STOPPED = ("A feature this migration needs stopped running before anything was moved. "
                   "Discard this migration and start again.")
STOPPED = "The migration stopped unexpectedly. Nothing from the failed step was saved. Start it again to resume."

_S = MigrationStatus
_P = MigrationPhase

PHASE_LABELS: dict[MigrationPhase, str] = {
    _P.COMPANY_SETTINGS: "Company and settings",
    _P.CURRENCIES_TAXES_ACCOUNTS: "Accounting masters",
    _P.CONTACTS_LOCATIONS: "Contacts and locations",
    _P.INVENTORY_MASTERS: "Inventory",
    _P.OPERATIONAL_DOCUMENTS: "Documents",
    _P.SETTLEMENTS: "Settlements",
    _P.INVENTORY_OPENING_ADJUSTMENTS: "Inventory openings",
    _P.RESIDUAL_JOURNALS_OR_CUTOVER_OPENING: "Residual journals and opening balances",
    _P.ATTACHMENTS: "Attachments",
    _P.RECONCILIATION: "Reconciliation",
    _P.READY_TO_FINALIZE: "Ready to finish",
}

# The CIF bundle groups each import phase writes, in write order.
PHASE_GROUPS: dict[MigrationPhase, tuple[str, ...]] = {
    _P.COMPANY_SETTINGS: ("company",),
    _P.CURRENCIES_TAXES_ACCOUNTS: ("currencies", "accounts", "tax_codes"),
    _P.CONTACTS_LOCATIONS: ("locations", "contacts"),
    _P.INVENTORY_MASTERS: ("items",),
    _P.OPERATIONAL_DOCUMENTS: ("documents",),
    _P.SETTLEMENTS: ("settlements", "bank_transfers"),
    _P.INVENTORY_OPENING_ADJUSTMENTS: ("inventory_adjustments",),
    _P.RESIDUAL_JOURNALS_OR_CUTOVER_OPENING: ("journals",),
    _P.ATTACHMENTS: ("attachments",),
}
IMPORT_PHASES: tuple[MigrationPhase, ...] = tuple(PHASE_GROUPS)

# Tables a staged migration company may hold rows in, in safe delete order. A
# company row in any other table means discard cannot prove the graph complete.
_DISCARD_ORDER = ("import_batches", "ledger", "projections", "notifications", "bank_accounts", "accounts",
                  "locations", "migration_runs", "session_registry", "user_companies")

_BLOCKS_FULL_HISTORY = (CoverageClass.UNCLASSIFIED, CoverageClass.UNSUPPORTED_FINANCIAL_BLOCKER)
_BLOCKS_CUTOVER = (CoverageClass.UNCLASSIFIED,)
_BLOCKER_REASONS = {
    CoverageClass.UNCLASSIFIED: "Celerp does not recognise this record type yet.",
    CoverageClass.UNSUPPORTED_FINANCIAL_BLOCKER: "Celerp cannot import these records yet.",
}
_MODE_LABELS = {CIFMode.FULL_HISTORY: "migration.full_history", CIFMode.CUTOVER: "migration.cutover"}
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_PREPARED_BY_MAX = 200
COMPANY_NAME_MAX = 200


def company_name_error(name: str) -> str | None:
    """Why a trimmed company name cannot be used, or None when it can."""
    if not name:
        return t("migration.err_company_name_empty")
    if len(name) > COMPANY_NAME_MAX:
        return t("migration.err_company_name_too_long", max=COMPANY_NAME_MAX)
    if "\x00" in name:
        return t("migration.err_company_name_bad_character")
    return None


class MigrationError(HTTPException):
    """A migration request that cannot be served; the detail is shown to the user."""


# ── Decisions ────────────────────────────────────────────────────────────────

def _blockers(coverage, mode: CIFMode | None = None) -> list:
    classes = _BLOCKS_CUTOVER if mode == CIFMode.CUTOVER else _BLOCKS_FULL_HISTORY
    return [c for c in coverage if c.coverage_class in classes]


def validate_prepared_by(value) -> str | None:
    """Prepared by is optional free text for the reconciliation pack: one line, at most 200 characters."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise Refused("migration.err_prepared_by_text")
    value = value.strip()
    if not value:
        return None
    if len(value) > _PREPARED_BY_MAX:
        raise Refused("migration.err_prepared_by_too_long", max=_PREPARED_BY_MAX)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise Refused("migration.err_prepared_by_one_line")
    return value


def _cutover_date(scan: store.ScanSession, value) -> date:
    if value is None or value == "":
        raise Refused("migration.err_choose_cutover")
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise Refused("migration.err_cutover_format")
    try:
        chosen = date.fromisoformat(value)
    except ValueError:
        raise Refused("migration.err_cutover_format") from None
    start, end = scan.scan.period_start, scan.scan.period_end
    if start is not None and chosen < start:
        raise Refused("migration.err_cutover_before_start", date=start.isoformat())
    if end is not None and chosen > end:
        raise Refused("migration.err_cutover_after_end", date=end.isoformat())
    return chosen


def _mappings(scan: store.ScanSession, value, errors: list) -> dict[str, str]:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        errors.append(field_refusal("mappings", t("migration.err_mappings_shape")))
        return {}
    questions = {q.key: q for q in scan.scan.questions}
    for key in value:
        if key not in questions:
            errors.append(field_refusal(str(key), t("migration.err_question_unknown")))
    chosen: dict[str, str] = {}
    by_record: dict[tuple[str, str], str] = {}
    for key, question in questions.items():
        # Only a person's answer counts: a suggestion is never applied, and a question not answered
        # yet stays open (a run is refused until it is: require_answered).
        answer = value.get(key)
        if answer is None:
            continue
        if not isinstance(answer, str) or answer not in question.options:
            errors.append(field_refusal(key, t("migration.err_answer_unlisted", question=question.label)))
            continue
        record = (question.source_type, question.source_external_id)
        if by_record.setdefault(record, answer) != answer:
            errors.append(field_refusal(key, t("migration.err_answer_differs", question=question.label)))
            continue
        chosen[key] = answer
    return chosen


def unanswered(scan: store.ScanSession, decisions: MigrationDecisions) -> list[dict]:
    """A refusal for each question the scan asks that the decisions leave unanswered."""
    return [field_refusal(q.key, t("migration.err_answer_missing", question=q.label))
            for q in scan.scan.questions if q.key not in decisions.mappings]


def require_answered(scan: store.ScanSession, decisions: MigrationDecisions) -> None:
    """A run starts only once a person has answered every question its scan asks."""
    if missing := unanswered(scan, decisions):
        raise MigrationError(422, {"errors": missing})


def validate_decisions(scan: store.ScanSession, body: dict) -> MigrationDecisions:
    """Validate a decision set against its scan; every problem is refused at once, one
    field_refusal per field."""
    errors: list[dict] = []
    try:
        mode = CIFMode(body.get("mode"))
    except ValueError:
        mode = None
        errors.append(field_refusal("mode", t("migration.err_choose_mode")))
    if mode is not None:
        blocked = _blockers(scan.scan.coverage, mode)
        if blocked:
            listed = ", ".join(f"{c.source_type} ({shown_count(c.count)})" for c in blocked)
            errors.append(field_refusal("mode", t("migration.err_mode_blocked", mode=t(_MODE_LABELS[mode]),
                                                  records=listed)))
    cutover = None
    if mode == CIFMode.CUTOVER:
        try:
            cutover = _cutover_date(scan, body.get("cutover_date"))
        except Refused as exc:
            errors.append(field_refusal("cutover_date", exc.detail))
    mappings = _mappings(scan, body.get("mappings"), errors)
    prepared_by = None
    try:
        prepared_by = validate_prepared_by(body.get("prepared_by"))
    except Refused as exc:
        errors.append(field_refusal("prepared_by", exc.detail))
    decisions = MigrationDecisions(mode=mode, cutover_date=cutover, mappings=mappings, prepared_by=prepared_by)
    if mode == CIFMode.CUTOVER and not errors and not unanswered(scan, decisions):
        # Dry run: the source decides whether it can carry its books at this date.
        adapter = _adapter(scan.adapter_key)
        try:
            adapter.build_manifest(scan.artifacts, decisions)
        except (ScanError, SourceRevisionError) as exc:
            errors.append(field_refusal("cutover_date", refusal_detail(exc)))
    if errors:
        raise MigrationError(422, {"errors": errors})
    return decisions


def decide(scan: store.ScanSession, body: dict) -> tuple[store.ScanSession, MigrationDecisions]:
    """The scan as it reads under the answers it depends on (store.dependent_scan) and the decision
    set validated against that scan, so every question it asks is one the validator accepts."""
    scan, mappings = store.dependent_scan(scan, body.get("mappings"))
    return scan, validate_decisions(scan, {**body, "mappings": mappings})


@dataclass(frozen=True)
class StartPlan:
    decisions: MigrationDecisions
    # The modules the source needs that do not receive it in this process yet.
    requirements: requirements.RequirementPlan

    @property
    def modules(self) -> list[str]:
        return [r.name for r in self.requirements.requirements]


def _groups(bundle) -> dict[str, list]:
    """Every non-empty CIF group of *bundle* with its records, in phase write order."""
    out = {}
    for groups in PHASE_GROUPS.values():
        for group in groups:
            records = ([bundle.company] if bundle.company else []) if group == "company" else getattr(bundle, group)
            if records:
                out[group] = records
    return out


def _unserved_modules(manifest: CIFImportManifest) -> set[str]:
    """The bundled modules owning a group the source fills that no registered sink receives."""
    needed = set()
    for group in _groups(manifest.bundle):
        try:
            sink_for(group)
        except MissingSinkError:
            if SINK_MODULES[group] != "celerp":
                needed.add(SINK_MODULES[group])
    return needed


def prepare_start(scan: store.ScanSession) -> StartPlan:
    """Everything a start checks before anything is created: the saved decisions, a source
    with records whose manifest and reconciliation totals build, and the modules that must
    receive it. A module this installation does not have or cannot run refuses the start;
    a bundled one that is merely off becomes a preparation step. Blocking: run in a thread."""
    if scan.decisions is None:
        raise MigrationError(422, {"errors": [field_refusal("mode", t("migration.err_choose_mode_first"))]})
    decisions = validate_decisions(scan, store.decisions_json(scan.decisions))
    require_answered(scan, decisions)
    if sum(scan.scan.object_counts.values()) == 0:
        raise MigrationError(422, t(NOTHING_TO_MIGRATE))
    try:
        adapter = _adapter(scan.adapter_key)
        manifest = adapter.build_manifest(scan.artifacts, decisions)
        adapter.source_expectations(scan.artifacts, decisions)
    except (ScanError, SourceRevisionError) as exc:
        raise MigrationError(422, refusal_detail(exc)) from None
    plan = requirements.plan_requirements(dict.fromkeys(_unserved_modules(manifest)))
    unavailable = plan.blocked + plan.needs_consent
    if unavailable:
        raise MigrationError(422, t(MISSING_FEATURES, features=", ".join(r.label for r in unavailable)))
    return StartPlan(decisions, plan)


def scan_view(scan: store.ScanSession) -> dict:
    s = scan.scan
    adapter = get_adapter(scan.adapter_key)
    return {
        "source_system": s.source_system,
        "display_name": adapter.display_name if adapter else s.source_system,
        "file_name": ", ".join(a.original_name for a in scan.artifacts),
        "size_bytes": sum(a.size_bytes for a in scan.artifacts),
        "source_schema_version": s.source_schema_version,
        "company_name": s.company_name,
        "base_currency": s.base_currency,
        "period_start": s.period_start.isoformat() if s.period_start else None,
        "period_end": s.period_end.isoformat() if s.period_end else None,
        "lock_date": s.lock_date.isoformat() if s.lock_date else None,
        "currencies": list(s.currencies),
        "object_counts": dict(s.object_counts),
        "features": list(s.features),
        "coverage": [c.model_dump(mode="json") for c in s.coverage],
        "blockers": [{"source_type": c.source_type, "count": c.count,
                      "reason": c.note or _BLOCKER_REASONS[c.coverage_class]} for c in _blockers(s.coverage)],
        "warnings": [f"{c.source_type} ({shown_count(c.count)}): {c.note or 'not imported'}" for c in s.coverage
                     if c.coverage_class == CoverageClass.UNSUPPORTED_NONFINANCIAL],
        "questions": [{"key": q.key, "source_type": q.source_type, "source_external_id": q.source_external_id,
                       "label": q.label, "options": list(q.options), "suggested": q.suggested}
                      for q in s.questions],
        "decisions": store.decisions_json(scan.decisions) if scan.decisions else None,
        "expires_at": scan.expires_at.isoformat(),
    }


# ── Runs ─────────────────────────────────────────────────────────────────────

def _adapter(key: str) -> SourceAdapter:
    adapter = get_adapter(key)
    if adapter is None:
        raise ScanError(t("migration.err_source_unavailable"))
    return adapter


@lru_cache(maxsize=1)
def _sample_sha256() -> str | None:
    from celerp.importers.sample import SAMPLE_ARTIFACT
    try:
        return store.file_sha256(SAMPLE_ARTIFACT)
    except OSError:
        return None


def _lock_key(run_id: uuid.UUID) -> str:
    return f"migration-run:{run_id}"


async def _try_xact_lock(session: AsyncSession, run_id: uuid.UUID) -> bool:
    return bool(await session.scalar(text("SELECT pg_try_advisory_xact_lock(hashtext(:k))"),
                                     {"k": _lock_key(run_id)}))


async def lock_scan_claim(session: AsyncSession, claim: str) -> MigrationRun | None:
    """Serialize starts from one scan until the caller's transaction ends; returns the run
    already holding the claim, if any. Take it before anything is provisioned."""
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"migration-scan:{claim}"})
    return await session.scalar(select(MigrationRun).where(MigrationRun.scan_claim_sha256 == claim))


async def started_run_id(session: AsyncSession, claim: str, user_id: uuid.UUID) -> uuid.UUID | None:
    """The run *user_id* already started from the scan holding *claim*, if any."""
    return await session.scalar(select(MigrationRun.id).where(
        MigrationRun.scan_claim_sha256 == claim, MigrationRun.created_by_user_id == user_id))


_ILLEGAL = {"start": "migration.err_cannot_start", "cancel": "migration.err_cannot_cancel",
            "finalize": "migration.err_cannot_finalize"}


def _illegal(action: str, run: MigrationRun) -> MigrationError:
    return MigrationError(409, t(_ILLEGAL[action]))


def staged_settings(modules: Sequence[str]) -> dict:
    """The staged company's settings: when the source needs modules that are not receiving
    it yet, the company has them on, with every module turned on in this installation."""
    if not modules:
        return {}
    return set_enabled({}, set(read_config().get("modules", {}).get("enabled", [])) | set(modules))


async def create_run(session: AsyncSession, *, company: Company, user: User, scan: store.ScanSession,
                     decisions: MigrationDecisions, modules: Sequence[str] = (), awaiting: bool = False) -> MigrationRun:
    """A ``preparing`` run of *company* holding the scan's claim; the files stay in the scan
    until ``claim_source``. The caller holds ``lock_scan_claim`` and commits.

    *modules* are those the source needs that do not receive it yet (``staged_settings``
    gives them to the company). *awaiting* marks a run that waits for a restart to bring
    them up; ``resume_prepared_runs`` starts it then."""
    require_answered(scan, decisions)
    adapter = _adapter(scan.adapter_key)
    await asyncio.to_thread(store.verify_unchanged, scan.token, owner=scan.owner)
    first = scan.artifacts[0]
    run = MigrationRun(
        company_id=company.id, created_by_user_id=user.id, scan_claim_sha256=store.scan_claim(scan.token),
        source_system=adapter.key, source_artifact_name=first.original_name,
        prepared_by=decisions.prepared_by, source_artifact_sha256=first.sha256,
        source_schema_version=scan.scan.source_schema_version, source_lock_date=scan.scan.lock_date,
        adapter_version=adapter.adapter_version,
        cif_version=MIGRATION_CIF_VERSION, mode=str(decisions.mode), status=_S.PREPARING.value, phase_state={},
        coverage={"entries": [c.model_dump(mode="json") for c in scan.scan.coverage]},
        mapping_decisions=store.decisions_json(decisions),
        source_summary={
            "artifacts": [{"name": a.path.name, "original_name": a.original_name,
                           "size_bytes": a.size_bytes, "sha256": a.sha256} for a in scan.artifacts],
            "bootstrap": scan.owner[0] == "bootstrap",
            "sample": len(scan.artifacts) == 1 and first.sha256 == _sample_sha256(),
            "modules": sorted(modules),
            "awaiting_modules": awaiting,
        },
        reconciliation={}, error_summary={},
    )
    session.add(run)
    await session.flush()
    return run


async def claim_source(session: AsyncSession, run_id: uuid.UUID, *, token: str | None, start: bool) -> bool:
    """Finish a start: move the claimed scan's files into run storage, then start the run
    (*start*) or leave it ready. Commits.

    Idempotent, so a repeated start and startup recovery both finish a start that died
    part way; only a ``preparing`` run is changed. Returns whether this call started the
    run, so exactly one caller schedules the runner. A source found in neither place
    fails the run. Locks in canonical order, as a start takes them: the scan claim, the run's
    company, the run row."""
    run = await session.get(MigrationRun, run_id)
    if run is None:
        return False
    await lock_scan_claim(session, run.scan_claim_sha256)
    await lock_company(session, run.company_id)
    await _lock_run(session, run, company=False)
    if run.status != _S.PREPARING:
        await session.commit()
        return False
    try:
        await asyncio.to_thread(store.claim_for_run, token, run_id=run.id,
                                stored_names=[a["name"] for a in run.source_summary["artifacts"]])
    except store.SourceMissingError as exc:
        run.status = _S.FAILED.value
        run.error_summary = {"message": exc.detail}
        await session.commit()
        return False
    run.status = _S.READY.value
    if start:
        await request_start(session, run)
    await session.commit()
    return start


async def recover_preparing_runs(session: AsyncSession) -> int:
    """Finish every start that died after its run was committed; the owner starts each
    recovered run from its progress page. Returns how many were examined."""
    rows = (await session.execute(select(MigrationRun.id, MigrationRun.scan_claim_sha256)
                                  .where(MigrationRun.status == _S.PREPARING.value))).all()
    for run_id, claim in rows:
        try:
            await claim_source(session, run_id, token=store.find_scan_token(claim), start=False)
        except Exception as exc:
            await session.rollback()
            logger.warning("Migration %s could not be recovered: %s", run_id, type(exc).__name__)
    return len(rows)


def _modules_running(run: MigrationRun) -> bool:
    return requirements.plan_requirements(dict.fromkeys(run.source_summary.get("modules", []))).ready


async def resume_prepared_runs(session: AsyncSession) -> int:
    """Start each run that waited for its modules, once a restart has them running; a run
    whose modules are still not running keeps waiting. Returns how many started."""
    waiting = (await session.scalars(select(MigrationRun.id).where(
        MigrationRun.status == _S.READY.value,
        MigrationRun.source_summary["awaiting_modules"].as_boolean().is_(True)))).all()
    started = []
    for run_id in waiting:
        try:
            run = await session.get(MigrationRun, run_id)
            await _lock_run(session, run)
            if not run.source_summary.get("awaiting_modules") or not _modules_running(run):
                await session.rollback()
                continue
            run.source_summary = {**run.source_summary, "awaiting_modules": False}
            await request_start(session, run)
            await session.commit()
        except Exception as exc:
            await session.rollback()
            logger.warning("Migration %s could not be resumed: %s", run_id, type(exc).__name__)
            continue
        started.append(run_id)
    for run_id in started:
        schedule_run(run_id)
    return len(started)


def _owned_runs(user_id: uuid.UUID) -> Select:
    """The runs *user_id* started in a company they are still an active member of, each with
    their role there, the company's settings and its name; `_may_manage` says which they control.

    Control follows the user's own membership, never the company their current token is
    scoped to, so the owner watches and acts on a staged company from their working session."""
    return (select(MigrationRun, UserCompany.role, Company.settings, Company.name)
            .join(UserCompany, (UserCompany.company_id == MigrationRun.company_id)
                  & (UserCompany.user_id == user_id) & UserCompany.is_active.is_(True))
            .join(Company, Company.id == MigrationRun.company_id)
            .where(MigrationRun.created_by_user_id == user_id))


def _may_manage(row) -> bool:
    return role_has_permission(row.settings, normalize_role(row.role), "manage_company_lifecycle")


async def get_owned_migration_run(session: AsyncSession, run_id: uuid.UUID, user_id: uuid.UUID) -> MigrationRun:
    """The run, if *user_id* started it and still owns its company; otherwise not found.
    The request then acts for the run's company, so its company lock judges that control again."""
    row = (await session.execute(_owned_runs(user_id).where(MigrationRun.id == run_id))).first()
    if row is None or not _may_manage(row):
        raise MigrationError(404, t(NOT_FOUND))
    act_for(session, row[0].company_id, user_id, normalize_role(row.role), "manage_company_lifecycle")
    return row[0]


async def _lock_run(session: AsyncSession, run: MigrationRun, *, company: bool = True) -> None:
    """Canonical lock order: the company first, then the run row, named within its company."""
    if company:
        await lock_company(session, run.company_id)
    (await session.execute(select(MigrationRun)
                           .where(MigrationRun.id == run.id, MigrationRun.company_id == run.company_id)
                           .with_for_update(key_share=True).execution_options(populate_existing=True))).scalar_one()


async def request_start(session: AsyncSession, run: MigrationRun) -> None:
    """Persist the intent to start or resume. The caller commits, then schedules the runner."""
    await _lock_run(session, run)
    if not can_transition(_S(run.status), _S.RUNNING):
        raise _illegal("start", run)
    if run.source_summary.get("awaiting_modules"):
        raise MigrationError(409, t(STILL_PREPARING))
    if run.status != _S.READY and not store.run_dir(run.id).exists():
        raise MigrationError(409, t("migration.err_source_deleted"))
    if not await _try_xact_lock(session, run.id):
        raise MigrationError(409, t(ALREADY_RUNNING))
    now = datetime.now(timezone.utc)
    if run.status == _S.READY_TO_FINALIZE:
        run.phase_state = {}  # a re-run replays every phase; replayed records are skipped
    run.status = _S.RUNNING.value
    run.started_at = now
    run.heartbeat_at = now
    run.cancel_requested_at = None
    run.error_summary = {}
    await session.flush()


async def request_cancel(session: AsyncSession, run: MigrationRun) -> None:
    """Persist a cancel request; the runner stops between batches. Commits.

    Only the run row is locked: the runner holds the company lock during a batch, and a
    cancel is saved at once, so the request is judged again without waiting for it."""
    await judge_without_company_lock(session, run.company_id)
    await _lock_run(session, run, company=False)
    if not can_transition(_S(run.status), _S.CANCEL_REQUESTED):
        raise _illegal("cancel", run)
    run.status = _S.CANCEL_REQUESTED.value
    run.cancel_requested_at = datetime.now(timezone.utc)
    await session.commit()


_TASKS: set[asyncio.Task] = set()


def schedule_run(run_id: uuid.UUID) -> None:
    """Start the runner in this process. The run row, not the task, is authoritative.

    The runner outlives the request that starts it, so it runs in a context of its own:
    none of the request's state (its module admissions, its write tracking) carries over,
    only the starter's language for the messages the run records."""
    context = contextvars.Context()
    context.run(set_lang, current_lang())
    task = context.run(asyncio.get_running_loop().create_task, run_migration(run_id))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


def running_tasks() -> list[asyncio.Task]:
    """The runners still going in this process; shutdown stops them like any background job."""
    return list(_TASKS)


def _source(run: MigrationRun) -> tuple[SourceAdapter, list[Artifact], MigrationDecisions]:
    """Blocking, since it hashes the source: callers run it in a worker thread."""
    directory = store.run_dir(run.id)
    artifacts = [Artifact(directory / a["name"], a["original_name"], a["size_bytes"], a["sha256"])
                 for a in run.source_summary.get("artifacts", [])]
    if not artifacts or not all(a.path.is_file() for a in artifacts):
        raise ScanError(t("migration.err_source_deleted"))
    # Every read of the run's source is bound to the file that was scanned: size first, then the hash.
    if any(store.artifact_changed(a) for a in artifacts):
        raise ScanError(t("migration.err_source_changed"))
    return _adapter(run.source_system), artifacts, store.decisions_from_json(run.mapping_decisions)


# ── Runner ───────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class _Step:
    group: str
    sink: MigrationSink
    record: object


def _phase_steps(manifest: CIFImportManifest) -> dict[MigrationPhase, list[_Step]]:
    """Every record per phase, in write order; raises MissingSinkError before any write."""
    filled = _groups(manifest.bundle)
    steps: dict[MigrationPhase, list[_Step]] = {}
    for phase, groups in PHASE_GROUPS.items():
        steps[phase] = []
        for group in groups:
            if group in filled:
                sink = sink_for(group)
                steps[phase].extend(_Step(group, sink, r) for r in filled[group])
    return steps


def _next_batch(steps: list[_Step], cursor: int) -> list[_Step]:
    first = steps[cursor]
    batch = [first]
    for step in steps[cursor + 1:]:
        if len(batch) >= first.sink.batch_size or step.group != first.group:
            break
        batch.append(step)
    return batch


def _maker():
    import celerp.db  # resolved per call: the engine is replaced in tests and on reconfigure
    return lambda: AsyncSession(bind=celerp.db.engine, expire_on_commit=False)


def _phase_entry(state: dict, phase: MigrationPhase) -> dict:
    return {"status": "pending", "cursor": 0, "created": 0, "skipped": 0, "errors": 0, **state.get(phase.value, {})}


async def _checkpoint(session: AsyncSession, company_id: uuid.UUID, run_id: uuid.UUID, phase: MigrationPhase,
                      state: dict) -> str:
    """Persist progress (phase state, current phase, heartbeat only) and return the live status.
    The run is named by its company as well, so a batch's write is seen under its company's lock."""
    return (await session.execute(
        update(MigrationRun).where(MigrationRun.id == run_id, MigrationRun.company_id == company_id)
        .values(phase_state=state, current_phase=phase.value, heartbeat_at=datetime.now(timezone.utc))
        .returning(MigrationRun.status)
    )).scalar_one()


async def _set_status(session: AsyncSession, run: MigrationRun, new: MigrationStatus) -> bool:
    if not can_transition(_S(run.status), new):
        return False
    run.status = new.value
    run.heartbeat_at = datetime.now(timezone.utc)
    return True


async def _stop_if_cancelled(maker, run_id: uuid.UUID, status: str) -> bool:
    """True when the runner must stop: cancel requested (now cancelled) or no longer running."""
    if status == _S.RUNNING:
        return False
    if status == _S.CANCEL_REQUESTED:
        async with maker() as s:
            run = await s.get(MigrationRun, run_id, with_for_update={"key_share": True})
            await _set_status(s, run, _S.CANCELLED)
            await s.commit()
    return True


class IncompleteMigrationError(Exception):
    """Source records the manifest holds that have no durable entity mapping after import."""

    def __init__(self, missing: list[tuple[str, str]]) -> None:
        self.missing = missing
        by_type: dict[str, int] = {}
        for source_type, _ in missing:
            by_type[source_type] = by_type.get(source_type, 0) + 1
        counts = ", ".join(f"{t} ({n})" for t, n in by_type.items())
        subject = "1 source record has" if len(missing) == 1 else f"{len(missing)} source records have"
        super().__init__(f"{subject} no imported Celerp record: {counts}.")


_REFUSAL_FIELDS = ("message_key", "params", "also")


def _failure_details(exc: Exception) -> tuple[int, dict]:
    """The failed batch's rejected-record count and the extra error summary a failure carries."""
    if isinstance(exc, MigrationBatchError):
        return len(exc.errors), {k: exc.refusal[k] for k in _REFUSAL_FIELDS if k in exc.refusal}
    if isinstance(exc, IncompleteMigrationError):
        return 0, {"missing": record_identities(exc.missing)}
    if isinstance(exc, HTTPException) and isinstance(exc.detail, dict):
        # A domain refusal (catalog_refusal) is worded at read time, like a batch's.
        return 0, {k: exc.detail[k] for k in _REFUSAL_FIELDS if k in exc.detail}
    return 0, {}


def _failure_message(exc: Exception) -> str:
    """The owner's reason for a failure. Sinks and domain services raise messages written
    for the owner; a module gone missing, a database or a storage failure is shown plainly
    and logged, so no package, query or path reaches the page."""
    if isinstance(exc, MissingSinkError):
        return FEATURE_STOPPED
    if isinstance(exc, HTTPException):
        return refusal_text(exc.detail)
    if isinstance(exc, (SQLAlchemyError, OSError)) or not str(exc):
        logger.warning("Migration failed: %s", type(exc).__name__, exc_info=exc)
        return STOPPED
    return str(exc)


async def _fail(maker, run_id: uuid.UUID, phase: MigrationPhase, cursor: int, exc: Exception) -> None:
    errors, details = _failure_details(exc)
    async with maker() as s:
        run = await s.get(MigrationRun, run_id, with_for_update={"key_share": True})
        state = dict(run.phase_state)
        state[phase.value] = {**_phase_entry(state, phase), "status": "failed", "cursor": cursor, "errors": errors}
        run.phase_state = state
        run.current_phase = phase.value
        run.error_summary = {"phase": phase.value, "batch_cursor": cursor,
                             "error_class": type(exc).__name__, "message": _failure_message(exc), **details}
        await _set_status(s, run, _S.FAILED)
        await s.commit()


class IncompatibleImporterVersion(Exception):
    """The run's cursors and mappings were made by an importer whose output may differ now."""

    def __init__(self) -> None:
        super().__init__(t(OLDER_IMPORTER))


def _require_same_importer(run: MigrationRun, adapter: SourceAdapter) -> None:
    """A run resumes only under the adapter and migration CIF versions it started with:
    a changed importer can include, identify or order records differently."""
    if run.adapter_version != adapter.adapter_version or run.cif_version != MIGRATION_CIF_VERSION:
        raise IncompatibleImporterVersion()


class ChangedLockDate(Exception):
    """The source now carries a different lock date from the one the run recorded."""

    def __init__(self) -> None:
        super().__init__(CHANGED_LOCK_DATE)


def _require_same_lock_date(run: MigrationRun, manifest: CIFImportManifest) -> None:
    """A run installs the lock date it recorded when it was created; a source whose lock
    date has moved since would verify books against a different lock, so it is refused."""
    if manifest.lock_date != run.source_lock_date:
        raise ChangedLockDate()


async def run_migration(run_id: uuid.UUID) -> None:
    """Run or resume one migration to ready_to_finalize, failed or cancelled.

    A second runner for the same run cannot take the session lock and returns at once
    without writing anything."""
    import celerp.db

    async with celerp.db.engine.connect() as holder:
        locked = await holder.scalar(text("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": _lock_key(run_id)})
        await holder.commit()
        if not locked:
            return
        try:
            await _run_locked(run_id)
        except Exception as exc:
            # Every step records its own failure; this is the one place an error none of them
            # caught ends the run, so it is never left running or verifying with nothing behind it.
            logger.exception("Migration runner stopped: %s", type(exc).__name__)
            await _fail_if_working(run_id, exc)
        finally:
            await _clean_run_attachments(run_id)
            await holder.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": _lock_key(run_id)})
            await holder.commit()


async def _fail_if_working(run_id: uuid.UUID, exc: Exception) -> None:
    """Fail a run still marked running or verifying at the step it was on, from the cursor its
    last commit confirmed, so starting it again resumes there."""
    maker = _maker()
    async with maker() as s:
        run = await s.get(MigrationRun, run_id)
        if run is None or run.status not in (_S.RUNNING, _S.RECONCILING):
            return
        state = dict(run.phase_state)
        phase = MigrationPhase(run.current_phase) if run.current_phase else next(
            (p for p in IMPORT_PHASES if _phase_entry(state, p)["status"] != "done"), _P.RECONCILIATION)
        cursor = _phase_entry(state, phase)["cursor"]
    await _fail(maker, run_id, phase, cursor, exc)


async def _run_locked(run_id: uuid.UUID) -> None:
    maker = _maker()
    async with maker() as s:
        run = await s.get(MigrationRun, run_id)
        if run is None or await _stop_if_cancelled(maker, run_id, run.status):
            return
        company_id, user_id, state = run.company_id, run.created_by_user_id, dict(run.phase_state)
        first_pending = next((p for p in IMPORT_PHASES if _phase_entry(state, p)["status"] != "done"), None)
        stopped_at = first_pending or _P.RECONCILIATION
        try:
            adapter, artifacts, decisions = await asyncio.to_thread(_source, run)
            _require_same_importer(run, adapter)
            manifest = await asyncio.to_thread(adapter.build_manifest, artifacts, decisions)
            _require_same_lock_date(run, manifest)
            steps = _phase_steps(manifest)
            read_attachment = partial(adapter.read_attachment, artifacts, decisions)
        except Exception as exc:  # a missing source, adapter or module sink, or a changed importer or lock date: nothing written
            await _fail(maker, run_id, stopped_at, _phase_entry(state, stopped_at)["cursor"], exc)
            return
    for phase in IMPORT_PHASES:
        entry = _phase_entry(state, phase)
        if entry["status"] == "done":
            continue
        phase_steps = steps[phase]
        cursor = entry["cursor"]
        if cursor >= len(phase_steps):
            state[phase.value] = {**entry, "status": "done"}
            async with maker() as s:
                status = await _checkpoint(s, company_id, run_id, phase, state)
                await s.commit()
            if await _stop_if_cancelled(maker, run_id, status):
                return
            continue
        while cursor < len(phase_steps):
            batch = _next_batch(phase_steps, cursor)
            try:
                async with maker() as s:
                    await lock_company(s, company_id)
                    context = SinkContext(session=s, company_id=company_id, user_id=user_id, run_id=run_id,
                                          read_attachment=read_attachment)
                    records = [b.record for b in batch]
                    result = await batch[0].sink.import_batch(context, records)
                    validate_batch_result(records, result)  # any rejected record rolls the batch back
                    advanced = cursor + len(batch)
                    written = {**entry, "cursor": advanced, "created": entry["created"] + result.created,
                               "skipped": entry["skipped"] + result.skipped, "errors": 0,
                               "status": "done" if advanced >= len(phase_steps) else "running"}
                    # The run row, then the linked files' cleanup tasks, then the mappings: rank order, one commit.
                    status = await _checkpoint(s, company_id, run_id, phase, {**state, phase.value: written})
                    if context.linked_cleanup_tasks:
                        await s.execute(delete(MigrationCleanupTask)
                                        .where(MigrationCleanupTask.company_id == company_id,
                                               MigrationCleanupTask.id.in_(context.linked_cleanup_tasks)))
                    await _record_mappings(s, run_id, batch[0].group, result.mappings, records)
                    await s.commit()
            except Exception as exc:
                # The cursor the database last confirmed: a commit whose outcome is unknown is
                # replayed from the batch start, and the sinks skip whatever did land.
                await _fail(maker, run_id, phase, entry["cursor"], exc)
                return
            cursor, entry = advanced, written
            state[phase.value] = entry
            if await _stop_if_cancelled(maker, run_id, status):
                return

    await _reconcile_run(maker, run_id, state,
                         [(r.source_type, r.source_external_id) for r in manifest.bundle.source_records()])


async def _record_mappings(session: AsyncSession, run_id: uuid.UUID, group: str, mappings, records) -> None:
    """Persist every mapping a batch returned, created or skipped; a replay adds nothing.
    A journal written for a record Celerp does not store as a journal, such as the lines of a
    receipt that its payment cannot carry, or for a journal that says it carries lines of such a
    record, is a journal fallback; every other mapping is native."""
    if not mappings:
        return
    native = {(r.source_type, r.source_external_id) for r in records
              if isinstance(r, CIFBankTransfer) or isinstance(r, CIFJournalEntry) and not r.fallback}
    table = MigrationEntityMap.__table__
    await session.execute(pg_insert(table).values([{
        "id": uuid.uuid4(), "migration_run_id": run_id, "source_type": m.source_type,
        "source_external_id": m.source_external_id, "target_entity_type": m.target_entity_type,
        "target_entity_id": m.target_entity_id, "status": m.status,
        "metadata": {"group": group, "representation": "journal_fallback" if m.target_entity_type == "journal_entry"
                                 and (m.source_type, m.source_external_id) not in native else "native"},
    } for m in mappings]).on_conflict_do_nothing(constraint="uq_migration_entity_map_source"))


# ── Reconciliation ───────────────────────────────────────────────────────────

def _registered_sinks() -> list[MigrationSink]:
    sinks: dict[str, MigrationSink] = {}
    for group in SINK_MODULES:
        try:
            sink = sink_for(group)
        except MissingSinkError:
            continue
        sinks.setdefault(sink.key, sink)
    return list(sinks.values())


def _rule(expectation: ReconciliationExpectation) -> tuple[str, Decimal]:
    tol = expectation.tolerance
    if tol.kind == ToleranceKind.EXACT:
        return "exact", Decimal(0)
    allowance = Decimal(tol.max_units).scaleb(-tol.precision)
    return f"within {allowance} {tol.currency}", allowance


def _same_places(*figures: Decimal) -> list[str]:
    """The figures written to one number of decimal places, the most any of them carries,
    so a row never shows 57.00 beside 57.0 and no difference is rounded away."""
    places = max(max(0, -f.as_tuple().exponent) for f in figures)
    return [str(round_places(f, places)) for f in figures]


def _row(expectation: ReconciliationExpectation, actual: Decimal | None, reported: bool = False) -> dict:
    """One check: the source's figure beside Celerp's. A figure either side cannot state fails and
    cannot be accepted on review; only a zero in the source with no record in Celerp (*reported*
    false) is not applicable."""
    rule, allowance = _rule(expectation)
    expected = expectation.expected
    row = {"check": str(expectation.measure), "key": expectation.key, "currency": expectation.currency,
           "label": expectation.label, "credit_normal": expectation.credit_normal,
           "source": None if expected is None else str(expected), "celerp": None if actual is None else str(actual),
           "difference": None, "rule": rule, "result": "fail"}
    if expected is None:
        row["rule"] = f"{rule}; the source does not state this figure"
        return row
    if actual is None:
        if expected == 0 and not reported:
            row.update(celerp="0", difference="0", result="n-a",
                       rule="No figure in the source and none in Celerp")
        else:
            row["rule"] = f"{rule}; Celerp cannot measure this figure"
        return row
    difference = actual - expected
    source, celerp, shown = _same_places(expected, actual, difference)
    row.update(source=source, celerp=celerp, difference=shown)
    if difference == 0:
        row["result"] = "pass"
    elif abs(difference) <= allowance:
        row["result"] = "rounding"
    return row


def _measured(row: dict) -> bool:
    """A failed check with real figures on both sides, as opposed to one that could not be measured."""
    try:
        return (
            row.get("celerp") is not None
            and to_decimal(row["difference"]).is_finite()
            and to_decimal(row["difference"]) != 0
            and to_decimal(row["source"]).is_finite()
            and to_decimal(row["celerp"]).is_finite()
        )
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return False


def _unread_row(name: str, count: int | None) -> dict:
    """The failed check for one part of the source that could not be read."""
    counted = "" if count is None else f" ({count})"
    return {"check": HISTORY_CHECK, "key": name, "currency": None, "label": "", "credit_normal": False,
            "source": None, "celerp": None, "difference": None, "result": "fail",
            "rule": f"Not read from the source{counted}: the history moved is incomplete, "
                    "and balances that match do not show it complete"}


def _reviewable(row: dict) -> bool:
    """A failed check that may be accepted on review: history the source could not give,
    accepted as incomplete. A measured mismatch is money or stock Celerp holds differently from
    the source, which an import carries exactly or not at all, so no review accepts one."""
    return row.get("check") == HISTORY_CHECK


def reviewable_differences(report: dict) -> bool:
    """Only incomplete history may be accepted after explicit review.

    Measured mismatches, missing measurements or corrupt rows cannot be waived by a checkbox.
    """
    failures = [row for row in report.get("rows", []) if row.get("result") == "fail"]
    return bool(failures) and len(failures) == report.get("blockers") and all(map(_reviewable, failures))


async def _verification(session: AsyncSession, run: MigrationRun) -> dict:
    """Compare the source's own figures with what Celerp now holds. Raises on a provider failure."""
    adapter, artifacts, decisions = await asyncio.to_thread(_source, run)
    expectations = await asyncio.to_thread(adapter.source_expectations, artifacts, decisions)
    context = SinkContext(session=session, company_id=run.company_id, user_id=run.created_by_user_id, run_id=run.id,
                          read_attachment=partial(adapter.read_attachment, artifacts, decisions))
    measured: dict[tuple, Decimal | None] = {}
    for sink in _registered_sinks():
        for m in await sink.reconcile(context, expectations):
            measured[(str(m.measure), m.key, m.currency)] = m.actual
    rows = [_row(e, measured.get(k), k in measured) for e in expectations.expectations
            for k in [(str(e.measure), e.key, e.currency)]]
    rows += [_unread_row(name, count) for name, count in sorted(expectations.unread.items())]
    return {"generated_at": datetime.now(timezone.utc).isoformat(), "rows": rows,
            "blockers": sum(1 for r in rows if r["result"] == "fail")}


async def _unmapped(session: AsyncSession, run_id: uuid.UUID,
                    expected: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Manifest source identities with no durable entity mapping for this run."""
    mapped = {tuple(row) for row in await session.execute(
        select(MigrationEntityMap.source_type, MigrationEntityMap.source_external_id)
        .where(MigrationEntityMap.migration_run_id == run_id)
    )}
    return [key for key in expected if key not in mapped]


async def _reconcile_run(maker, run_id: uuid.UUID, state: dict, expected: list[tuple[str, str]]) -> None:
    """Verify every manifest record has a durable mapping, then the source's own figures.

    Completeness is checked first: matching totals cannot show a lost record."""
    async with maker() as s:
        run = await s.get(MigrationRun, run_id, with_for_update={"key_share": True})
        if run.status != _S.RUNNING:
            if run.status == _S.CANCEL_REQUESTED:
                await _set_status(s, run, _S.CANCELLED)
                await s.commit()
            return
        missing = await _unmapped(s, run_id, expected)
        if missing:
            run.reconciliation = {}
        else:
            state[_P.RECONCILIATION.value] = {**_phase_entry(state, _P.RECONCILIATION), "status": "running"}
            run.phase_state = dict(state)
            run.current_phase = _P.RECONCILIATION.value
            await _set_status(s, run, _S.RECONCILING)
        await s.commit()
    if missing:
        await _fail(maker, run_id, _P.RECONCILIATION, 0, IncompleteMigrationError(missing))
        return
    async with maker() as s:
        run = await s.get(MigrationRun, run_id)
        try:
            report = await _verification(s, run)
        except Exception as exc:
            await s.rollback()
            run = await s.get(MigrationRun, run_id, with_for_update={"key_share": True}, populate_existing=True)
            run.reconciliation = {}
            await s.commit()
            await _fail(maker, run_id, _P.RECONCILIATION, 0, exc)
            return
        await s.rollback()  # measurement only; nothing it read is kept locked
        run = await s.get(MigrationRun, run_id, with_for_update={"key_share": True}, populate_existing=True)
        ready = report["blockers"] == 0 or reviewable_differences(report)
        state[_P.RECONCILIATION.value] = {**_phase_entry(state, _P.RECONCILIATION),
                                          "status": "done" if ready else "failed"}
        if ready:
            state[_P.READY_TO_FINALIZE.value] = {**_phase_entry(state, _P.READY_TO_FINALIZE), "status": "done"}
        run.phase_state = dict(state)
        run.reconciliation = report
        run.current_phase = (_P.READY_TO_FINALIZE if ready else _P.RECONCILIATION).value
        # A check that could not be measured is named first: until it is, the differences found
        # are not the whole story.
        failed = [row for row in report.get("rows", []) if row.get("result") == "fail" and not _reviewable(row)]
        unmeasured = sum(1 for row in failed if not _measured(row))
        run.error_summary = {} if ready else {
            "phase": _P.RECONCILIATION.value, "batch_cursor": 0, "error_class": "Mismatch",
            **({"message_key": "migration.err_unmeasured", "params": {"n": unmeasured}} if unmeasured else
               {"message_key": "migration.err_differences_not_exact", "params": {"n": len(failed)}}),
        }
        await _set_status(s, run, _S.READY_TO_FINALIZE if ready else _S.FAILED)
        await s.commit()


# ── Finish, discard and housekeeping ─────────────────────────────────────────

async def is_company_migration_staged(session: AsyncSession, company_id: uuid.UUID) -> bool:
    """Whether *company_id* is a company staged for a migration and not yet finished.

    This is the one test every other module uses. It reads the migration's own staging
    flag, never ``is_active``: a deactivated company is not staged, and a staged company
    stays staged until its migration finalizes."""
    return bool(await session.scalar(select(Company.is_migration_staged).where(Company.id == company_id)))


async def finalize(session: AsyncSession, run: MigrationRun, posting_accounts: dict | None = None,
                   *, reviewed_by: User | None = None) -> MigrationRun:
    """Re-check verification under the company lock, then set the posting accounts
    (``posting_readiness.apply_choices`` with ``posting_accounts``), install the source's
    lock date and activate the company in one commit, so the company never becomes normal
    without its lock or the accounts its workflows post to. Migrated stock recording no
    inventory account is placed in the same commit (lot_origin.place_company_stock).
    History the source could not give finishes only with ``reviewed_by``, whose name and the
    time are kept in the verification report and the pack; a measured money or stock
    difference never finishes (``reviewable_differences``). The accounts chosen are saved for the
    creator's next client from the same source (``migration_templates.remember``)."""
    await _lock_run(session, run)
    if run.status != _S.READY_TO_FINALIZE:
        raise _illegal("finalize", run)
    run_id = run.id  # read before a rollback expires the row
    try:
        report = await _verification(session, run)
        # Approval applies to the exact figures shown, never a changed set of numbers.
        if report["blockers"] and (
            report.get("rows") != (run.reconciliation or {}).get("rows")
            or not reviewable_differences(report)
        ):
            run.reconciliation = report
            await session.commit()
            raise MigrationError(409, t("migration.err_verification_stale"))
        if report["blockers"] and reviewed_by is None:
            raise MigrationError(409, t("migration.err_review_differences"))
        company = await session.get(Company, run.company_id)
        try:
            chosen = await posting_readiness.apply_choices(session, run.company_id, posting_accounts)
        except posting_readiness.ReadinessError as exc:
            await session.rollback()
            raise MigrationError(409, exc.detail) from None
        await add_missing_required_defaults(session, run.company_id)
        if run.source_lock_date:
            write_period_lock(company, run.source_lock_date.isoformat(), run.created_by_user_id)
        company.is_active = True
        company.is_migration_staged = False
        # Startup skipped the company while staged; tell it now rather than at the next boot.
        from celerp.services.tax_seed_notice import reconcile_tax_seed_notices
        await reconcile_tax_seed_notices(session, run.company_id, company.settings)
        if report["blockers"]:
            report["reviewed_differences"] = {"by": reviewed_by.name or reviewed_by.email,
                                              "at": datetime.now(timezone.utc).isoformat()}
        await place_company_stock(session, run.company_id)
        await migration_templates.remember(session, run, chosen)
        run.reconciliation = report
        run.status = _S.COMPLETED.value
        run.current_phase = _P.READY_TO_FINALIZE.value
        run.completed_at = datetime.now(timezone.utc)
        await session.commit()
    except MigrationError:
        raise
    except ScanError as exc:  # the source is gone, changed, or no longer reads: nothing to finish against
        await session.rollback()
        raise MigrationError(409, catalog_refusal("error.refusal_as_written", text=str(exc))) from None
    except Exception:
        await session.rollback()
        logger.exception("Migration %s could not be finalized", run_id)
        raise MigrationError(500, t("migration.err_finalize_failed")) from None
    await _cleanup_source(session, run)
    return run


async def _cleanup_source(session: AsyncSession, run: MigrationRun) -> bool:
    """Delete a run's source files; a failure is recorded on the run for a later retry."""
    summary = dict(run.source_summary)
    try:
        store.remove_run_dir(run.id)
    except OSError as exc:
        summary["source_cleanup"] = f"The source file could not be deleted: {exc}"
        removed = False
    else:
        summary.pop("source_cleanup", None)
        removed = True
    if summary != run.source_summary:
        run.source_summary = summary
        await session.commit()
    return removed


async def company_tables(session: AsyncSession) -> list[str]:
    return list((await session.scalars(text(
        "SELECT c.table_name FROM information_schema.columns c "
        "JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name "
        "WHERE c.table_schema = current_schema() AND c.column_name = 'company_id' AND t.table_type = 'BASE TABLE' "
        "ORDER BY c.table_name"))).all())


START_COMPANY_PAGE = "/setup/start-company"


def _changed_outside(kind: str, table: str) -> dict:
    """The refusal for a table changed outside Celerp (``db_catalog.changed_outside``)."""
    if kind == "outside_reference":
        return refusal(
            "migration.discard_outside_reference",
            f"This migration cannot be discarded because the table {table}, which was added outside "
            "Celerp (by an installed module or a direct database change), refers to Celerp's "
            "records. Nothing was deleted. Ask whoever installed that module or changed the "
            "database to remove that reference.", table=table)
    return refusal(
        "migration.discard_partition_key",
        f"This migration cannot be discarded because the table {table} was changed outside "
        "Celerp (by an installed module or a direct database change) in a way discarding cannot "
        "safely handle. Nothing was deleted. Ask whoever installed that module or changed the "
        "database to fix it.", table=table)


async def _refuse_changed_outside(session: AsyncSession) -> None:
    if changed := await db_catalog.changed_outside(session, db_catalog.keyed(await db_catalog.read(session))):
        raise MigrationError(409, _changed_outside(*changed))


async def discard(session: AsyncSession, run: MigrationRun) -> str:
    """Delete a staged company and its runs, then their files; returns where the user goes next.

    The files are deleted after the commit through a cleanup task committed with the
    deletes, so a storage failure never blocks the user and is retried at startup.
    The run is removed, so it is locked FOR UPDATE (its key) up front, never upgraded
    from the NO KEY UPDATE of _lock_run after the company's other rows are deleted. A
    bootstrap discard deletes its owner's login last, so it holds the login before the
    company (hold_owner): the delete then waits only on the login's key. The company's rows
    go under the reset's locks: the connector maintenance fence before the company, as a
    reset takes it, then every table it can read, taken without waiting (company_reset.lock_without_waiting)."""
    from celerp.connectors.ownership import lock_connector_maintenance

    bootstrap = bool(run.source_summary.get("bootstrap"))
    if bootstrap:
        await hold_owner(session, run.created_by_user_id)
    await lock_connector_maintenance(session)
    await lock_company(session, run.company_id)
    (await session.execute(select(MigrationRun)
                           .where(MigrationRun.id == run.id, MigrationRun.company_id == run.company_id)
                           .with_for_update().execution_options(populate_existing=True))).scalar_one()
    company = await session.get(Company, run.company_id)
    if run.status == _S.COMPLETED or not company.is_migration_staged:
        raise MigrationError(409, t(NO_UNFINISHED))
    if not await _try_xact_lock(session, run.id):
        raise MigrationError(409, t(ALREADY_RUNNING))
    try:
        await db_catalog.pin(session)
    except db_catalog.TableElsewhere as exc:
        raise MigrationError(409, _changed_outside("partition_key", exc.table)) from None
    # A transaction holding a row of one of these tables may go on to share the company's
    # key, held here, so they are taken without waiting. A table this connection cannot read
    # is never deleted from: one holding records of the company is refused below.
    schema = await db_catalog.read(session)
    hidden = set(await db_catalog.hidden(session))
    try:
        await lock_without_waiting(session, {k: v for k, v in schema.items() if k not in hidden},
                                   str(run.company_id))
    except DBAPIError as exc:
        if sqlstate(exc) not in BUSY:
            raise
        raise MigrationError(409, refusal(
            "migration.discard_busy",
            "This migration could not be discarded because other changes were being saved at the "
            "same time. Nothing was deleted. Try again.")) from None
    await _refuse_changed_outside(session)
    present = await company_tables(session)
    for table in present:
        if table in _DISCARD_ORDER or table == MigrationCleanupTask.__tablename__:
            continue
        held = await session.scalar(text(f'SELECT 1 FROM "{table}" WHERE company_id = :c LIMIT 1'),
                                    {"c": str(company.id)})
        if held:
            raise MigrationError(409, refusal(
                "migration.discard_unsafe_data",
                f"This migration cannot be discarded because the table {table} holds records of this "
                "company that are not part of the migration, so discarding cannot safely remove them. "
                "They usually come from an installed module or a direct database change. Nothing was "
                "deleted. Ask whoever installed that module or changed the database to remove those "
                "records, then discard again.", table=table))
    # Every Xero read the company started ends with it: its access at the relay is owed a
    # close in this transaction, asked by the cleanup task after the commit and by the fetch
    # loop until the relay confirms, and the pages it stored are deleted after the commit. The
    # company is taken FOR UPDATE first, as its delete below would take it: a read being
    # started holds the company's key until it is written, so it is found here, and a later
    # start finds the company gone.
    from celerp.services.migration_xero_attachments import end_company_reads, end_login_reads, forget_scans  # it imports this module
    await session.execute(select(Company.id).where(Company.id == company.id).with_for_update())
    scans = await end_company_reads(session, company.id)
    run_ids = list((await session.scalars(
        select(MigrationRun.id).where(MigrationRun.company_id == company.id))).all())
    owner_id = run.created_by_user_id
    # The company task removes every file of the company, the staged ones included.
    await session.execute(delete(MigrationCleanupTask).where(
        MigrationCleanupTask.company_id == company.id, MigrationCleanupTask.attachment.is_not(None)))
    task = MigrationCleanupTask(company_id=company.id, run_ids=[str(r) for r in run_ids])
    session.add(task)
    for table in [t for t in _DISCARD_ORDER if t in present]:
        await session.execute(text(f'DELETE FROM "{table}" WHERE company_id = :c'), {"c": str(company.id)})
    await session.execute(text("DELETE FROM companies WHERE id = :c"), {"c": str(company.id)})
    redirect = "/"
    if bootstrap:
        # A login removed ends its own Xero reads the same way; a login kept keeps them.
        kept = await session.begin_nested()
        login_scans = await end_login_reads(session, owner_id)
        gone = await session.execute(text(db_catalog.delete_users_left_without_a_company(
            db_catalog.own_keys(await db_catalog.read(session)))), {"members": [owner_id]})
        if gone.rowcount:
            await kept.commit()
            scans += login_scans
            redirect = "/setup"
        else:
            await kept.rollback()
    elif await first_usable_company_link(session, owner_id) is None:
        redirect = START_COMPANY_PAGE  # the login has no company left
    # A table changed outside Celerp after the first check is reached by the deletes and
    # kept from changing back until the commit, so checking again finds it; the deletes
    # are then rolled back with the refusal.
    await _refuse_changed_outside(session)
    await session.commit()
    task_id = task.id
    session.expunge_all()
    await forget_scans(scans)
    await run_cleanup_task(session, task_id)
    return redirect


async def _delete_task_files(session: AsyncSession, task: MigrationCleanupTask) -> None:
    """Delete what *task* names. An attachment task's file is deleted only while no
    committed record links it: the link and the task's deletion commit together, so a
    linked file whose task survives is never removed."""
    if task.attachment is None:
        await delete_company_data(task.company_id, task.run_ids)
        return
    if await find_event_by_idempotency(session, task.company_id, task.attachment["idempotency_key"]) is None:
        await attachments.delete_stored_file(str(task.company_id), task.attachment["file_id"],
                                             task.attachment["mime"])


async def _run_task(session: AsyncSession, task_id: uuid.UUID, *, runner_holds_lock: bool) -> bool:
    try:
        task = await session.scalar(select(MigrationCleanupTask).where(MigrationCleanupTask.id == task_id)
                                    .with_for_update(skip_locked=True))
        if task is None:  # done, or another sweep holds it
            return True
        # A live runner may be about to link an attachment task's file: leave it to that runner.
        if task.attachment is not None and not runner_holds_lock \
                and not await _try_xact_lock(session, uuid.UUID(task.run_ids[0])):
            await session.rollback()
            return False
        company_deleted = task.attachment is None
        await _delete_task_files(session, task)
        await session.delete(task)
        await session.commit()
    except Exception as exc:
        await session.rollback()
        logger.warning("Migration cleanup task %s is kept for a retry at startup: %s", task_id, type(exc).__name__)
        return False
    if company_deleted:
        # The deletion that made this task (a reset, a restore over a company, a discard)
        # owed the relay a close for each Xero read it ended: asked now it has committed.
        await _close_at_relay_again(session)
    return True


async def run_cleanup_task(session: AsyncSession, task_id: uuid.UUID) -> bool:
    """Delete the files a cleanup task names, then the task: a discarded company's run
    sources and attachment files, or one staged attachment file no committed record
    links. Files already gone count as deleted. After a company's task, asks the relay to
    close the Xero accesses its deletion owed (_close_at_relay_again). A failure, or a runner still working on
    the task's run, keeps the task for the startup sweep and is logged by task id only;
    never raises. Returns whether the task is done."""
    return await _run_task(session, task_id, runner_holds_lock=False)


async def _clean_run_attachments(run_id: uuid.UUID) -> None:
    """Remove the files a run's batches stored but never linked. Called by the runner while
    it still holds the run's lock, so no batch of this run can be linking them."""
    async with _maker()() as s:
        task_ids = (await s.scalars(select(MigrationCleanupTask.id).where(
            MigrationCleanupTask.attachment.is_not(None),
            cast(MigrationCleanupTask.run_ids, JSONB).contains([str(run_id)]),
        ))).all()
        for task_id in task_ids:
            await _run_task(s, task_id, runner_holds_lock=True)


async def _close_at_relay_again(session: AsyncSession) -> int:
    """Ask the relay again to close each Xero access whose close it did not confirm.
    Returns how many are still not confirmed."""
    from celerp.services.migration_xero_attachments import close_owed  # it imports this module
    cloud_ids = (await session.scalars(select(MigrationRelayClose.cloud_id))).all()
    await session.rollback()  # nothing is held while the relay is asked
    return await close_owed(cloud_ids)


async def sweep_cleanup_tasks(session: AsyncSession) -> int:
    """Retry every pending cleanup task and unconfirmed relay close. Returns how many remain."""
    task_ids = (await session.scalars(select(MigrationCleanupTask.id))).all()
    left = sum([not await run_cleanup_task(session, task_id) for task_id in task_ids])
    return left + await _close_at_relay_again(session)


def _retention_start(run: MigrationRun) -> datetime:
    return run.heartbeat_at or run.created_at


def _error_view(run: MigrationRun) -> dict | None:
    """What the owner is told about a failure: the message and the records it names, never
    the exception, cursor or module behind it."""
    summary = run.error_summary or {}
    # A keyed message is worded at read time, in the reader's language.
    message = (refusal_text({"message": "", **summary}) if summary.get("message_key")
               else summary.get("message"))
    if not message:
        return None
    phase = summary.get("phase")
    return {"message": message, "missing": summary.get("missing"),
            "phase": PHASE_LABELS.get(_P(phase)) if phase in _P._value2member_map_ else None}


def _awaiting_restart(run: MigrationRun) -> bool:
    """A started run that waits for Celerp to restart with the modules it turned on."""
    return run.status == _S.READY and bool(run.source_summary.get("awaiting_modules"))


async def mark_restart_by_hand(session: AsyncSession, run_id: uuid.UUID) -> None:
    """Record that the run waits for the owner to restart Celerp: nothing can restart it."""
    run = await session.get(MigrationRun, run_id)
    await _lock_run(session, run)
    run.source_summary = {**run.source_summary, "restart_by_hand": True}
    await session.commit()


async def run_view(session: AsyncSession, run: MigrationRun) -> dict:
    company = await session.get(Company, run.company_id)
    state = run.phase_state or {}
    retained = run.status in (_S.FAILED, _S.CANCELLED, _S.INTERRUPTED)
    return {
        "id": str(run.id),
        "company_id": str(run.company_id),
        "company_name": company.name,
        "source_system": run.source_system,
        "mode": run.mode,
        "cutover_date": (run.mapping_decisions or {}).get("cutover_date"),
        "lock_date": run.source_lock_date.isoformat() if run.source_lock_date else None,
        "status": run.status,
        "current_phase": run.current_phase,
        "phases": [{"phase": p.value, "label": PHASE_LABELS[p],
                    **{k: _phase_entry(state, p)[k] for k in ("status", "created", "skipped", "errors")}}
                   for p in PHASE_ORDER],
        "coverage": (run.coverage or {}).get("entries", []),
        "error": _error_view(run),
        "preparing": _awaiting_restart(run),
        "restart_by_hand": _awaiting_restart(run) and bool(run.source_summary.get("restart_by_hand")),
        "retention_until": (_retention_start(run) + timedelta(days=RETENTION_DAYS)).isoformat() if retained else None,
        "source_deleted": run.status != _S.PREPARING and not store.run_dir(run.id).exists(),
        "prepared_by": run.prepared_by,
        "is_bootstrap_run": bool(run.source_summary.get("bootstrap")),
        "is_sample": bool(run.source_summary.get("sample")),
        "saved_answers": bool(await migration_templates.answers(session, run.created_by_user_id, run.source_system)),
    }


async def open_runs(session: AsyncSession, user_id: uuid.UUID) -> list[dict]:
    """The runs *user_id* started and may still open that still wait on them: not completed,
    and, once stopped, still able to resume because their source is kept. Newest first."""
    rows = (await session.execute(_owned_runs(user_id).where(MigrationRun.status != _S.COMPLETED.value)
                                  .order_by(MigrationRun.created_at.desc()))).all()
    return [{"id": str(row[0].id), "company_name": row.name, "status": row[0].status,
             "preparing": _awaiting_restart(row[0])}
            for row in rows if _may_manage(row)
            and (row[0].status == _S.PREPARING or store.run_dir(row[0].id).exists())]


async def purge_run_sources(session: AsyncSession) -> int:
    """Delete source files of finished runs and of stopped runs past retention. Returns how many."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)
    runs = (await session.scalars(select(MigrationRun).where(MigrationRun.status.in_(
        [_S.COMPLETED.value, _S.FAILED.value, _S.CANCELLED.value, _S.INTERRUPTED.value])))).all()
    removed = 0
    for run in runs:
        due = run.status == _S.COMPLETED or _retention_start(run) < cutoff
        if due and (store.run_dir(run.id).exists() or "source_cleanup" in run.source_summary):
            removed += await _cleanup_source(session, run)
    return removed


async def mark_stale_runs_interrupted(session: AsyncSession, company_id: uuid.UUID | None = None) -> int:
    """Persist as interrupted every active run whose heartbeat is stale and whose runner is gone."""
    cutoff = datetime.now(timezone.utc) - STALE_AFTER
    query = select(MigrationRun).where(
        MigrationRun.status.in_([_S.RUNNING.value, _S.CANCEL_REQUESTED.value, _S.RECONCILING.value]),
        MigrationRun.heartbeat_at < cutoff,
    ).with_for_update(key_share=True, skip_locked=True)
    if company_id is not None:
        query = query.where(MigrationRun.company_id == company_id)
    marked = 0
    for run in (await session.scalars(query)).all():
        if await _try_xact_lock(session, run.id):
            run.status = _S.INTERRUPTED.value
            marked += 1
    await session.commit()
    return marked


async def housekeeping(session: AsyncSession) -> None:
    """Startup maintenance. Preparing runs claim their scans before expired scans are
    purged, so a start that died just before its files moved never loses them."""
    await recover_preparing_runs(session)
    await resume_prepared_runs(session)
    store.purge_expired()
    await mark_stale_runs_interrupted(session)
    await purge_run_sources(session)
    await sweep_cleanup_tasks(session)


_PACK_LOSSES = {CoverageClass.MAPPED_WITH_LOSS.value: "With loss",
                CoverageClass.UNSUPPORTED_NONFINANCIAL.value: "Not moved"}


def reconciliation_pack_csv(run: MigrationRun) -> str:
    """The stored verification report as CSV, with the run's identity above the rows."""
    adapter = get_adapter(run.source_system)
    decisions = run.mapping_decisions or {}
    report = run.reconciliation
    buf = io.StringIO()
    writer = csv.writer(buf)
    # Only the preparer's name is user-authored; "--" is Celerp's own empty marker, not a formula.
    for label, value in (
        ("Run id", str(run.id)),
        ("Source", adapter.display_name if adapter else run.source_system),
        ("Mode", t(_MODE_LABELS[CIFMode(run.mode)])),
        ("Cutover date", decisions.get("cutover_date") or "--"),
        ("Lock date", run.source_lock_date.isoformat() if run.source_lock_date else "--"),
        ("Source hash", run.source_artifact_sha256),
        ("Prepared by", csv_safe(run.prepared_by) if run.prepared_by else "--"),
        ("Generated at", report["generated_at"]),
    ):
        writer.writerow([label, value])
    writer.writerow([])
    if review := report.get("reviewed_differences"):
        writer.writerow(["Differences reviewed by", csv_safe(review["by"])])
        writer.writerow(["Reviewed at", review["at"]])
        writer.writerow([])
    # What was carried with loss or not moved, so the pack records it beside the checks.
    losses = [e for e in (run.coverage or {}).get("entries", []) if e["coverage_class"] in _PACK_LOSSES]
    if losses:
        writer.writerow(["Source type", "Count", "Carried", "Note"])
        for entry in losses:
            writer.writerow([csv_safe(entry["source_type"]), shown_count(entry["count"]), _PACK_LOSSES[entry["coverage_class"]],
                             csv_safe(entry.get("note") or "--")])
        writer.writerow([])
    writer.writerow(["Check", "Key", "Name", "Currency", "Source", "Celerp", "Difference", "Rule", "Result"])
    for row in report["rows"]:
        # Figures are Celerp-formatted decimals; only the text columns can carry a formula.
        writer.writerow([csv_safe(row["check"]), csv_safe(row["key"]), csv_safe(row.get("label") or ""),
                         csv_safe(row["currency"] or ""),
                         row["source"] if row["source"] is not None else "--",
                         row["celerp"] if row["celerp"] is not None else "--",
                         row["difference"] if row["difference"] is not None else "--",
                         csv_safe(row["rule"]), csv_safe(row["result"])])
    return buf.getvalue()
