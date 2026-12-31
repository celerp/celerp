# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Backup router — /backup/*

Endpoints:
  POST /backup/trigger            Run a backup (database or files)
  GET  /backup/list               List backups from relay (proxied)
  POST /backup/restore/{id}       Restore a cloud backup
  GET  /backup/export             Export full local backup (.celerp-backup)
  GET  /backup/export/{id}        Export a cloud backup as .celerp-backup
  POST /backup/import             Import a .celerp-backup file (authenticated)
  POST /backup/import/continue    Continue a staged recovery without a safety copy
  POST /backup/import-bootstrap   Import a .celerp-backup file (no auth, pre-bootstrap only)
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from datetime import datetime
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from starlette.background import BackgroundTask

from celerp.accounting_roles import refusal_detail, refused
from celerp.db import get_session
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.config import settings
from celerp.services.attachments import upload_body, uploaded_form
from celerp.services.auth import require_install_owner
from celerp.services.backup import BackupResult
from ui.i18n import t
from ui.components.activity import format_timestamp
from ui.components.encode import call, html_response
from celerp.agent_markers import agent_excluded

router = APIRouter(dependencies=[Depends(require_install_owner)])


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

async def _spool_upload(file: UploadFile) -> Path:
    tmp = tempfile.NamedTemporaryFile(suffix=".celerp-backup", delete=False)
    try:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            tmp.write(chunk)
    finally:
        tmp.close()
        await file.close()
    return Path(tmp.name)


def _fmt_size(b: int) -> str:
    if b < 1024:
        return f"{b} B"
    if b < 1024 ** 2:
        return f"{b / 1024:.1f} KB"
    return f"{b / 1024 ** 2:.1f} MB"


def _flash(msg: str, kind: str = "success") -> Response:
    """Return an HTMX-swappable flash div."""
    from fasthtml.common import Div
    return html_response(Div(msg, cls=f"flash flash--{kind}", id="backup-flash"))


def _restore_flash(result, base_msg: str) -> Response:
    """Post-restore flash that always lets the user continue the journey.

    The restore replaced every user and signed everyone out, so the response
    carries SESSION_ENDED_HEADER for the UI to drop its session cookies. When
    the import scheduled a restart (the module set changed), say so and reload
    once the server is back, which lands on sign-in; otherwise offer the
    sign-in link directly.
    """
    from fasthtml.common import Div, Script
    from ui.components.shell import RESTART_POLL_JS, restore_outcome_parts

    parts = restore_outcome_parts(base_msg, result.warnings, result.safety_archive)
    kind = "warning" if result.warnings else "success"
    if result.restart_scheduled:
        parts.append(t("settings.restarting_automatically"))
        return _signed_out(Div(" ".join(parts), cls=f"flash flash--{kind}"), Script(RESTART_POLL_JS))
    parts.append(t("system_recovery.signed_out"))
    return _signed_out(Div(" ".join(parts), cls=f"flash flash--{kind}"))


def _signed_out(message, follow=None) -> Response:
    """The answer to a recovery that ended every session: *message*, then *follow*
    (default: the sign-in link), with SESSION_ENDED_HEADER for the UI to drop the
    browser's session cookies."""
    from fasthtml.common import A, Div

    from celerp.services.backup_import import SESSION_ENDED_HEADER
    if follow is None:
        follow = A(t("btn.sign_in"), href="/login", cls="btn btn--primary mt-sm")
    return html_response(Div(message, follow, id="backup-flash"), headers={SESSION_ENDED_HEADER: "1"})


def _recovery_response(result, success_msg: str) -> Response:
    """The page's answer to a recovery: restored, waiting for confirmation, or failed.
    A failure after the recovery started has ended every session; its outcome is also
    shown on the owner's first page after signing in again."""
    from fasthtml.common import Div
    if result.needs_confirmation:
        return _confirm_without_safety(result)
    if result.session_ended:
        return _signed_out(Div(f"{result.error} {t('system_recovery.failed_signed_out')}",
                               cls="flash flash--error"))
    if not result.ok:
        return _flash(result.error or t("error.restore_failed_unknown"), "error")
    return _restore_flash(result, success_msg)


def _confirm_without_safety(result) -> Response:
    """No safety copy could be made, so nothing changed: say why and offer to continue
    from the staged backup without one."""
    from fasthtml.common import Button, Div
    body = Div(
        Div(f"{result.error} {t('system_recovery.safety_failed_confirm')}", cls="flash flash--warning"),
        Button(
            t("system_recovery.continue_without_safety"),
            hx_post="/backup/import/continue",
            hx_vals=json.dumps({"confirmation_id": result.confirmation_id, "digest": result.archive_digest}),
            hx_target="#backup-flash",
            hx_swap="outerHTML",
            hx_disabled_elt="this",
            cls="btn btn--danger mt-sm",
        ),
        id="backup-flash",
    )
    return html_response(body)


