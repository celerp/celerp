# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Email a client how to export a migration source's one file, and bring the file the
client uploads into the migration upload.

The client's browser encrypts each file with a key that travels only in the emailed link
and in this installation, so the cloud stores files it cannot read. Files are read here:
downloaded, authenticated and decrypted, then handed to the scan store as one upload,
exactly as if it had been chosen on the page.
"""
from __future__ import annotations

import asyncio
import os
import tempfile
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
from cryptography.exceptions import InvalidTag
from fastapi import HTTPException

from celerp.importers.adapters.registry import get_adapter
from celerp.services import company_backup_files as files
from celerp.services import migration_scan_store as store
from celerp.services.company_handoff_crypto import decrypt_file, max_ciphertext
from celerp.services.company_handoff_links import spaces_object_url
from celerp.services.company_handoff_sender import cloud_json, decode_key, encode_key
from ui.i18n import t

ACCOUNT_NEEDED = "migration.export_request_account_needed"
UNCONFIRMED = "migration.export_request_unconfirmed"
SEVERAL_FILES = "migration.err_export_request_several_files"
# The files one request is read from. Sent with the request, so its link takes no more; the relay
# keeps an export set's larger count only for requests from releases that send none.
REQUEST_FILES = 1
CLOSED = ("revoked", "expired")
_TEXT_MAX = 160
_EMAIL_MAX = 320


def required_text(value: str, what: str) -> str:
    """``value`` trimmed, refused as "Enter the <what>." when blank, too long or holding control characters."""
    value = (value or "").strip()
    if not value or len(value) > _TEXT_MAX or any(ord(ch) < 0x20 for ch in value):
        raise HTTPException(status_code=422, detail=t("migration.err_enter_what", what=what))
    return value


def required_email(value: str, what: str) -> str:
    """``value`` trimmed, refused as "Enter a valid <what>." unless it reads as one email address."""
    value = (value or "").strip()
    local, sep, host = value.partition("@")
    if (not sep or not local or "@" in host or "." not in host or len(value) > _EMAIL_MAX
            or any(ch.isspace() or ord(ch) < 0x20 for ch in value)):
        raise HTTPException(status_code=422, detail=t("migration.err_enter_valid_what", what=what))
    return value


async def _cloud(method: str, path: str, **kw) -> dict:
    return await cloud_json(method, path, unconfirmed=UNCONFIRMED, account_needed=ACCOUNT_NEEDED, **kw)


async def send_request(*, operation_id: uuid.UUID, firm_name: str, client_name: str,
                       recipient: str, reply_to: str, source: str) -> dict:
    """Email the client the one file ``source`` reads and how to export it. A retry of the same ``operation_id`` sends the same key, so a link already
    emailed still opens the request."""
    adapter = get_adapter(source)
    if adapter is None:
        raise HTTPException(status_code=422, detail=t("migration.err_source_unavailable"))
    if store.is_fetched(adapter.key):
        raise HTTPException(status_code=422, detail=t(store.XERO_UPLOADED))
    (spec,) = adapter.artifact_specs
    payload = {"operation_id": str(operation_id), "firm_name": required_text(firm_name, "firm name"),
               "client_name": required_text(client_name, "client name"),
               "recipient": required_email(recipient, "client email"), "reply_to": required_email(reply_to, "reply-to email"),
               "source": adapter.key,
               "items": [{"label": spec.label, "menu": adapter.accepts, "range": ""}], "files": REQUEST_FILES}
    key = await asyncio.to_thread(files.export_request_key, operation_id)
    if key is None:
        key = encode_key(os.urandom(32))
        # Kept before the email is sent: a link that reaches the client is always readable here.
        await asyncio.to_thread(files.remember_export_request_key, operation_id, key)
    return await _cloud("POST", "/export-requests", payload={**payload, "key": key}, expected=201)


async def list_requests() -> list[dict]:
    """Requests sent from this installation's account, newest first; ``readable`` says
    whether their files can still be added here."""
    items = (await _cloud("GET", "/export-requests")).get("items")
    rows = [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []
    for row in rows:
        held = await asyncio.to_thread(_key_for, row)
        row["readable"] = row.get("status") not in CLOSED and held is not None
    return rows


def _key_for(row: dict) -> str | None:
    try:
        return files.export_request_key(row.get("operation_id"))
    except ValueError:
        return None


async def _row(request_id: uuid.UUID) -> dict:
    for row in await list_requests():
        if row.get("id") == str(request_id):
            return row
    raise HTTPException(status_code=404, detail=t("migration.err_export_request_not_found"))


async def _download(client: httpx.AsyncClient, request_id: uuid.UUID, file: dict, folder: Path,
                    secret: bytes) -> Path:
    """One client file, downloaded and decrypted into ``folder``; the plain file's path."""
    file_id, name = str(file.get("id")), str(file.get("name") or "file")
    grant = await _cloud("POST", f"/export-requests/{request_id}/files/{file_id}/fetch")
    try:
        url = spaces_object_url(grant.get("download_url"), f"/export-requests/{request_id.hex}/{file_id}")
    except ValueError:
        raise HTTPException(status_code=502, detail=t("migration.err_export_file_name_unavailable", name=name)) from None
    encrypted, plain = folder / f"{file_id}.encrypted", folder / f"{file_id}.plain"
    try:
        with files.private_file(encrypted) as target:
            async with client.stream("GET", url) as incoming:
                if incoming.status_code != 200:
                    raise HTTPException(status_code=502, detail=t("migration.err_export_file_name_could_not_downloaded", name=name))
                total = 0
                async for chunk in incoming.aiter_bytes(chunk_size=1024 * 1024):
                    total += len(chunk)
                    if total > max_ciphertext():
                        raise HTTPException(status_code=413, detail=t("migration.err_export_file_name_too_large", name=name))
                    target.write(chunk)
    except (httpx.HTTPError, TimeoutError) as exc:
        raise HTTPException(status_code=502, detail=t("migration.err_export_file_name_could_not_downloaded", name=name)) from exc
    try:
        await asyncio.to_thread(decrypt_file, encrypted, plain, secret)
    except (ValueError, InvalidTag):
        raise HTTPException(status_code=422, detail=(
            t("migration.err_name_could_not_read_with_request", name=name))) from None
    finally:
        encrypted.unlink(missing_ok=True)
    return plain


