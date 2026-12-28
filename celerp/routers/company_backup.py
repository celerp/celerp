# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Company backup routes.

An owner downloads a backup of the company their session is on. Restoring is two
steps: read (upload, check, preview what restoring does) and restore (do what the
preview showed). A signed-in owner restores a backup as an additional company, or opens
the company it was already restored as, and is switched to it; when that company was
deactivated, its owner reactivates it instead of restoring a copy. A fresh
installation with no user yet restores one through the bootstrap routes, which create
the first owner, are gated by the setup code where one is configured, and close once
any user exists. A login left with no company, after its last company was reset,
restores one through the start-company routes: it signs in with its email and password
for a short-lived upload ticket, uploads with the ticket, and gives its password again to
restore.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from celerp.accounting_roles import Refused, refusal_detail
from celerp.db import get_session
from celerp.error_body import error_response
from celerp.models.migration import MigrationRun, MigrationStatus
from celerp.modules import requirements
from celerp.modules.importer import MAX_ARCHIVE_BYTES, ModuleImportError, install_from_zip
from celerp.routers.auth import companyless_login, companyless_ticket, hold_direct_slot, limiter
from celerp.routers.migrations import ensure_not_bootstrapped, owner_account, user_owner
from celerp.services import bootstrap
from celerp.services import company_backup as cb
from celerp.services import company_backup_files as files
from celerp.services import company_handoff_sender as sender
from celerp.services.attachments import form_fields, upload_body, uploaded_form
from celerp.services.auth import AuthContext, request_caller
from ui.i18n import t
from celerp.agent_markers import agent_excluded

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/company-backups", tags=["company-backups"])

_BOOTSTRAP = "bootstrap"
_START_COMPANY = "start_company"


def _error(request: Request, exc: cb.BackupError, stage: Path | None = None, **extra) -> Response:
    """The refusal, with any *extra* fields. Unless the owner can put it right and go on,
    the upload is deleted."""
    if stage is not None and exc.code is None:
        files.discard_stage(stage)
    fields: dict = dict(extra)
    if exc.code is not None:
        fields["code"] = exc.code
    if exc.upload_token is not None:
        fields["upload_token"] = exc.upload_token
    if isinstance(exc, cb.FilesMissing):
        fields["missing_files"] = exc.files
    if isinstance(exc, cb.StalePreview):
        fields["plan"] = exc.plan.public()
    if isinstance(exc, cb.ModulesRequired):
        fields["modules"] = exc.modules.public()
    return error_response(request, exc.status_code, exc.detail, **fields)


# ── Download ─────────────────────────────────────────────────────────────────

async def _provenance(session: AsyncSession, ctx: AuthContext, run_id: uuid.UUID) -> dict:
    """Where a backup made at the end of a migration came from."""
    run = await session.get(MigrationRun, run_id)
    if run is None or run.company_id != ctx.company_id or run.created_by_user_id != ctx.user.id:
        raise HTTPException(status_code=404, detail=t("company_backup.err_run_not_found"))
    if run.status != MigrationStatus.COMPLETED:
        raise HTTPException(status_code=409, detail=t("company_backup.err_run_not_ready"))
    return {"prepared_by": run.prepared_by, "source_system": run.source_system}


async def _export(company_id: uuid.UUID, dest: Path, provenance: dict | None, without_files: bool) -> None:
    """Make the backup; one that leaves files out only when the owner accepted that."""
    made = await cb.export_company_snapshot(company_id, dest, provenance=provenance)
    if (missing := made.get("missing_attachments")) and not without_files:
        dest.unlink(missing_ok=True)
        raise cb.FilesMissing(missing)


