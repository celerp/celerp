# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Company migration routes.

Two entry modes share one flow (scan, decide, start, watch, verify, finish):

- bootstrap: a fresh install with no user yet. The routes are public, closed for good
  once any user exists, and gated by the one-time setup code where one is configured.
  Start creates the first owner and the staged company in one transaction.
- company: an authenticated company owner moves another company in. Their session stays
  on the company they are working in; they open the new company only after finishing.
  The owner can also email a client how to export a source's one file and scan the file
  the client uploads (``migration_export_requests``).

Run routes belong to the run's creator while they own its company, whichever company
their current token is scoped to (``migrations.get_owned_migration_run``); to anyone
else a run is not found.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser, parse_options_header
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import field_refusal
from celerp.db import get_session
from celerp.importers.adapters.registry import get_adapter, list_adapters
from celerp.models.company import Company, User
from celerp.models.migration import MigrationRun
from celerp.modules import requirements
from celerp.routers.auth import companyless_login, hold_direct_slot, limiter
from celerp.services import bootstrap
from celerp.services import company_handoff_sender as sender
from celerp.services import migration_batches as batches
from celerp.services import migration_export_requests as export_requests_service
from celerp.services import migration_move_requests as move_requests_service
from celerp.services import migration_scan_store as store
from celerp.services import migration_templates
from celerp.services import migration_xero_attachments as xero_attachments
from celerp.services import migrations
from celerp.services import posting_readiness
from celerp.services.auth import (
    HAS_COMPANY,
    MIN_PASSWORD_LENGTH,
    AuthContext,
    get_auth_context,
    hold_companyless_login,
    request_caller,
    validate_password,
)
from celerp.services.business_time import InvalidTimezoneError, business_timezone
from celerp.services.company_lock import end_before_waiting
from celerp.services.permissions import role_has_permission
from celerp.services.provisioning import create_install_owner, provision_migration_company
from ui.i18n import t
from celerp.agent_markers import agent_excluded

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/migrations", tags=["migrations"])

OWNER_ONLY = "migration.err_owner_only"

# Why every role reaches the run routes: a run answers only to its creator while they may
# manage its company (get_owned_migration_run), whichever company the session is on.
OWN_RUNS = "the caller's own migrations, judged by their role in each migration's company"

BOOTSTRAPPED = "migration.err_bootstrapped"
MODULES_NOT_SAVED = "migration.err_modules_not_saved"
BOOTSTRAP: store.ScanOwner = ("bootstrap", None)


class ScanTokenIn(BaseModel):
    scan_token: str


class DecisionsIn(BaseModel):
    """Values are checked by ``migrations.decide`` so every problem is explained."""
    scan_token: str
    mode: Any = None
    cutover_date: Any = None
    mappings: Any = None
    prepared_by: Any = None


class StartFromScanIn(BaseModel):
    scan_token: str
    company_name: str
    timezone: str = ""  # unset is the default business timezone, as at setup


class XeroFetchActionIn(BaseModel):
    """The operation of the Xero fetch the person reviewed, as its view gave it: confirm and
    stop act on that operation only (migration_xero_attachments._reviewed)."""
    operation_id: uuid.UUID


class StartCompanyStartIn(BaseModel):
    email: str
    password: str
    scan_token: str
    company_name: str
    timezone: str = ""  # unset is the default business timezone, as at setup


class FinalizeIn(BaseModel):
    """Posting-account choices and acknowledgment of measured differences."""
    roles: Any = None
    add_accounts: Any = None
    reviewed_differences: bool = False


class BootstrapStartIn(BaseModel):
    scan_token: str
    company_name: str
    timezone: str = ""  # unset is the default business timezone, as at setup
    name: str
    email: str
    password: str


# ── Helpers ──────────────────────────────────────────────────────────────────

async def _upload_parts(request: Request, session: AsyncSession) -> AsyncIterator[store.UploadPart]:
    """Stream multipart fields to the scan store without buffering the body.

    The checks' reads through the request *session* end before the body is read
    (end_before_waiting), so nothing is held while the client sends. A request that is not
    multipart yields nothing, which the store reports as no file."""
    await end_before_waiting(session, "an upload is read")
    content_type, params = parse_options_header(request.headers.get("content-type", ""))
    boundary = params.get(b"boundary")
    if content_type != b"multipart/form-data" or not boundary:
        return
    events: deque[tuple[str, Any]] = deque()
    headers: dict[bytes, bytes] = {}
    field, value = bytearray(), bytearray()

    def on_header_end() -> None:
        headers[bytes(field).lower()] = bytes(value)
        field.clear()
        value.clear()

    def on_part_data(data: bytes, start: int, end: int) -> None:
        if end > start:
            events.append(("data", bytes(data[start:end])))

    parser = MultipartParser(boundary, {
        "on_part_begin": headers.clear,
        "on_header_field": lambda data, start, end: field.extend(data[start:end]),
        "on_header_value": lambda data, start, end: value.extend(data[start:end]),
        "on_header_end": on_header_end,
        "on_headers_finished": lambda: events.append(("part", dict(headers))),
        "on_part_data": on_part_data,
        "on_part_end": lambda: events.append(("end", None)),
    })
    stream = request.stream()

    async def next_event() -> tuple[str, Any] | None:
        while not events:
            try:
                chunk = await anext(stream)
            except StopAsyncIteration:
                return None
            try:
                parser.write(chunk)
            except MultipartParseError as exc:
                raise store.ScanStoreError(422, t("migration.err_upload_unreadable")) from exc
        return events.popleft()

    async def chunks() -> AsyncIterator[bytes]:
        while (event := await next_event()) is not None and event[0] != "end":
            if event[0] == "data":
                yield event[1]

    while (event := await next_event()) is not None:
        if event[0] != "part":
            continue
        disposition = parse_options_header(event[1].get(b"content-disposition", b""))[1]
        filename = disposition.get(b"filename")
        part = store.UploadPart(disposition.get(b"name", b"").decode("utf-8", "replace"),
                                filename.decode("utf-8", "replace") if filename is not None else None,
                                chunks())
        yield part
        async for _ in part.chunks:  # whatever the store left unread
            pass