def _backup_table(items: list[dict]):
    """Render a data-table of backup items."""
    from fasthtml.common import Button, Div, Table, Tbody, Td, Th, Thead, Tr

    rows = [
        Tr(
            Td(format_timestamp(item["created_at"])),
            Td(_fmt_size(item["size_bytes"]), cls="cell--number"),
            Td(item.get("label") or "-"),
            Td(
                Div(
                    Button(
                        t("btn.export"),
                        onclick=call('celerpGo', f"/backup/export/{item['id']}"),
                        cls="btn btn--xs btn--secondary",
                    ),
                    Button(
                        t("btn.restore"),
                        hx_post=f"/backup/restore/{item['id']}",
                        hx_confirm=t("system_recovery.confirm"),
                        hx_target="#backup-flash",
                        hx_swap="outerHTML",
                        hx_disabled_elt="this",
                        cls="btn btn--xs btn--outline btn--danger",
                    ),
                    cls="cell-actions",
                ),
            ),
            cls="data-row",
        )
        for item in items
    ]
    return Table(
        Thead(Tr(Th(t("th.date")), Th(t("th.size")), Th(t("th.label")), Th(t("th.actions")))),
        Tbody(*rows),
        cls="data-table data-table--compact",
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.post("/trigger", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/saved-copies"}, summary="Start a cloud backup of the company's database and files now.")
async def trigger_backup():
    """Run a cloud snapshot (database + files). Returns flash + HX-Trigger to refresh list."""
    from celerp.services import backup_repo, backup_scheduler
    result: BackupResult = await backup_repo.run_snapshot(label="manual")
    backup_scheduler.record_db_result(result.ok, result.error, result.size_bytes or 0, result.warnings)

    if not result.ok:
        raise HTTPException(status_code=422, detail=t("error.backup_failed_detail", detail=result.error)
                            if result.error else t("error.backup_failed_unknown"))

    resp = _flash(" ".join([f"Backup complete ({_fmt_size(result.size_bytes)} uploaded)", *result.warnings]))
    resp.headers["HX-Trigger"] = "backupDone"
    return resp


@router.get("/list", openapi_extra={"x-celerp-agent": True}, summary="List the cloud backups of this installation, newest first.")
async def list_backups(request: Request):
    """List cloud snapshots.

    Returns a rendered HTML table on HTMX requests, else JSON. Returns the
    empty-state when the relay is not connected, and the reason when this installation has
    no backup key it can open them with.
    """
    from celerp.gateway.state import RelayCredentialError, cloud_refusal
    from celerp.services import backup_repo

    # Post-cancel restore intentionally outlives public Web Access. The durable
    # account credential plus recovered encryption key is enough to ask the
    # relay; the relay remains authoritative for exact backup access.
    from celerp.services.cloud_entitlement import stored_api_key
    if not await stored_api_key():
        if request.headers.get("HX-Request"):
            from fasthtml.common import Div
            return html_response(Div(t("settings.cloud_not_connected"), cls="empty-state-msg"))
        return {"items": []}
    if (problem := backup_repo.key_problem()) is not None:
        if request.headers.get("HX-Request"):
            from fasthtml.common import Div
            return html_response(Div(problem, cls="flash flash--warning"))
        return {"items": [], "detail": problem}

    try:
        data = await backup_repo.list_snapshots()
    except (httpx.HTTPError, RelayCredentialError) as exc:
        if isinstance(exc, RelayCredentialError) and exc.refused:
            raise refused(401, "error.relay_signed_out") from exc
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 402, 403):
            raise HTTPException(status_code=exc.response.status_code,
                                detail=cloud_refusal(exc.response, "error.relay_signed_out")) from exc
        raise HTTPException(status_code=502, detail=t("error.relay_unreachable")) from exc

    if not request.headers.get("HX-Request"):
        return data

    items = data.get("items", [])
    if not items:
        from fasthtml.common import Div
        return html_response(Div(t("settings.no_backups_yet"), cls="empty-state-msg"))
    return html_response(_backup_table(items))


@router.post("/restore/{backup_id}", openapi_extra=agent_excluded("company"))
async def restore_backup(backup_id: str, session: AsyncSession = Depends(get_session)):
    """Restore a cloud snapshot (database + files) via the canonical importer."""
    from celerp.services import backup_repo

    # The owner check read the database; left open, it holds the tables the restore replaces.
    await session.close()
    result = await backup_repo.restore_snapshot(backup_id)
    return _recovery_response(result, t("system_recovery.restored"))


@router.get("/export", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-download": "/backup/export"}, summary="Download a full local backup of this installation as a backup file.")
async def export_local(cloud_files: bool = True) -> FileResponse:
    """Export full local backup as .celerp-backup download. When the attachments kept in cloud
    storage cannot be copied, or do not fit on the disk, the answer says so and links to the
    download without them (``cloud_files=false``), whose name and contents record it."""
    from celerp.accounting_roles import refused
    from celerp.services.attachments import CloudFilesUnreadable, files_in_cloud
    from celerp.services.backup import BackupFailed
    from celerp.services.backup_export import export_full
    try:
        path = await export_full(cloud_files=cloud_files)
    except (CloudFilesUnreadable, BackupFailed) as exc:
        reason = refusal_detail(exc)
        key = getattr(reason, "key", None)
        if cloud_files and files_in_cloud() and key in ("error.backup_cloud_files_unreadable", "error.backup_disk_full"):
            raise refused(422, key, href="/backup/export?cloud_files=false", action="backup.download_without_s3")
        raise HTTPException(status_code=422, detail=reason)
    return _archive_download(path, f"{datetime.now():%Y-%m-%d-%H%M}")


def _archive_download(path: Path, label: str) -> FileResponse:
    """Serve a temp backup archive under a backup's name (never the temp file's), which says
    when attachments are left out, and remove it once sent, so multi-GB exports don't pile up
    in the temp dir."""
    from celerp.services.backup_export import WITHOUT_S3
    without = WITHOUT_S3 if WITHOUT_S3 in path.name else ""
    return FileResponse(path=str(path), filename=f"celerp-backup-{label}{without}.celerp-backup",
                        media_type="application/gzip",
                        background=BackgroundTask(path.unlink, missing_ok=True))


@router.get("/export/{backup_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-download": "/backup/export/{backup_id}"}, summary="Download one cloud backup as a backup file.")
async def export_cloud(backup_id: str) -> FileResponse:
    """Download a cloud snapshot, rebuilt as a .celerp-backup archive."""
    from celerp.services.backup_repo import reassemble_snapshot
    try:
        path = await reassemble_snapshot(backup_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=422, detail=t("error.backup_download_failed", detail=exc.args[0] if exc.args else ""))
    return _archive_download(path, backup_id)


@router.post("/import", openapi_extra={**upload_body(), **agent_excluded("company")})
async def import_backup(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Import a .celerp-backup file."""
    from celerp.services.backup_import import run_recovery, validate_archive

    async with uploaded_form(request, session) as form:
        tmp_path = await _spool_upload(form["file"])
    try:
        try:
            validate_archive(tmp_path)
        except ValueError as exc:
            return _flash(str(exc), "error")

        await session.close()
        result = await run_recovery(tmp_path)
        return _recovery_response(result, t("system_recovery.imported"))
    finally:
        tmp_path.unlink(missing_ok=True)


@router.post("/import/continue", openapi_extra=agent_excluded("company"))
async def continue_import(
    confirmation_id: str = Form(...),
    digest: str = Form(...),
    session: AsyncSession = Depends(get_session),
):
    """Restore a staged recovery without a safety copy, on the owner's explicit confirmation."""
    from celerp.services import backup_import

    await session.close()
    result = await backup_import.continue_recovery(confirmation_id, digest)
    return _recovery_response(result, t("system_recovery.restored"))


# ── Bootstrap import (public — no auth, only works before first user exists) ──

public_router = APIRouter()


@public_router.post("/import-bootstrap", openapi_extra={**upload_body(), **agent_excluded("session")})
async def import_backup_bootstrap(
    request: Request,
    session: AsyncSession = Depends(get_session),
    x_setup_code: str | None = Header(None),
):
    """Restore a backup into an unbootstrapped installation; the setup code travels as
    ``X-Setup-Code``, as on every other first-run upload."""
    from sqlalchemy import select
    from celerp.models.company import User
    from celerp.services import bootstrap
    from celerp.services.backup_import import bootstrap_recovery, validate_archive

    existing = (await session.execute(select(User.id).limit(1))).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=403,
            detail=t("error.restore_already_set_up"),
        )

    setup_code_configured = bootstrap.verify_setup_code(x_setup_code)
    async with uploaded_form(request, session) as form:
        tmp_path = await _spool_upload(form["file"])
    try:
        try:
            validate_archive(tmp_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=refusal_detail(exc)) from exc

        async with bootstrap.bootstrap_restore_lock():
            existing = (
                await session.execute(select(User.id).limit(1))
            ).scalar_one_or_none()
            if existing is not None:
                raise HTTPException(
                    status_code=403,
                    detail=t("error.restore_already_set_up"),
                )
            await session.close()
            result = await bootstrap_recovery(tmp_path)
            if not result.ok:
                raise HTTPException(
                    status_code=422, detail=result.error or t("error.restore_failed_unknown")
                )
            if setup_code_configured:
                await asyncio.to_thread(bootstrap.clear_setup_code)

        return {
            "ok": True,
            "warnings": result.warnings,
            "restart_scheduled": result.restart_scheduled,
        }
    finally:
        tmp_path.unlink(missing_ok=True)