async def file_chunks(path: Path) -> AsyncIterator[bytes]:
    """The file at `path`, read a megabyte at a time so it is never held whole."""
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            yield chunk


async def _text_part(value: str) -> AsyncIterator[bytes]:
    yield value.encode()


async def add_files(request_id: uuid.UUID, *, owner: store.ScanOwner):
    """Read the file the client uploaded and scan it as the owner's migration upload."""
    row = await _row(request_id)
    uploaded = [f for f in row.get("files") or [] if isinstance(f, dict)]
    # Requests sent by earlier releases may name Xero or hold several files: each gets its
    # next step here, before anything is downloaded.
    if store.is_fetched(str(row.get("source") or "")):
        raise HTTPException(status_code=422, detail=t(store.XERO_UPLOADED))
    if not uploaded:
        raise HTTPException(status_code=422, detail=t("migration.err_no_files_have_arrived_yet_they"))
    if len(uploaded) > REQUEST_FILES:
        raise HTTPException(status_code=422, detail=t(SEVERAL_FILES, count=len(uploaded)))
    key = await asyncio.to_thread(_key_for, row)
    try:
        secret = decode_key(key)
    except ValueError:
        raise HTTPException(status_code=409, detail=(
            t("migration.err_installation_does_not_hold_key_these"))) from None
    with tempfile.TemporaryDirectory(prefix="download-", dir=files.export_requests_dir()) as folder:
        folder = Path(folder)
        async with httpx.AsyncClient(follow_redirects=False, timeout=httpx.Timeout(120, connect=10)) as client:
            plain = [(f, await _download(client, request_id, f, folder, secret)) for f in uploaded]

        async def parts():
            yield store.UploadPart("source", None, _text_part(str(row.get("source") or "")))
            for f, path in plain:
                yield store.UploadPart("files", str(f.get("name") or "file"), file_chunks(path))

        return await store.create_scan(parts(), owner=owner)


async def revoke(request_id: uuid.UUID) -> dict:
    """Close the request: its link stops working and the files stored for it are deleted.
    The key is forgotten too, so nothing it covered can be read here again."""
    row = await _row(request_id)
    result = await _cloud("POST", f"/export-requests/{request_id}/revoke")
    try:
        await asyncio.to_thread(files.forget_export_request_key, row.get("operation_id"))
    except ValueError:
        pass
    return result