async def user_owner(ctx: AuthContext = Depends(get_auth_context)) -> AuthContext:
    if not role_has_permission(ctx.company.settings, ctx.role, "manage_company_lifecycle"):
        raise HTTPException(status_code=403, detail=t(OWNER_ONLY))
    return ctx


# Read by the agent compiler as require_permission's guard is, so a role without the
# permission never sees these tools.
user_owner.required_permission = "manage_company_lifecycle"


async def ensure_not_bootstrapped(session: AsyncSession) -> None:
    if await session.scalar(select(User.id).limit(1)) is not None:
        raise HTTPException(status_code=409, detail=t(BOOTSTRAPPED))


def _company_name(value: str, errors: list) -> str:
    name = value.strip()
    if (error := migrations.company_name_error(name)) is not None:
        errors.append(field_refusal("company_name", error))
    return name


def _company_timezone(value: str, errors: list) -> str:
    """The moved-in company's timezone, checked as the company settings check it."""
    try:
        return business_timezone(value).key
    except InvalidTimezoneError as exc:
        errors.append(field_refusal("timezone", exc.detail))
        return ""


_EMAIL_MAX = 320  # users.email is String(320)


def owner_account(name: str, email: str, password: str, errors: list) -> tuple[str, str]:
    """Check the first owner's name, email and password, recording each problem in
    ``errors`` (field_refusal); returns the trimmed name and email."""
    name, email = name.strip(), email.strip()
    if not name:
        errors.append(field_refusal("name", t("migration.err_owner_name_empty")))
    elif "\x00" in name:
        errors.append(field_refusal("name", t("migration.err_owner_name_bad_character")))
    if "@" not in email or "\x00" in email or len(email) > _EMAIL_MAX:
        errors.append(field_refusal("email", t("migration.err_owner_email_invalid")))
    try:
        validate_password(password)
    except ValueError:
        errors.append(field_refusal("password", t("auth.err_password_must_at_least_min_password",
                                                   min_password_length=MIN_PASSWORD_LENGTH)))
    return name, email


async def _prepare(scan: store.ScanSession):
    return await asyncio.to_thread(migrations.prepare_start, scan)


async def _save_decisions(owner: store.ScanOwner, payload: DecisionsIn) -> dict:
    scan = store.load_scan(payload.scan_token, owner=owner)
    scan, decisions = await asyncio.to_thread(migrations.decide, scan, payload.model_dump(exclude={"scan_token"}))
    saved = await asyncio.to_thread(store.save_decisions, scan, decisions)
    return {"scan": migrations.scan_view(saved)}


async def _turn_on_modules(plan: migrations.StartPlan) -> bool:
    """Turn on, in the installation's configuration, the bundled modules the migration
    needs, before anything is created. Returns whether a restart must load them."""
    try:
        return await asyncio.to_thread(requirements.prepare, plan.requirements)
    except OSError:
        logger.exception("Could not turn on the modules a migration needs")
        raise HTTPException(status_code=503, detail=t(MODULES_NOT_SAVED)) from None


async def _stage(session: AsyncSession, *, user: User, company_name: str, timezone: str,
                 scan: store.ScanSession, plan: migrations.StartPlan, awaiting: bool) -> MigrationRun:
    """Start, phase one: the staged company and a preparing run holding the scan's claim.
    The caller holds the claim lock and commits."""
    company = await provision_migration_company(session, owner=user, company_name=company_name,
                                                settings={**migrations.staged_settings(plan.modules),
                                                          "timezone": timezone})
    return await migrations.create_run(session, company=company, user=user, scan=scan, decisions=plan.decisions,
                                       modules=plan.modules, awaiting=awaiting)


@asynccontextmanager
async def _start_errors(session: AsyncSession) -> AsyncIterator[None]:
    """Roll back a failed start step; an unexpected failure is logged and shown plainly."""
    try:
        yield
    except HTTPException:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        logger.exception("Migration start failed")
        raise HTTPException(status_code=500, detail=t("migration.err_start_failed")) from None


