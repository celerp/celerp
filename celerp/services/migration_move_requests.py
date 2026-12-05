# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Ask Celerp's team to move a client: the file scanned on the upload page goes to the
cloud, the team reads it, runs the migration and sends the company copy back through
the normal send of a company copy, and the firm sees each request's status here.

Unlike a client's export request, the file is sent readable: the team has to read it to
do the move. The cloud stores it encrypted at rest and deletes it when the
request closes or 30 days after it was sent. The page says so before anything is sent.
"""
from __future__ import annotations

import asyncio
import uuid

from fastapi import HTTPException

from celerp.services import migration_scan_store as store
from celerp.services.company_handoff_sender import cloud_json
from celerp.services.migration_export_requests import file_chunks, required_email, required_text
from ui.i18n import t

ACCOUNT_NEEDED = "migration.move_account_needed"
UNCONFIRMED = "migration.move_unconfirmed"
FILE_FIRST = "migration.err_upload_file_first"
UPLOAD_S = 600


async def _cloud(method: str, path: str, **kw) -> dict:
    return await cloud_json(method, path, unconfirmed=UNCONFIRMED, account_needed=ACCOUNT_NEEDED, **kw)


async def send(*, operation_id: uuid.UUID, firm_name: str, client_name: str, reply_to: str,
               scan_token: str, owner: store.ScanOwner) -> dict:
    """Send the owner's open scan's file to the team. A retry of the same ``operation_id``
    continues the same request and uploads the file only when the cloud does not hold it
    yet, so an interrupted send resumes and the team is told once."""
    payload = {"operation_id": str(operation_id), "firm_name": required_text(firm_name, "firm name"),
               "client_name": required_text(client_name, "client name"), "reply_to": required_email(reply_to, "reply-to email")}
    try:
        session = await asyncio.to_thread(store.load_scan, (scan_token or "").strip(), owner=owner)
    except store.ScanStoreError as exc:
        if exc.status_code == 503:  # kept, but not read just now: never "no file"
            raise
        raise HTTPException(status_code=422, detail=t(FILE_FIRST)) from None
    artifacts = session.artifacts
    created = await _cloud("POST", "/move-requests", payload={**payload, "source": session.adapter_key,
                                                             "files": len(artifacts)}, expected=201)
    request_id = uuid.UUID(str(created.get("id")))
    if created.get("status") == "uploading":
        held = {str(f.get("name")) for f in (await _row(request_id)).get("files") or []}
        for artifact in artifacts:
            if artifact.original_name in held:
                continue
            await _cloud("POST", f"/move-requests/{request_id}/files", params={"name": artifact.original_name},
                         content=lambda path=artifact.path: file_chunks(path), total_s=UPLOAD_S, expected=201)
    return await _cloud("POST", f"/move-requests/{request_id}/submit")


async def list_requests() -> list[dict]:
    """Requests sent from this installation's account, newest first."""
    items = (await _cloud("GET", "/move-requests")).get("items")
    return [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []


async def _row(request_id: uuid.UUID) -> dict:
    for row in await list_requests():
        if row.get("id") == str(request_id):
            return row
    raise HTTPException(status_code=404, detail=t("migration.err_move_request_not_found"))


async def withdraw(request_id: uuid.UUID) -> dict:
    """Stop the request: the team no longer works it and its files are deleted."""
    return await _cloud("POST", f"/move-requests/{request_id}/withdraw")