@router.get("/download", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-download": "/company-backup/download"}, summary="Download a backup file of the current company.")
async def download_backup(request: Request, run_id: uuid.UUID | None = None, without_files: bool = False,
                          ctx: AuthContext = Depends(user_owner),
                          session: AsyncSession = Depends(get_session)):
    """Back up the company the session is on and serve the file, deleted once sent. When
    attached files cannot be read they are listed first, and ``without_files`` makes the
    copy without them."""
    provenance = await _provenance(session, ctx, run_id) if run_id is not None else None
    filename = f"{ctx.company.slug}{cb.EXTENSION}"
    # The backup reads through a transaction of its own: end this one first, so the
    # download holds one connection while the backup is made, not two.
    await session.rollback()
    dest = files.export_path(ctx.company_id)
    try:
        await _export(ctx.company_id, dest, provenance, without_files)
    except cb.BackupError as exc:
        return _error(request, exc)
    return FileResponse(dest, media_type="application/octet-stream", filename=filename,
                        background=BackgroundTask(dest.unlink, missing_ok=True))


class SendCompanyHandoff(BaseModel):
    operation_id: uuid.UUID
    key: str = Field(min_length=43, max_length=43)
    firm_name: str = Field(min_length=1, max_length=160)
    recipient: str = Field(min_length=3, max_length=320)
    reply_to: str = Field(min_length=3, max_length=320)
    note: str = Field(default="", max_length=1500)
    without_files: bool = False


@router.post("/send-handoff", openapi_extra=agent_excluded("secret"))
async def send_handoff(request: Request, payload: SendCompanyHandoff, ctx: AuthContext = Depends(user_owner),
                       session: AsyncSession = Depends(get_session)):
    try:
        secret = sender.decode_key(payload.key)
    except Refused as exc:
        raise HTTPException(status_code=422, detail=refusal_detail(exc)) from None
    await session.rollback()  # snapshot uses its own consistent transaction
    async def export(destination: Path):
        # The copy names its firm, shown as Prepared by before it is opened.
        await _export(ctx.company_id, destination, {"prepared_by": payload.firm_name}, payload.without_files)
    try:
        sent = await sender.as_http(sender.send_company_backup(
            export=export, company_id=ctx.company_id, operation_id=payload.operation_id,
            secret=secret, firm_name=payload.firm_name,
            recipient=payload.recipient, reply_to=payload.reply_to, note=payload.note,
        ))
    except cb.BackupError as exc:
        return _error(request, exc)
    await asyncio.to_thread(files.remember_sender, payload.firm_name, payload.reply_to)
    return sent


@router.get("/sender", openapi_extra={"x-celerp-agent": True}, summary="Show the firm name and reply address used for the last company copy sent.")
async def last_sender(ctx: AuthContext = Depends(user_owner)):
    """The firm name and reply address of the last send, for the next send form."""
    return await asyncio.to_thread(files.last_sender)


@router.get("/handoffs", openapi_extra={"x-celerp-agent": True}, summary="List the copies of this company sent to others, with the link each carries.")
async def company_handoffs(ctx: AuthContext = Depends(user_owner)):
    """This company's copies sent; only its owner sees them, and each link they carry."""
    return {"items": await sender.as_http(sender.company_copies(ctx.company_id))}


@router.post("/handoffs/{copy_id}/revoke", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/saved-copies"}, summary="Stop the link of a company copy sent to someone from working.")
async def revoke_company_handoff(copy_id: uuid.UUID, ctx: AuthContext = Depends(user_owner)):
    """The link stops working at once; Undo restores it for a short time."""
    return await sender.as_http(sender.revoke_copy(ctx.company_id, copy_id))


@router.post("/handoffs/{copy_id}/restore", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/saved-copies"}, summary="Turn the link of a company copy back on shortly after it was stopped.")
async def restore_company_handoff(copy_id: uuid.UUID, ctx: AuthContext = Depends(user_owner)):
    return await sender.as_http(sender.restore_copy(ctx.company_id, copy_id))


class NewCopyLink(BaseModel):
    operation_id: uuid.UUID


@router.post("/handoffs/{copy_id}/new-link", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/saved-copies"}, summary="Replace the link of a company copy sent to someone with a new one, so the old link stops working.")
async def new_company_handoff_link(copy_id: uuid.UUID, payload: NewCopyLink,
                                   ctx: AuthContext = Depends(user_owner)):
    """Replace the link for the same stored copy: the old link stops working, and the
    14 days and three downloads start again."""
    return await sender.as_http(sender.new_link(ctx.company_id, copy_id, payload.operation_id))


# ── Restore ──────────────────────────────────────────────────────────────────

def _stage(owner: str, token: str) -> Path:
    path = files.stage_path(owner, token)
    if path is None:
        raise HTTPException(status_code=409, detail=t("company_backup.upload_expired"))
    return path


def _uploaded(owner: str, token: str) -> Path:
    path = _stage(owner, token)
    if not path.is_file():
        raise HTTPException(status_code=409, detail=t("company_backup.upload_expired"))
    return path


async def _preview(session: AsyncSession, stage: Path, token: str, mode: str, user_id=None,
                   current_company_id=None) -> dict:
    """The staged backup checked, with what restoring it does: for a login the
    plan for restoring it in ``mode``, refused when it was already restored as a company
    they may not open. A backup whose modules are not ready is previewed with what each
    needs; its records are checked once they are."""
    backup = await asyncio.to_thread(cb.read_backup, stage)
    try:
        await cb.check_backup(session, backup)
    except cb.ModulesRequired:
        pass
    replace = None
    if user_id is None:
        plan = cb.plan_bootstrap_restore(backup)
    else:
        plan = await cb.plan_existing_restore(session, backup, mode, user_id, current_company_id)
        if plan.action == cb.REFUSE:
            raise cb.BackupError(409, t(cb.NOT_A_MEMBER))
        replace = await cb.replace_offer(session, backup, plan, user_id)
    return {"upload_token": token, "file_name": files.stage_facts(stage).get("file_name", ""),
            **backup.summary(), **plan.public(), "replace": replace, **_open(stage, plan, mode)}


def _open(stage: Path, plan: cb.RestorePlan, mode: str) -> dict:
    """Once the modules run, the open the owner chose with Enable and open: to do now, as
    the preview they confirmed showed it, or held when anything else changed since."""
    if not plan.modules.ready:
        return {}
    intent = files.take_open(stage)
    if intent is None:
        return {}
    if intent.get("mode") != mode or intent.get("confirmed") != plan.confirmed:
        return {"open_held": True}
    return {"open_now": {"company_name": intent.get("company_name") or ""}}


async def _read(request: Request, owner: str, session: AsyncSession, mode: str | None = _BOOTSTRAP,
                user_id=None, current_company_id=None) -> dict:
    """Stage the request's uploaded backup privately and return its preview with the upload
    token. The form is read only here, after the route checked its caller (uploaded_form);
    ``mode=None`` takes the restore mode the form names."""
    async with uploaded_form(request, session) as form:
        fields = form_fields(form, ReadForm if mode is not None else OwnerReadForm)
        return await _stage_read(form["file"], owner, session, mode or fields.mode, user_id, current_company_id,
                                 fields.handoff_copy_id, fields.handoff_proof)


async def _stage_read(file, owner: str, session: AsyncSession, mode: str, user_id, current_company_id,
                      handoff_copy_id: str | None, handoff_proof: str | None) -> dict:
    await asyncio.to_thread(files.purge_expired_uploads)
    token = secrets.token_hex(16)
    stage = _stage(owner, token)
    try:
        try:
            await asyncio.to_thread(files.stage_upload, file.file, stage, limit=cb.MAX_UPLOAD_BYTES, owner=owner,
                                    mode=mode, file_name=file.filename)
        except files.UploadTooLarge:
            raise cb.BackupError(413, t(cb.TOO_LARGE_UPLOAD)) from None
        preview = await _preview(session, stage, token, mode, user_id, current_company_id)
        if handoff_copy_id or handoff_proof:
            from celerp.services.company_handoff_transfer import (
                HandoffDownloadError, HandoffUnreachable, verify_company_handoff,
            )
            try:
                await verify_company_handoff(
                    handoff_copy_id, handoff_proof, files.stage_facts(stage).get("sha256"))
                files.bind_handoff(stage, handoff_copy_id, handoff_proof)
            except HandoffUnreachable:
                raise cb.BackupError(503, t("company_backup.err_handoff_unchecked")) from None
            except (TypeError, ValueError, HandoffDownloadError):
                raise cb.BackupError(422, t("company_backup.err_handoff_mismatch")) from None
        return preview
    except BaseException as exc:
        # A temporary problem keeps the upload for its next preview; one not yet matched to
        # its handoff, or whose login has no session to ask with, is sent again.
        if (getattr(exc, "code", None) == cb.TRY_AGAIN and mode != _START_COMPANY
                and not (handoff_copy_id or handoff_proof)):
            exc.upload_token = token
        else:
            files.discard_stage(stage)
        raise


async def _staged(request: Request, session: AsyncSession, owner: str, token: str, ctx: AuthContext | None, mode: str):
    """The preview of an upload already staged, checked again."""
    stage = _uploaded(owner, token)
    user_id, company_id = (ctx.user.id, ctx.company_id) if ctx is not None else (None, None)
    try:
        return await _preview(session, stage, token, mode, user_id, company_id)
    except cb.BackupError as exc:
        return _error(request, exc, stage)


async def _prepare(request: Request, owner: str, token: str, consent: list[str], *, open_: OpenIn | None = None,
                   session: AsyncSession | None = None, ctx: AuthContext | None = None,
                   mode: str = "settings") -> JSONResponse:
    """Turn on the modules a staged backup needs, then restart Celerp to load them. Bundled
    modules are turned on; one from outside Celerp only when the owner named it. With
    ``open_`` (Enable and open) the owner confirms the preview as shown, and the backup is
    opened under the name they chose once the modules run."""
    stage = _uploaded(owner, token)
    try:
        backup = await asyncio.to_thread(cb.read_backup, stage)
    except cb.BackupError as exc:
        return _error(request, exc, stage)
    modules = cb.requirement_plan(backup)
    confirmed = None
    if open_ is not None and ctx is not None:
        plan = await cb.plan_existing_restore(session, backup, mode, ctx.user.id, ctx.company_id)
        if plan.fingerprint != open_.plan_fingerprint:
            return _error(request, cb.StalePreview(plan))
        confirmed = plan.confirmed
    try:
        restart = await asyncio.to_thread(requirements.prepare, modules, consent=frozenset(consent))
    except requirements.RequirementsBlocked as exc:
        return error_response(request, 409, t("company_backup.err_modules_unavailable", labels=str(exc)),
                              code="modules_unavailable")
    except requirements.ConsentRequired as exc:
        return error_response(request, 409, t("company_backup.err_consent_needed", labels=str(exc)),
                              code="consent_required")
    except OSError:
        logger.exception("Could not turn on the modules a company backup needs")
        raise HTTPException(status_code=503, detail=t("company_backup.err_modules_not_saved")) from None
    if confirmed is not None:
        await asyncio.to_thread(files.remember_open, stage, {"mode": mode, "confirmed": confirmed,
                                                             "company_name": open_.company_name or ""})
    if not restart:
        return JSONResponse(status_code=200, content={"restart": False, "restarting": False})
    return JSONResponse(status_code=202, content={"restart": True, "restarting": requirements.schedule_restart()})


async def _import_module(request: Request, file: UploadFile, session: AsyncSession, owner: str, token: str,
                         ctx: AuthContext | None, mode: str):
    """Install a module the staged backup needs through the module importer, as the Modules
    page does; it lands turned off. Returns the staged backup's preview, checked again."""
    from celerp.compliance import gate

    _uploaded(owner, token)
    data = await file.read(MAX_ARCHIVE_BYTES + 1)
    if len(data) > MAX_ARCHIVE_BYTES:
        raise HTTPException(status_code=413, detail=t("module_import.too_large"))
    try:
        await gate.install(session, install_from_zip, data)
    except ModuleImportError as exc:
        raise HTTPException(status_code=422, detail=refusal_detail(exc)) from None
    return await _staged(request, session, owner, token, ctx, mode)


def _restored(result: cb.RestoreResult, tokens: dict, **extra) -> JSONResponse:
    """The restore response, with the session *tokens* for the company it opened."""
    return JSONResponse(status_code=201 if result.outcome == cb.CREATED else 200, content={
        "company_id": result.company_id, "company_name": result.company_name, "outcome": result.outcome,
        "backup_created_at": result.backup_created_at, "team_members": result.team_members,
        "role_permissions": result.role_permissions, **extra, **tokens})


RestoreMode = Literal["settings", "new_company"]


# The text parts of a backup upload form, beside its file.
class ReadForm(BaseModel):
    handoff_copy_id: str | None = None
    handoff_proof: str | None = None


# Where an owner's restore goes when the form names no mode.
class _OwnerRestore(BaseModel):
    mode: RestoreMode = "settings"


class OwnerReadForm(ReadForm, _OwnerRestore):
    pass


class UploadIn(BaseModel):
    upload_token: str


class OpenIn(BaseModel):
    plan_fingerprint: str
    company_name: str = Field(default="", max_length=200)


class PrepareIn(UploadIn):
    consent: list[str] = []


class OwnerPrepareIn(PrepareIn, _OwnerRestore):
    open: OpenIn | None = None


class RestoreIn(UploadIn):
    mode: RestoreMode
    plan_fingerprint: str
    company_name: str | None = None


@router.post("/read", openapi_extra={**upload_body(OwnerReadForm), "x-celerp-agent": True, "x-celerp-agent-result-permissions": "*", "x-celerp-agent-check": "/settings/restore-backup"}, summary="Read an uploaded company backup and show what it holds, without restoring anything.")
async def read_backup(request: Request, ctx: AuthContext = Depends(user_owner),
                      session: AsyncSession = Depends(get_session)):
    """The form carries the backup as ``file`` with the parts OwnerReadForm names."""
    try:
        return await _read(request, str(ctx.user.id), session, None, ctx.user.id, ctx.company_id)
    except cb.BackupError as exc:
        return _error(request, exc)


@router.get("/staged", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": "*"}, summary="Show the backup a staged company was made from.")
async def staged_backup(request: Request, upload_token: str, mode: RestoreMode = "settings", ctx: AuthContext = Depends(user_owner),
                        session: AsyncSession = Depends(get_session)):
    return await _staged(request, session, str(ctx.user.id), upload_token, ctx, mode)


@router.post("/prepare", openapi_extra=agent_excluded("installation"))
async def prepare_modules(request: Request, payload: OwnerPrepareIn, ctx: AuthContext = Depends(user_owner),
                          session: AsyncSession = Depends(get_session)):
    return await _prepare(request, str(ctx.user.id), payload.upload_token, payload.consent, open_=payload.open,
                          session=session, ctx=ctx, mode=payload.mode)


@router.post("/import-module", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": "*", "x-celerp-agent-check": "/settings/restore-backup"}, summary="Add an uploaded module package that a read backup needs.")
async def import_module(request: Request, file: UploadFile = File(...), upload_token: str = Form(...),
                        mode: RestoreMode = Form("settings"), ctx: AuthContext = Depends(user_owner),
                        session: AsyncSession = Depends(get_session)):
    return await _import_module(request, file, session, str(ctx.user.id), upload_token, ctx, mode)


@router.post("/discard", status_code=204, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/restore-backup"}, summary="Drop an uploaded backup that was read but not restored.")
async def discard_upload(payload: UploadIn, ctx: AuthContext = Depends(user_owner)) -> Response:
    """Delete the caller's staged upload; anything else is left alone."""
    stage = files.stage_path(str(ctx.user.id), payload.upload_token)
    if stage is not None:
        files.discard_stage(stage)
    return Response(status_code=204)


@router.post("/restore", openapi_extra=agent_excluded("switch"))
async def restore_backup(request: Request, payload: RestoreIn, ctx: AuthContext = Depends(user_owner),
                         session: AsyncSession = Depends(get_session)):
    """Restore a staged backup as the preview showed it and switch the caller to the company:
    a new one, or the one it was already restored as. Repeating a restore that finished,
    when its response was lost, opens the company it made."""
    from celerp.credentials import issue_token_pair
    stage = _stage(str(ctx.user.id), payload.upload_token)
    if not stage.is_file():
        result = await cb.reopen_restored(files.restored_company(stage), user_id=ctx.user.id)
        if result is None:
            raise HTTPException(status_code=409, detail=t("company_backup.upload_expired"))
    else:
        try:
            result = await cb.restore_company(stage, mode=payload.mode, user_id=ctx.user.id,
                                              current_company_id=ctx.company_id,
                                              plan_fingerprint=payload.plan_fingerprint,
                                              company_name=payload.company_name,
                                              retain_peer_identities=files.staged_handoff(stage) is not None)
        except cb.BackupError as exc:
            return _error(request, exc, stage)
        files.finish_stage(stage, result.company_id)
    return _restored(result, await issue_token_pair(session, user=ctx.user, company_id=result.company_id,
                                                    expected_snonce=ctx.snonce))


class ReplaceIn(BaseModel):
    company_name: str = ""


class ReplaceUploadIn(ReplaceIn, UploadIn):
    mode: RestoreMode
    plan_fingerprint: str


@router.post("/replace", openapi_extra=agent_excluded("company"))
async def replace_with_copy(request: Request, payload: ReplaceUploadIn, ctx: AuthContext = Depends(user_owner),
                            session: AsyncSession = Depends(get_session)):
    """Replace the caller's company of the same lineage with a staged copy of it, as the
    preview offered, once its owner typed its name; a backup of it is kept first. Switches
    the caller to the company the copy became."""
    from celerp.credentials import issue_token_pair
    stage = _stage(str(ctx.user.id), payload.upload_token)
    if not stage.is_file():
        await cb.finish_restore()
        result = await cb.reopen_restored(files.restored_company(stage), user_id=ctx.user.id)
        if result is None:
            raise HTTPException(status_code=409, detail=t("company_backup.upload_expired"))
        kept_id = None
    else:
        user_id, company_id = ctx.user.id, ctx.company_id
        await session.rollback()  # the replace deletes a company through a transaction of its own
        try:
            result, kept_id = await cb.replace_company(
                stage, mode=payload.mode, user_id=user_id, current_company_id=company_id,
                plan_fingerprint=payload.plan_fingerprint, typed_name=payload.company_name,
                retain_peer_identities=files.staged_handoff(stage) is not None)
        except cb.ReplaceUnfinished as exc:
            # The old company is gone: the owner is switched to the new one, where Try again
            # finishes the follow-up.
            files.finish_stage(stage, exc.company_id)
            await session.refresh(ctx.user)
            return _error(request, exc, **await issue_token_pair(session, user=ctx.user, company_id=exc.company_id,
                                                        expected_snonce=ctx.snonce))
        except cb.BackupError as exc:
            return _error(request, exc, stage)
        files.finish_stage(stage, result.company_id)
        await session.refresh(ctx.user)
    return _restored(result, await issue_token_pair(session, user=ctx.user, company_id=result.company_id,
                                                    expected_snonce=ctx.snonce), kept_backup_id=kept_id)


@router.get("/kept", openapi_extra={"x-celerp-agent": True}, summary="List the backups kept of this company each time a copy replaced it, newest first.")
async def kept_backups(ctx: AuthContext = Depends(user_owner)):
    """The backups kept of this company each time a copy replaced it, newest first."""
    return {"items": await cb.kept_backups(ctx.company_id)}


@router.get("/kept/{kept_id}/download", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-download": "/settings/saved-copies/{kept_id}/download"}, summary="Download one kept backup of this company.")
async def download_kept_backup(request: Request, kept_id: str, ctx: AuthContext = Depends(user_owner)):
    try:
        path = await cb.kept_backup(ctx.company_id, kept_id)
    except cb.BackupError as exc:
        return _error(request, exc)
    return FileResponse(path, media_type="application/octet-stream",
                        filename=f"{ctx.company.slug}-before-replace{cb.EXTENSION}")


@router.delete("/kept/{kept_id}", status_code=204, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/saved-copies"}, summary="Delete one kept backup of this company.")
async def delete_kept_backup(request: Request, kept_id: str, ctx: AuthContext = Depends(user_owner)) -> Response:
    """Delete a kept backup. Not undoable: it is the file itself, so the page asks first."""
    try:
        await cb.forget_kept_backup(ctx.company_id, kept_id)
    except cb.BackupError as exc:
        return _error(request, exc)
    return Response(status_code=204)


@router.post("/kept/{kept_id}/replace", openapi_extra=agent_excluded("company"))
async def restore_kept_backup(request: Request, kept_id: str, payload: ReplaceIn, ctx: AuthContext = Depends(user_owner),
                              session: AsyncSession = Depends(get_session)):
    """Undo a replace: put a kept backup back in place of this company, the same way, so
    the version it replaces is kept in turn."""
    from celerp.credentials import issue_token_pair
    user_id, company_id = ctx.user.id, ctx.company_id
    await session.rollback()  # as for a replace
    try:
        path = await cb.kept_backup(company_id, kept_id)
        lineage = await cb.company_lineage(company_id)
        result, kept = await cb.replace_company(
            path, mode="settings", user_id=user_id, current_company_id=company_id,
            plan_fingerprint=None, typed_name=payload.company_name)
    except cb.BackupError as exc:
        return _error(request, exc)
    files.discard_kept(lineage, kept_id)
    await session.refresh(ctx.user)
    return _restored(result, await issue_token_pair(session, user=ctx.user, company_id=result.company_id,
                                                    expected_snonce=ctx.snonce), kept_backup_id=kept)


@router.post("/reactivate", openapi_extra=agent_excluded("switch"))
async def reactivate_restored(request: Request, payload: RestoreIn, ctx: AuthContext = Depends(user_owner),
                              session: AsyncSession = Depends(get_session)):
    """Reactivate the deactivated company a staged backup was already restored as, instead
    of restoring a copy, and switch the caller to it. Connectors its deactivation
    disconnected are named, not reconnected."""
    from celerp.credentials import issue_token_pair
    stage = _stage(str(ctx.user.id), payload.upload_token)
    if not stage.is_file():
        reopened = await cb.reopen_restored(files.restored_company(stage), user_id=ctx.user.id)
        if reopened is None:
            raise HTTPException(status_code=409, detail=t("company_backup.upload_expired"))
        company_id, name, outcome, reconnect = reopened.company_id, reopened.company_name, reopened.outcome, []
    else:
        try:
            done = await cb.reactivate_restored(stage, mode=payload.mode, user_id=ctx.user.id,
                                                current_company_id=ctx.company_id,
                                                plan_fingerprint=payload.plan_fingerprint)
        except cb.BackupError as exc:
            return _error(request, exc, stage)
        files.finish_stage(stage, done.company_id)
        company_id, name, reconnect = done.company_id, done.company_name, done.connectors_to_reconnect
        outcome = cb.REACTIVATED if done.reactivated else cb.OPENED_EXISTING
    tokens = await issue_token_pair(session, user=ctx.user, company_id=company_id, expected_snonce=ctx.snonce)
    return {"company_id": str(company_id), "company_name": name, "outcome": outcome,
            "connectors_to_reconnect": reconnect, **tokens}


async def _first_run(session: AsyncSession, x_setup_code: str | None) -> None:
    await ensure_not_bootstrapped(session)
    bootstrap.verify_setup_code(x_setup_code)


@router.post("/bootstrap/read", openapi_extra={**upload_body(ReadForm), **agent_excluded("session")})
@limiter.limit("5/minute")
async def bootstrap_read(request: Request, session: AsyncSession = Depends(get_session),
                         x_setup_code: str | None = Header(None)):
    await _first_run(session, x_setup_code)
    try:
        return await _read(request, _BOOTSTRAP, session)
    except cb.BackupError as exc:
        return _error(request, exc)


@router.get("/bootstrap/staged", openapi_extra=agent_excluded("session"))
async def bootstrap_staged(request: Request, upload_token: str, session: AsyncSession = Depends(get_session)):
    """The upload token was issued against the setup code and names one private upload,
    so showing or deleting that upload needs nothing more."""
    await ensure_not_bootstrapped(session)
    return await _staged(request, session, _BOOTSTRAP, upload_token, None, _BOOTSTRAP)


@router.post("/bootstrap/prepare", openapi_extra=agent_excluded("session"))
async def bootstrap_prepare(request: Request, payload: PrepareIn, session: AsyncSession = Depends(get_session),
                            x_setup_code: str | None = Header(None)):
    await _first_run(session, x_setup_code)
    return await _prepare(request, _BOOTSTRAP, payload.upload_token, payload.consent)


@router.post("/bootstrap/import-module", openapi_extra=agent_excluded("session"))
@limiter.limit("5/minute")
async def bootstrap_import_module(request: Request, file: UploadFile = File(...), upload_token: str = Form(...),
                                  session: AsyncSession = Depends(get_session),
                                  x_setup_code: str | None = Header(None)):
    await _first_run(session, x_setup_code)
    return await _import_module(request, file, session, _BOOTSTRAP, upload_token, None, _BOOTSTRAP)


@router.post("/bootstrap/discard", status_code=204, openapi_extra=agent_excluded("session"))
async def bootstrap_discard(payload: UploadIn, session: AsyncSession = Depends(get_session)) -> Response:
    await ensure_not_bootstrapped(session)
    stage = files.stage_path(_BOOTSTRAP, payload.upload_token)
    if stage is not None:
        files.discard_stage(stage)
    return Response(status_code=204)


class BootstrapRestoreIn(BaseModel):
    upload_token: str
    name: str
    email: str
    password: str
    company_name: str | None = None


@router.post("/bootstrap/restore", openapi_extra=agent_excluded("session"))
@limiter.limit("5/minute")
async def bootstrap_restore(request: Request, payload: BootstrapRestoreIn, session: AsyncSession = Depends(get_session),
                            x_setup_code: str | None = Header(None)):
    """Create the first owner and restore the backup as their company in one commit, then
    sign them in. Repeating it with the same account opens the same company."""
    from celerp.credentials import issue_token_pair_by_id
    required = bootstrap.verify_setup_code(x_setup_code)
    errors: list[dict] = []
    name, email = owner_account(payload.name, payload.email, payload.password, errors)
    if errors:
        raise HTTPException(status_code=422, detail={"errors": errors})
    account = {"name": name, "email": email, "password": payload.password}
    stage = _stage(_BOOTSTRAP, payload.upload_token)
    if not stage.is_file():
        result = await cb.reopen_restored(files.restored_company(stage), owner_account=account,
                                          caller=request_caller(request))
        if result is None:
            raise HTTPException(status_code=409, detail=t("company_backup.upload_expired"))
        return _restored(result, await issue_token_pair_by_id(session, result.user_id, result.company_id,
                                                              expected_snonce=None))
    try:
        result = await cb.restore_company(stage, mode="bootstrap", owner_account=account,
                                          company_name=payload.company_name, caller=request_caller(request),
                                          retain_peer_identities=files.staged_handoff(stage) is not None)
    except cb.BackupError as exc:
        return _error(request, exc, stage)
    files.finish_stage(stage, result.company_id)
    response = _restored(result, await issue_token_pair_by_id(session, result.user_id, result.company_id,
                                                              expected_snonce=None))
    if required:
        try:
            await asyncio.to_thread(bootstrap.clear_setup_code)
        except Exception:
            logger.warning("Setup-code cleanup failed after restoring a company backup", exc_info=True)
    return response


class StartCompanySignIn(BaseModel):
    email: str
    password: str


@router.post("/start-company/sign-in", openapi_extra=agent_excluded("no_company"))
@limiter.limit("5/minute")
async def start_company_sign_in(request: Request, payload: StartCompanySignIn,
                                session: AsyncSession = Depends(get_session)) -> dict:
    """Sign in a login with no company left before it uploads a backup: the upload sends
    the ticket returned here as ``X-Upload-Ticket``."""
    from celerp.credentials import issue_upload_ticket
    user = await companyless_login(session, payload.email, payload.password, request_caller(request))
    return {"upload_ticket": await issue_upload_ticket(session, user)}


@router.get("/start-company/sign-in", status_code=204, openapi_extra=agent_excluded("no_company"))
async def start_company_signed_in(session: AsyncSession = Depends(get_session),
                                  x_upload_ticket: str | None = Header(None)) -> Response:
    """204 while the upload ticket still stands; the refusal the upload would get otherwise."""
    await companyless_ticket(session, x_upload_ticket)
    return Response(status_code=204)


@router.post("/start-company/read", openapi_extra={**upload_body(ReadForm), **agent_excluded("no_company")})
@limiter.limit("5/minute")
async def start_company_read(request: Request, session: AsyncSession = Depends(get_session),
                             x_upload_ticket: str | None = Header(None)):
    """The ticket from the sign-in is checked before the upload is read. The answer names
    the login's email, for the restore step that asks for its password again."""
    user = await companyless_ticket(session, x_upload_ticket)
    try:
        return {**await _read(request, str(user.id), session, _START_COMPANY, user.id), "email": user.email}
    except cb.BackupError as exc:
        return _error(request, exc)


class StartCompanyRestoreIn(BaseModel):
    email: str
    password: str
    upload_token: str
    plan_fingerprint: str
    company_name: str | None = None


@router.post("/start-company/restore", openapi_extra=agent_excluded("no_company"))
@limiter.limit("5/minute")
async def start_company_restore(request: Request, payload: StartCompanyRestoreIn,
                                session: AsyncSession = Depends(get_session)):
    """Restore a staged backup as the company of a login that has none left, as the preview
    showed it, and sign it in to that company."""
    from celerp.credentials import issue_token_pair_by_id
    user = await companyless_login(session, payload.email, payload.password, request_caller(request))
    stage = _uploaded(str(user.id), payload.upload_token)
    await hold_direct_slot(session)
    try:
        result = await cb.restore_company(stage, mode=_START_COMPANY, user_id=user.id,
                                          plan_fingerprint=payload.plan_fingerprint,
                                          company_name=payload.company_name,
                                          retain_peer_identities=files.staged_handoff(stage) is not None)
    except cb.BackupError as exc:
        return _error(request, exc, stage)
    files.finish_stage(stage, result.company_id)
    return _restored(result, await issue_token_pair_by_id(session, result.user_id, result.company_id,
                                                          expected_snonce=None))