async def _claim(session: AsyncSession, run_id: uuid.UUID, user_id: uuid.UUID, scan_token: str, *,
                 awaiting: bool) -> None:
    """Start, phase two, after phase one committed: move the source into the run and start
    it, or, while it waits for its modules, restart Celerp to load them (or, with nothing to
    restart it, mark the run for the owner to restart it by hand); startup then starts the
    same run. Only the call that started the run schedules the runner. The
    request acts for the run's company, so a creator who no longer controls it is refused."""
    async with _start_errors(session):
        await migrations.get_owned_migration_run(session, run_id, user_id)
        started = await migrations.claim_source(session, run_id, token=scan_token, start=not awaiting)
    if started:
        migrations.schedule_run(run_id)
    elif awaiting and not requirements.schedule_restart():
        await migrations.mark_restart_by_hand(session, run_id)


async def _owned_run(session: AsyncSession, run_id: uuid.UUID, ctx: AuthContext) -> MigrationRun:
    return await migrations.get_owned_migration_run(session, run_id, ctx.user.id)


# ── Sources ──────────────────────────────────────────────────────────────────

@router.get("/sources", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": "the systems any company can move its data in from"}, summary="List the systems the company can move its data in from, such as Xero, QuickBooks or a spreadsheet.")
async def sources() -> list[dict]:
    return [{
        "key": a.key, "display_name": a.display_name, "accepts": a.accepts, "fetched": store.is_fetched(a.key),
        "artifacts": [{"key": s.key, "label": s.label, "extensions": list(s.extensions), "max_bytes": s.max_bytes}
                      for s in a.artifact_specs],
    } for a in list_adapters()]


def _scan_result(result: store.ScanSession) -> dict:
    """An upload's answer: the scan to review."""
    return {"scan_token": result.token, "scan": migrations.scan_view(result)}


# ── Bootstrap (no user exists yet) ───────────────────────────────────────────

@router.post("/bootstrap/scan", openapi_extra=agent_excluded("session"))
@limiter.limit("5/minute")
async def bootstrap_scan(request: Request, session: AsyncSession = Depends(get_session),
                         x_setup_code: str | None = Header(None)) -> dict:
    await ensure_not_bootstrapped(session)
    bootstrap.verify_setup_code(x_setup_code)
    return _scan_result(await store.create_scan(_upload_parts(request, session), owner=BOOTSTRAP))


@router.post("/bootstrap/scan/read", openapi_extra=agent_excluded("session"))
async def bootstrap_scan_read(payload: ScanTokenIn, session: AsyncSession = Depends(get_session)) -> dict:
    await ensure_not_bootstrapped(session)
    return {"scan": migrations.scan_view(store.load_scan(payload.scan_token, owner=BOOTSTRAP))}


@router.post("/bootstrap/decisions", openapi_extra=agent_excluded("session"))
async def bootstrap_decisions(payload: DecisionsIn, session: AsyncSession = Depends(get_session)) -> dict:
    await ensure_not_bootstrapped(session)
    return await _save_decisions(BOOTSTRAP, payload)


@router.post("/bootstrap/start", status_code=201, openapi_extra=agent_excluded("session"))
async def bootstrap_start(payload: BootstrapStartIn, session: AsyncSession = Depends(get_session),
                          x_setup_code: str | None = Header(None)) -> dict:
    """Create the first owner, the staged company and a preparing run in one commit, then
    start it (``_claim``).

    The bootstrap lock serializes racing starts; the loser re-checks and is refused. If the
    response is lost after the commit, the owner signs in and is taken back to the run.
    The setup code is consumed only after the commit."""
    from celerp.credentials import issue_token_pair
    required = False
    async with _start_errors(session):
        await ensure_not_bootstrapped(session)
        required = bootstrap.verify_setup_code(x_setup_code)
        await bootstrap.lock_bootstrap(session)
        await ensure_not_bootstrapped(session)
        scan = store.load_scan(payload.scan_token, owner=BOOTSTRAP)
        plan = await _prepare(scan)
        errors: list[dict] = []
        company_name = _company_name(payload.company_name, errors)
        timezone = _company_timezone(payload.timezone, errors)
        name, email = owner_account(payload.name, payload.email, payload.password, errors)
        if errors:
            raise HTTPException(status_code=422, detail={"errors": errors})
        awaiting = await _turn_on_modules(plan)
        user = await create_install_owner(session, name=name, email=email, password=payload.password)
        run = await _stage(session, user=user, company_name=company_name, timezone=timezone, scan=scan, plan=plan,
                           awaiting=awaiting)
        run_id = run.id
        # The first owner has no other company, so they are signed in to the staged one;
        # its token reaches the migration routes only. Issuing the tokens commits.
        tokens = await issue_token_pair(session, user=user, company_id=run.company_id, expected_snonce=None)
    if required:
        try:
            await asyncio.to_thread(bootstrap.clear_setup_code)
        except Exception:
            logger.warning("Setup-code cleanup failed after bootstrap migration start", exc_info=True)
    await _claim(session, run_id, user.id, payload.scan_token, awaiting=awaiting)
    return {**tokens, "run_id": str(run_id), "preparing": awaiting}


# ── Company owner ────────────────────────────────────────────────────────────

@router.post("/scan", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company"}, summary="Scan uploaded export files from another system to see what they hold before moving anything.")
async def scan(request: Request, ctx: AuthContext = Depends(user_owner),
               session: AsyncSession = Depends(get_session)) -> dict:
    return _scan_result(await store.create_scan(_upload_parts(request, session), owner=_owner(ctx)))


def _owner(ctx: AuthContext) -> store.ScanOwner:
    """The owner of a scan or Xero read started here: the caller in this company."""
    return store.company_owner(ctx.user.id, ctx.company_id)


def _user_scan_owner(scan_token: str, ctx: AuthContext) -> store.ScanOwner:
    """The caller's own scan: its upload or Xero read in this company, or one file of its
    Move several companies upload. Anyone else's, or another company's, reads as expired."""
    owner = store.scan_owner(scan_token)
    if owner not in (_owner(ctx), (store.SEVERAL, ctx.user.id)):
        raise store.ScanStoreError(410, t(store.EXPIRED))
    return owner


@router.post("/scan/read", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company"}, summary="Read the result of a scan of export files, or the migration already started from it.")
async def scan_read(payload: ScanTokenIn, ctx: AuthContext = Depends(user_owner),
                    session: AsyncSession = Depends(get_session)) -> dict:
    """The scan's view, or ``{"run_id"}`` of the run the caller already started from it,
    so a wizard whose start response was lost returns to that run."""
    run_id = await migrations.started_run_id(session, store.scan_claim(payload.scan_token), ctx.user.id)
    if run_id is not None:
        return {"run_id": str(run_id)}
    owner = _user_scan_owner(payload.scan_token, ctx)
    return {"scan": migrations.scan_view(store.load_scan(payload.scan_token, owner=owner))}


@router.post("/scan/decisions", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company"}, summary="Save the choices made on a scan, such as which files to include and how to treat duplicates.")
async def scan_decisions(payload: DecisionsIn, ctx: AuthContext = Depends(user_owner)) -> dict:
    return await _save_decisions(_user_scan_owner(payload.scan_token, ctx), payload)


@router.post("/start-from-scan", status_code=201, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company"}, summary="Start moving the company's data in from a scanned set of export files.")
async def start_from_scan(payload: StartFromScanIn, response: Response, ctx: AuthContext = Depends(user_owner),
                          session: AsyncSession = Depends(get_session)) -> dict:
    """Start a migration from a scan, 201. A repeated start from the same scan answers 200
    with the run it already created, finishing that start if it died part way."""
    async with _start_errors(session):
        run = await migrations.lock_scan_claim(session, store.scan_claim(payload.scan_token))
        if run is None:
            scan = store.load_scan(payload.scan_token, owner=_user_scan_owner(payload.scan_token, ctx))
            plan = await _prepare(scan)
            errors: list[dict] = []
            company_name = _company_name(payload.company_name, errors)
            timezone = _company_timezone(payload.timezone, errors)
            if errors:
                raise HTTPException(status_code=422, detail={"errors": errors})
            awaiting = await _turn_on_modules(plan)
            run = await _stage(session, user=ctx.user, company_name=company_name, timezone=timezone, scan=scan,
                               plan=plan, awaiting=awaiting)
        elif run.created_by_user_id == ctx.user.id:
            response.status_code = 200
            awaiting = bool(run.source_summary.get("awaiting_modules"))
        else:
            raise migrations.MigrationError(409, t(migrations.SCAN_ALREADY_STARTED))
        run_id = run.id
        await session.commit()
    await _claim(session, run_id, ctx.user.id, payload.scan_token, awaiting=awaiting)
    return {"run_id": str(run_id), "preparing": awaiting}


# ── A login with no company left ─────────────────────────────────────────────
# After its last company was reset, a login moves its books in from another system. The
# upload and the start each check its email and password; the steps between them hold
# only the scan token, as in bootstrap. The migration's staged company becomes its company.

START_COMPANY = "start_company"
_basic = HTTPBasic(auto_error=False)


def _start_company_owner(scan_token: str) -> store.ScanOwner:
    owner = store.scan_owner(scan_token)
    if owner[0] != START_COMPANY:
        raise store.ScanStoreError(410, t(store.EXPIRED))
    return owner


@router.post("/start-company/scan", openapi_extra=agent_excluded("no_company"))
@limiter.limit("5/minute")
async def start_company_scan(request: Request, credentials: HTTPBasicCredentials | None = Depends(_basic),
                             session: AsyncSession = Depends(get_session)) -> dict:
    if credentials is None:
        raise HTTPException(status_code=401, detail=t("auth.invalid_credentials"))
    user_id = (await companyless_login(session, credentials.username, credentials.password,
                                       request_caller(request))).id
    await session.rollback()  # nothing is held while the upload streams in
    return _scan_result(await store.create_scan(_upload_parts(request, session), owner=(START_COMPANY, user_id)))


@router.post("/start-company/scan/read", openapi_extra=agent_excluded("no_company"))
async def start_company_scan_read(payload: ScanTokenIn) -> dict:
    owner = _start_company_owner(payload.scan_token)
    return {"scan": migrations.scan_view(store.load_scan(payload.scan_token, owner=owner))}


@router.post("/start-company/decisions", openapi_extra=agent_excluded("no_company"))
async def start_company_decisions(payload: DecisionsIn) -> dict:
    return await _save_decisions(_start_company_owner(payload.scan_token), payload)


@router.post("/start-company/start", status_code=201, openapi_extra=agent_excluded("no_company"))
@limiter.limit("5/minute")
async def start_company_start(request: Request, payload: StartCompanyStartIn,
                              session: AsyncSession = Depends(get_session)) -> dict:
    """Start a migration as the company of a login that has none left, then sign it in to
    that company. The login is held until the commit, so of two starts one creates the
    company and the other is told the login already has one; a start whose answer was
    lost is the same, and signing in lands on the company being moved in."""
    from celerp.credentials import issue_token_pair
    async with _start_errors(session):
        # The scan's claim first, as every start from a scan takes it: before the login's row.
        started = await migrations.lock_scan_claim(session, store.scan_claim(payload.scan_token))
        user = await companyless_login(session, payload.email, payload.password, request_caller(request))
        await hold_direct_slot(session)
        if not await hold_companyless_login(session, user.id):
            raise HTTPException(status_code=409, detail=t(HAS_COMPANY))
        if started is not None:
            raise migrations.MigrationError(409, t(migrations.SCAN_ALREADY_STARTED))
        scan = store.load_scan(payload.scan_token, owner=(START_COMPANY, user.id))
        plan = await _prepare(scan)
        errors: list[dict] = []
        company_name = _company_name(payload.company_name, errors)
        timezone = _company_timezone(payload.timezone, errors)
        if errors:
            raise HTTPException(status_code=422, detail={"errors": errors})
        awaiting = await _turn_on_modules(plan)
        run = await _stage(session, user=user, company_name=company_name, timezone=timezone, scan=scan, plan=plan,
                           awaiting=awaiting)
        run_id = run.id
        tokens = await issue_token_pair(session, user=user, company_id=run.company_id, expected_snonce=None)
    await _claim(session, run_id, user.id, payload.scan_token, awaiting=awaiting)
    return {**tokens, "run_id": str(run_id), "preparing": awaiting}


# ── Runs ─────────────────────────────────────────────────────────────────────

async def _run_view(session: AsyncSession, run_id: uuid.UUID, ctx: AuthContext) -> dict:
    run = await _owned_run(session, run_id, ctx)
    await migrations.mark_stale_runs_interrupted(session, run.company_id)
    await session.refresh(run)
    return await migrations.run_view(session, run)


# ── Export requests: a client sends their export files ───────────────────────

class ExportRequestIn(BaseModel):
    operation_id: uuid.UUID
    firm_name: str
    client_name: str
    recipient: str
    reply_to: str
    source: str


@router.get("/export-requests", openapi_extra={"x-celerp-agent": True}, summary="List the export requests sent to clients and whether they uploaded their file.")
async def export_requests(ctx: AuthContext = Depends(user_owner)) -> dict:
    return {"items": await sender.as_http(export_requests_service.list_requests())}


@router.post("/export-requests", status_code=201, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company"}, summary="Email a client how to export their books file from their old system, with a link to upload it.")
async def send_export_request(payload: ExportRequestIn, ctx: AuthContext = Depends(user_owner)) -> dict:
    """Email a client how to export a source's one file; the file they upload is scanned here."""
    return await sender.as_http(export_requests_service.send_request(**payload.model_dump()))


@router.post("/export-requests/{request_id}/add", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company"}, summary="Scan the file a client uploaded for an export request.")
async def add_export_files(request_id: uuid.UUID, ctx: AuthContext = Depends(user_owner)) -> dict:
    """The client's file, read and scanned as if it had been chosen on the page."""
    return _scan_result(await sender.as_http(export_requests_service.add_files(
        request_id, owner=_owner(ctx))))


@router.post("/export-requests/{request_id}/revoke", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company"}, summary="Cancel an export request so its upload link stops working.")
async def revoke_export_request(request_id: uuid.UUID, ctx: AuthContext = Depends(user_owner)) -> dict:
    return await sender.as_http(export_requests_service.revoke(request_id))


# ── Move requests: Celerp's team moves a client ──────────────────────────────

class MoveRequestIn(BaseModel):
    operation_id: uuid.UUID
    firm_name: str
    client_name: str
    reply_to: str
    scan_token: str = ""


@router.get("/move-requests", openapi_extra={"x-celerp-agent": True}, summary="List the requests sent to the Celerp team to move a client's data, with their status.")
async def move_requests(ctx: AuthContext = Depends(user_owner)) -> dict:
    return {"items": await sender.as_http(move_requests_service.list_requests())}


@router.post("/move-requests", status_code=201, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company"}, summary="Ask the Celerp team to move a client's data in from the file scanned on the upload page.")
async def send_move_request(payload: MoveRequestIn, ctx: AuthContext = Depends(user_owner)) -> dict:
    """Send the open scan's file to Celerp's team, who move the client and send back a company copy."""
    return await sender.as_http(move_requests_service.send(**payload.model_dump(), owner=_owner(ctx)))


@router.post("/move-requests/{request_id}/withdraw", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company"}, summary="Withdraw a request sent to the Celerp team to move a client's data.")
async def withdraw_move_request(request_id: uuid.UUID, ctx: AuthContext = Depends(user_owner)) -> dict:
    return await sender.as_http(move_requests_service.withdraw(request_id))


# ── Move several companies ───────────────────────────────────────────────────

@router.get("/several", openapi_extra={"x-celerp-agent": True}, summary="List the uploaded files that are each being moved in as their own company.")
async def several(ctx: AuthContext = Depends(user_owner), session: AsyncSession = Depends(get_session)) -> dict:
    return {"items": await batches.items(session, ctx.user.id)}


@router.post("/several", status_code=201, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company"}, summary="Upload several export files, each to be moved in as its own company.")
async def upload_several(request: Request, ctx: AuthContext = Depends(user_owner),
                         session: AsyncSession = Depends(get_session)) -> dict:
    """Keep each file of the upload as its own company to move, then list them all."""
    await batches.add(session, ctx.user.id, _upload_parts(request, session))
    return {"items": await batches.items(session, ctx.user.id)}


@router.post("/several/{file_id}/open", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company"}, summary="Open one uploaded file of a multi-company upload to start its migration.")
async def open_several(file_id: uuid.UUID, ctx: AuthContext = Depends(user_owner),
                       session: AsyncSession = Depends(get_session)) -> dict:
    return await batches.open_file(session, ctx.user.id, file_id)


@router.delete("/several/{file_id}", status_code=204, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company"}, summary="Remove one file from a multi-company upload.")
async def remove_several(file_id: uuid.UUID, ctx: AuthContext = Depends(user_owner),
                         session: AsyncSession = Depends(get_session)) -> Response:
    await batches.remove(session, ctx.user.id, file_id)
    return Response(status_code=204)


@router.delete("/templates/{source_system}", status_code=204, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company", "x-celerp-agent-any-role": "the posting accounts the caller's own migrations saved"}, summary="Forget the posting accounts saved from earlier migrations out of one source system.")
async def forget_template(source_system: str, ctx: AuthContext = Depends(get_auth_context),
                          session: AsyncSession = Depends(get_session)) -> Response:
    """Forget the posting accounts this person's migrations from ``source_system`` saved."""
    if get_adapter(source_system) is None:
        raise HTTPException(status_code=404, detail=t("migration.err_unknown_source"))
    await migration_templates.forget(session, ctx.user.id, source_system)
    return Response(status_code=204)


@router.get("/open", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": OWN_RUNS, "x-celerp-agent-result-permissions": ["manage_company_lifecycle"]}, summary="List the user's migrations that are still in progress.")
async def get_open_runs(ctx: AuthContext = Depends(get_auth_context),
                        session: AsyncSession = Depends(get_session)) -> dict:
    """This person's moves still in progress, so any page can lead back to them."""
    return {"items": await migrations.open_runs(session, ctx.user.id)}


@router.get("/staged", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": OWN_RUNS, "x-celerp-agent-result-permissions": ["manage_company_lifecycle"]}, summary="Show the latest migration of the staged company this session is working on.")
async def get_staged_run(ctx: AuthContext = Depends(get_auth_context),
                         session: AsyncSession = Depends(get_session)) -> dict:
    """The latest run of the staged company this session is scoped to: where the session belongs."""
    run_id = None
    if ctx.company.is_migration_staged:
        run_id = await session.scalar(select(MigrationRun.id).where(MigrationRun.company_id == ctx.company_id)
                                      .order_by(MigrationRun.created_at.desc()).limit(1))
    if run_id is None:
        raise migrations.MigrationError(404, t(migrations.NOT_FOUND))
    return await _run_view(session, run_id, ctx)


@router.get("/{run_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": OWN_RUNS, "x-celerp-agent-result-permissions": ["manage_company_lifecycle"]}, summary="Read one migration with its status, progress and what it found.")
async def get_run(run_id: uuid.UUID, ctx: AuthContext = Depends(get_auth_context),
                  session: AsyncSession = Depends(get_session)) -> dict:
    return await _run_view(session, run_id, ctx)


@router.get("/{run_id}/reconciliation", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": OWN_RUNS, "x-celerp-agent-result-permissions": ["manage_company_lifecycle"]}, summary="Compare a migration's totals with the source system's figures to show what matches and what differs.")
async def get_reconciliation(run_id: uuid.UUID, ctx: AuthContext = Depends(get_auth_context),
                             session: AsyncSession = Depends(get_session)) -> dict:
    run = await _owned_run(session, run_id, ctx)
    if not run.reconciliation:
        raise HTTPException(status_code=409, detail=t("migration.err_not_verified"))
    return run.reconciliation


@router.get("/{run_id}/reconciliation/pack", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": OWN_RUNS, "x-celerp-agent-result-permissions": ["manage_company_lifecycle"], "x-celerp-agent-download": "/migrations/{run_id}/pack"}, summary="Download the reconciliation pack of a migration as a file.")
async def get_reconciliation_pack(run_id: uuid.UUID, ctx: AuthContext = Depends(get_auth_context),
                                  session: AsyncSession = Depends(get_session)) -> Response:
    run = await _owned_run(session, run_id, ctx)
    if not run.reconciliation:
        raise HTTPException(status_code=409, detail=t("migration.err_not_verified"))
    try:
        body = migrations.reconciliation_pack_csv(run)
    except Exception:
        logger.exception("Reconciliation pack for migration %s failed", run.id)
        raise HTTPException(status_code=500, detail=t("migration.err_pack_failed")) from None
    return Response(body, media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="reconciliation-{run.id}.csv"'})


@router.post("/{run_id}/start", status_code=202, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company", "x-celerp-agent-any-role": OWN_RUNS, "x-celerp-agent-result-permissions": ["manage_company_lifecycle"]}, summary="Start a migration that is ready to run.")
async def start_run(run_id: uuid.UUID, ctx: AuthContext = Depends(get_auth_context),
                    session: AsyncSession = Depends(get_session)) -> dict:
    run = await _owned_run(session, run_id, ctx)
    try:
        await migrations.request_start(session, run)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    migrations.schedule_run(run.id)
    return await migrations.run_view(session, run)


@router.post("/{run_id}/cancel", status_code=202, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company", "x-celerp-agent-any-role": OWN_RUNS, "x-celerp-agent-result-permissions": ["manage_company_lifecycle"]}, summary="Cancel a migration that is running.")
async def cancel_run(run_id: uuid.UUID, ctx: AuthContext = Depends(get_auth_context),
                     session: AsyncSession = Depends(get_session)) -> dict:
    run = await _owned_run(session, run_id, ctx)
    try:
        await migrations.request_cancel(session, run)
    except BaseException:
        await session.rollback()
        raise
    return await migrations.run_view(session, run)


@router.get("/{run_id}/posting-accounts", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": OWN_RUNS, "x-celerp-agent-result-permissions": ["manage_company_lifecycle"]}, summary="List the posting accounts a migration will set when it finishes and the choices for each.")
async def get_posting_accounts(run_id: uuid.UUID, ctx: AuthContext = Depends(get_auth_context),
                               session: AsyncSession = Depends(get_session)) -> dict:
    """The posting accounts finishing this migration will set, and the choices for each."""
    run = await _owned_run(session, run_id, ctx)
    previous = await migration_templates.answers(session, run.created_by_user_id, run.source_system)
    return {"roles": await posting_readiness.readiness(session, run.company_id, previous) or []}


@router.post("/{run_id}/finalize", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company", "x-celerp-agent-any-role": OWN_RUNS, "x-celerp-agent-result-permissions": ["manage_company_lifecycle"]}, summary="Finish a migration and make its data the company's live records.")
async def finalize_run(run_id: uuid.UUID, body: FinalizeIn | None = None,
                       ctx: AuthContext = Depends(get_auth_context),
                       session: AsyncSession = Depends(get_session)) -> dict:
    run = await _owned_run(session, run_id, ctx)
    try:
        await migrations.finalize(
            session, run, body.model_dump(exclude={"reviewed_differences"}) if body else None,
            reviewed_by=ctx.user if body and body.reviewed_differences else None,
        )
    except BaseException:
        await session.rollback()
        raise
    return await migrations.run_view(session, run)


@router.post("/{run_id}/discard", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company", "x-celerp-agent-any-role": OWN_RUNS, "x-celerp-agent-result-permissions": ["manage_company_lifecycle"]}, summary="Discard a migration and everything it brought in.")
async def discard_run(run_id: uuid.UUID, ctx: AuthContext = Depends(get_auth_context),
                      session: AsyncSession = Depends(get_session)) -> dict:
    run = await _owned_run(session, run_id, ctx)
    try:
        redirect = await migrations.discard(session, run)
    except BaseException:
        await session.rollback()
        raise
    return {"redirect": redirect}


# ── Xero attachments ─────────────────────────────────────────────────────────

@router.get("/{run_id}/xero-attachments", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": OWN_RUNS, "x-celerp-agent-result-permissions": ["manage_company_lifecycle"]}, summary="Show the progress of fetching the files attached to documents in Xero for a migration.")
async def get_xero_attachments(run_id: uuid.UUID, ctx: AuthContext = Depends(get_auth_context),
                               session: AsyncSession = Depends(get_session)) -> dict:
    """The fetch of the files attached to this Xero migration's documents in Xero."""
    return await xero_attachments.view(session, await _owned_run(session, run_id, ctx))


@router.post("/{run_id}/xero-attachments", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company", "x-celerp-agent-any-role": OWN_RUNS, "x-celerp-agent-result-permissions": ["manage_company_lifecycle"]}, summary="Start fetching the files attached to documents in Xero for a migration.")
async def start_xero_attachments(run_id: uuid.UUID, ctx: AuthContext = Depends(get_auth_context),
                                 session: AsyncSession = Depends(get_session)) -> dict:
    """Start fetching them, or return the fetch under way with its Xero sign-in link."""
    run = await _owned_run(session, run_id, ctx)
    try:
        return await sender.as_http(xero_attachments.start(session, run, ctx.user.id))
    except BaseException:
        await session.rollback()
        raise


@router.post("/{run_id}/xero-attachments/confirm", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company", "x-celerp-agent-any-role": OWN_RUNS, "x-celerp-agent-result-permissions": ["manage_company_lifecycle"]}, summary="Confirm which Xero organisation to fetch the attached files from.")
async def confirm_xero_attachments(run_id: uuid.UUID, body: XeroFetchActionIn,
                                   ctx: AuthContext = Depends(get_auth_context),
                                   session: AsyncSession = Depends(get_session)) -> dict:
    """Fetch from the organisation the Xero sign-in chose, as the owner saw it."""
    return await xero_attachments.confirm(session, await _owned_run(session, run_id, ctx), body.operation_id)


@router.post("/{run_id}/xero-attachments/stop", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company", "x-celerp-agent-any-role": OWN_RUNS, "x-celerp-agent-result-permissions": ["manage_company_lifecycle"]}, summary="Stop fetching files from Xero for a migration, keeping the files already attached.")
async def stop_xero_attachments(run_id: uuid.UUID, body: XeroFetchActionIn, ctx: AuthContext = Depends(get_auth_context),
                                session: AsyncSession = Depends(get_session)) -> dict:
    """End the fetch and close its Xero access; files already attached stay."""
    return await xero_attachments.stop(session, await _owned_run(session, run_id, ctx), body.operation_id)


# ── Xero snapshot ────────────────────────────────────────────────────────────
# Xero is read by signing in, not from a file: the owner of a company, or a login with no
# company left, starts a fetch that reads the books into a scan. Bootstrap and several
# mode offer none: no user exists yet to own it, and several mode moves one file per client.

_XERO_SNAPSHOT_AGENT = {"x-celerp-agent": True, "x-celerp-agent-check": "/setup/new-company"}


async def _start_snapshot(session: AsyncSession, owner: store.ScanOwner, company_id: uuid.UUID | None) -> dict:
    try:
        return await sender.as_http(xero_attachments.start_snapshot(session, owner, company_id))
    except BaseException:
        await session.rollback()
        raise


@router.post("/xero-snapshot", openapi_extra=_XERO_SNAPSHOT_AGENT, summary="Start reading the books from Xero by signing in, or show the read already under way.")
async def start_xero_snapshot(ctx: AuthContext = Depends(user_owner), session: AsyncSession = Depends(get_session)) -> dict:
    """Start the read with its Xero sign-in link, or return the read already open."""
    return await _start_snapshot(session, _owner(ctx), ctx.company_id)


@router.get("/xero-snapshot/{fetch_id}", openapi_extra=_XERO_SNAPSHOT_AGENT, summary="Show the progress of reading the books from Xero.")
async def get_xero_snapshot(fetch_id: uuid.UUID, ctx: AuthContext = Depends(user_owner),
                            session: AsyncSession = Depends(get_session)) -> dict:
    return await xero_attachments.snapshot_view(session, fetch_id, _owner(ctx), ctx.company_id)


@router.post("/xero-snapshot/{fetch_id}/confirm", openapi_extra=_XERO_SNAPSHOT_AGENT, summary="Confirm which Xero organisation to read the books from.")
async def confirm_xero_snapshot(fetch_id: uuid.UUID, body: XeroFetchActionIn, ctx: AuthContext = Depends(user_owner),
                                session: AsyncSession = Depends(get_session)) -> dict:
    return await xero_attachments.confirm_snapshot(session, fetch_id, _owner(ctx), ctx.company_id, body.operation_id)


@router.post("/xero-snapshot/{fetch_id}/stop", openapi_extra=_XERO_SNAPSHOT_AGENT, summary="Stop reading the books from Xero and delete what was read.")
async def stop_xero_snapshot(fetch_id: uuid.UUID, body: XeroFetchActionIn, ctx: AuthContext = Depends(user_owner),
                             session: AsyncSession = Depends(get_session)) -> dict:
    return await xero_attachments.stop_snapshot(session, fetch_id, _owner(ctx), ctx.company_id, body.operation_id)


async def _companyless_owner(request: Request, credentials: HTTPBasicCredentials | None,
                             session: AsyncSession) -> store.ScanOwner:
    if credentials is None:
        raise HTTPException(status_code=401, detail=t("auth.invalid_credentials"))
    user = await companyless_login(session, credentials.username, credentials.password, request_caller(request))
    return (START_COMPANY, user.id)


@router.post("/start-company/xero-snapshot", openapi_extra=agent_excluded("no_company"))
async def start_company_xero_snapshot(request: Request, credentials: HTTPBasicCredentials | None = Depends(_basic),
                                      session: AsyncSession = Depends(get_session)) -> dict:
    return await _start_snapshot(session, await _companyless_owner(request, credentials, session), None)


@router.get("/start-company/xero-snapshot/{fetch_id}", openapi_extra=agent_excluded("no_company"))
async def get_start_company_xero_snapshot(fetch_id: uuid.UUID, request: Request,
                                          credentials: HTTPBasicCredentials | None = Depends(_basic),
                                          session: AsyncSession = Depends(get_session)) -> dict:
    owner = await _companyless_owner(request, credentials, session)
    return await xero_attachments.snapshot_view(session, fetch_id, owner, None)


@router.post("/start-company/xero-snapshot/{fetch_id}/confirm", openapi_extra=agent_excluded("no_company"))
async def confirm_start_company_xero_snapshot(fetch_id: uuid.UUID, body: XeroFetchActionIn, request: Request,
                                              credentials: HTTPBasicCredentials | None = Depends(_basic),
                                              session: AsyncSession = Depends(get_session)) -> dict:
    owner = await _companyless_owner(request, credentials, session)
    return await xero_attachments.confirm_snapshot(session, fetch_id, owner, None, body.operation_id)


@router.post("/start-company/xero-snapshot/{fetch_id}/stop", openapi_extra=agent_excluded("no_company"))
async def stop_start_company_xero_snapshot(fetch_id: uuid.UUID, body: XeroFetchActionIn, request: Request,
                                           credentials: HTTPBasicCredentials | None = Depends(_basic),
                                           session: AsyncSession = Depends(get_session)) -> dict:
    owner = await _companyless_owner(request, credentials, session)
    return await xero_attachments.stop_snapshot(session, fetch_id, owner, None, body.operation_id)
