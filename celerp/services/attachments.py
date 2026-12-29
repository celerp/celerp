# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Attachment storage service.

Stores files via a pluggable StorageBackend:
  - LocalBackend  (default): writes to static/attachments/<company_id>/
  - S3Backend     (Team tier): writes to S3/R2/DO Spaces/MinIO via presigned PUT

Each attachment entry:
  {
    "id": str,
    "type": "image" | "video" | "certificate" | "view_360",
    "filename": str,
    "url": str,
    "size": int,
    "mime": str,
  }

preview_image_id (str | None) is stored at the item level (not per-attachment).
It must refer to an attachment whose type == "image".  Only images can be previews.

Backend selection: driven by celerp.config.settings.storage_backend.
  STORAGE_BACKEND=local  → LocalBackend (default, no extra config)
  STORAGE_BACKEND=s3     → S3Backend (requires STORAGE_S3_* env vars)
"""

from __future__ import annotations

import asyncio
import errno
import io
import logging
import mimetypes
import os
import re
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, Literal, Protocol, TypeVar

from fastapi import HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.ai.tools import _MULTIPART
from celerp.config_store import fsync_dir
from celerp.events.engine import emit_event
from celerp.services.company_lock import end_before_waiting, hold_company
from ui.i18n import t
from celerp.accounting_roles import Refused

# ── Types ─────────────────────────────────────────────────────────────────────

AttachmentType = Literal["image", "video", "certificate", "view_360"]

# ── MIME sets ─────────────────────────────────────────────────────────────────

_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"}
_VIDEO_MIMES = {"video/mp4", "video/webm", "video/quicktime", "video/x-msvideo"}
_CERT_MIMES = {
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "text/plain",
}
_ALLOWED_MIMES = _IMAGE_MIMES | _VIDEO_MIMES | _CERT_MIMES

# The stored extension is decided by the validated type, never the caller's
# chosen name, so a crafted name cannot make the file be served as something it
# is not. One entry per allowlisted MIME keeps the extension deterministic
# across hosts: resolving a type against the host's own registry can yield a
# different extension, or none, on another machine.
_MIME_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-msvideo": ".avi",
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "text/plain": ".txt",
}


def _stored_extension(mime: str) -> str:
    """Extension for the stored file, from the validated type alone.

    Unknown types get no extension rather than a guessed one, so a path is never
    fabricated for a type the allowlist does not admit."""
    return _MIME_EXTENSIONS.get(mime, "")


_EXTENSION_MIMES = {ext: mime for mime, ext in _MIME_EXTENSIONS.items()}


def stored_file_type(name: str) -> str | None:
    """The allowed type a stored file name carries: the type whose stored extension ends
    the name. None for any other name, so a file is never stored under an extension its
    type does not give it."""
    stem, dot, ext = name.rpartition(".")
    return _EXTENSION_MIMES.get(f".{ext}") if dot and stem and is_plain_name(name) else None


def stored_file_name(name: str, mime: str) -> str | None:
    """``name`` with the stored extension of ``mime`` in place of its own; None when
    ``mime`` is not an allowed type."""
    ext = _MIME_EXTENSIONS.get(mime)
    if ext is None:
        return None
    stem, dot, _ = name.rpartition(".")
    return f"{stem if dot and stem else name}{ext}"


MAX_FILE_BYTES = 50 * 1024 * 1024  # 50 MB
# A bulk attachment archive: the most its upload may carry and its files may unpack to.
MAX_BULK_ARCHIVE_BYTES = 2 * 1024 ** 3  # 2 GB


def accepts_mime(mime: str) -> bool:
    """Whether Celerp stores files of this content type."""
    return mime in _ALLOWED_MIMES


def check_file_size(size: int) -> None:
    """ValueError when a file of *size* bytes is over the attachment limit."""
    if size > MAX_FILE_BYTES:
        raise Refused("error.file_too_large", mb=MAX_FILE_BYTES // 1024 // 1024)


@asynccontextmanager
async def uploaded_form(request, session, field: str = "file", required: bool = True):
    """The request's form, read only now, with an uploaded file in *field* (when *required*);
    closed on exit.

    A route the body cap lifts or raises (celerp.middleware.body_limit) takes the Request
    instead of File/Form parameters and enters this after its caller checks, because
    FastAPI reads a form parameter's whole body before any dependency runs; upload_body
    documents its form and form_fields checks its text parts. The checks' reads through the
    request *session* end before the body is read (end_before_waiting), so nothing is held
    while the client sends; the route writes, and holds the company (storing), only after."""
    from fastapi import HTTPException
    from starlette.datastructures import UploadFile

    await end_before_waiting(session, "an upload is read")
    form = await request.form()
    try:
        if required and not isinstance(form.get(field), UploadFile):
            raise HTTPException(status_code=422, detail=t("error.no_file"))
        yield form
    finally:
        await form.close()


def upload_body(fields: type[BaseModel] | None = None, field: str = "file", required: bool = True) -> dict:
    """The OpenAPI request body (``openapi_extra``) of a route that reads its form with
    uploaded_form: the file part *field* plus the text parts *fields* names, as FastAPI
    documents a File/Form route, so API clients and the assistant still see the upload."""
    schema = fields.model_json_schema() if fields is not None else {"type": "object"}
    schema = {**schema, "properties": {field: {"type": "string", "format": "binary"}, **schema.get("properties", {})},
              "required": [*([field] if required else []), *schema.get("required", [])]}
    return {"requestBody": {"required": True, "content": {_MULTIPART: {"schema": schema}}}}


_Fields = TypeVar("_Fields", bound=BaseModel)


def form_fields(form, fields: type[_Fields]) -> _Fields:
    """The text parts of an uploaded_form form checked as *fields*, an empty part taken as
    absent like a FastAPI Form parameter; a part that fails answers 422 as FastAPI would."""
    from fastapi.exceptions import RequestValidationError
    from pydantic import ValidationError

    values = {name: value for name, value in form.items()
              if name in fields.model_fields and isinstance(value, str) and value}
    try:
        return fields.model_validate(values)
    except ValidationError as exc:
        raise RequestValidationError(
            [{**error, "loc": ("body", *error["loc"])} for error in exc.errors(include_url=False)]) from None

# Longest side of the JPEG list thumbnail derived from every image upload.
_THUMB_MAX_SIDE = 160
# Largest image (in pixels) a thumbnail is decoded from; bigger uploads keep their original and
# get no preview, so one oversized upload can never pin the process on decoding it.
_MAX_IMAGE_PIXELS = 40_000_000
_THUMB_MIME = "image/jpeg"

logger = logging.getLogger(__name__)


def infer_attachment_type(mime: str) -> AttachmentType:
    """Infer attachment type from MIME. Returns 'certificate' as default for docs."""
    if mime in _IMAGE_MIMES:
        return "image"
    if mime in _VIDEO_MIMES:
        return "video"
    return "certificate"


# ── StorageBackend protocol ───────────────────────────────────────────────────

class StorageBackend(Protocol):
    async def store(
        self,
        company_id: str,
        att_id: str,
        content: bytes,
        mime: str,
    ) -> str:
        """Persist content and return the public URL."""
        ...

    async def read(self, company_id: str, url: str, max_bytes: int) -> bytes | None:
        """Content this backend stored for ``company_id`` at ``url``, or None."""
        ...

    async def read_stored(self, company_id: str, stored_id: str, mime: str, max_bytes: int) -> bytes | None:
        """Content this backend stored for ``company_id`` under ``stored_id``, or None."""
        ...

    async def size(self, company_id: str, url: str) -> int | None:
        """Size in bytes of the file this backend stored for ``company_id`` at ``url``,
        without reading it, or None."""
        ...

    def chunks(self, company_id: str, url: str, chunk_bytes: int) -> AsyncIterator[bytes]:
        """The file this backend stored for ``company_id`` at ``url``, ``chunk_bytes`` at
        a time, so it is never held whole; nothing for any other URL."""
        ...

    async def delete(self, company_id: str, stored_id: str, mime: str) -> None:
        """Delete the file stored for ``company_id`` under ``stored_id``; one already gone
        counts as deleted. Raises when it cannot delete."""
        ...

    async def delete_company(self, company_id: str) -> None:
        """Delete every file this backend stored for ``company_id``; raises when it cannot."""
        ...


LOCAL_URL_PREFIX = "/static/attachments/"


# ── LocalBackend ──────────────────────────────────────────────────────────────

class LocalBackend:
    """Writes files to <data_dir>/static/attachments/<company_id>/."""

    @property
    def _root(self) -> Path:
        from celerp.config import settings  # lazy: settings not ready at import time
        return settings.data_dir / "static" / "attachments"

    def _company_dir(self, company_id: str) -> Path:
        d = self._root / str(company_id)
        d.mkdir(parents=True, exist_ok=True)
        return d

    async def store(
        self,
        company_id: str,
        att_id: str,
        content: bytes,
        mime: str,
    ) -> str:
        dest_name = f"{att_id}{_stored_extension(mime)}"
        root = self._company_dir(company_id).resolve()
        dest = (root / dest_name).resolve() if is_plain_name(att_id) else None
        if dest is None or dest.parent != root:
            raise Refused("error.attachment_not_found")
        dest.write_bytes(content)
        return f"{LOCAL_URL_PREFIX}{company_id}/{dest_name}"

    async def read(self, company_id: str, url: str, max_bytes: int) -> bytes | None:
        """Read back a file this backend stored for ``company_id``, by its stored URL.

        Any other URL, a missing file, or one larger than ``max_bytes`` yields None."""
        return _read_local(local_attachment_url_path(company_id, url), max_bytes)

    async def read_stored(self, company_id: str, stored_id: str, mime: str, max_bytes: int) -> bytes | None:
        """Read back the file stored under ``stored_id``, or None when there is none."""
        return _read_local(local_attachment_path(company_id, stored_id + _stored_extension(mime)), max_bytes)

    async def size(self, company_id: str, url: str) -> int | None:
        path = local_attachment_url_path(company_id, url)
        return path.stat().st_size if path else None

    async def chunks(self, company_id: str, url: str, chunk_bytes: int) -> AsyncIterator[bytes]:
        path = local_attachment_url_path(company_id, url)
        if path is None:
            return
        with path.open("rb") as fh:
            while chunk := await asyncio.to_thread(fh.read, chunk_bytes):
                yield chunk

    async def delete(self, company_id: str, stored_id: str, mime: str) -> None:
        name = stored_id + _stored_extension(mime)
        if not (is_plain_name(str(company_id)) and is_plain_name(name)):
            raise Refused("error.attachment_not_found")
        await asyncio.to_thread((self._root / str(company_id) / name).unlink, missing_ok=True)

    async def delete_company(self, company_id: str) -> None:
        if not is_plain_name(str(company_id)):
            raise ValueError(f"Invalid company id: {company_id!r}")
        path = self._root / str(company_id)
        if path.exists():
            await asyncio.to_thread(shutil.rmtree, path)


def _landing_dir() -> Path:
    from celerp.config import settings
    return settings.data_dir / "attachments_landing"


def mark_landing(company_id: str) -> None:
    """Durably record that files are about to be stored for a company whose records are not
    committed yet, so they can be found and removed if it never is."""
    if not is_plain_name(company_id):
        raise ValueError(f"Invalid company id: {company_id!r}")
    folder = _landing_dir()
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / company_id, "wb") as fh:
        os.fsync(fh.fileno())
    fsync_dir(folder, strict=True)


def landing_companies() -> list[str]:
    """The companies files were marked as landing for and not yet cleared."""
    folder = _landing_dir()
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


def clear_landing(company_id: str) -> None:
    if is_plain_name(company_id):
        (_landing_dir() / company_id).unlink(missing_ok=True)


def _read_local(path: Path | None, max_bytes: int) -> bytes | None:
    if path is None or path.stat().st_size > max_bytes:
        return None
    return path.read_bytes()


def is_plain_name(name: str) -> bool:
    """A single file name: no separator of either platform, no dot reference, and short
    enough for the file system (255 bytes)."""
    return (bool(name) and name not in (".", "..") and "/" not in name and "\\" not in name
            and len(name.encode()) <= 255)


def company_attachment_dir(company_id: str) -> Path:
    """The local folder that holds a company's attachment files."""
    return LocalBackend()._root / str(company_id)


def local_attachment_path(company_id: str, filename: str) -> Path | None:
    """Resolve a stored attachment to its on-disk path for local delivery.

    Returns the file path only when it exists inside this company's own
    attachment directory. A name carrying a separator or a parent reference, or
    a resolved path that escapes the company directory, yields None so the
    caller serves a 404 rather than another tenant's file. This owns the
    on-disk layout shared with :class:`LocalBackend`.
    """
    if not is_plain_name(filename):
        return None
    root = company_attachment_dir(company_id).resolve()
    target = (root / filename).resolve()
    if target.parent != root or not target.is_file():
        return None
    return target


def local_attachment_url_path(company_id: str, url: str) -> Path | None:
    """On-disk path of a locally stored attachment, from the URL recorded for it.

    Only a URL inside this company's own attachment folder resolves; any other
    URL yields None, so a stored URL can never point a read at another file."""
    prefix = f"static/attachments/{company_id}/"
    rel = str(url or "").lstrip("/")
    if not rel.startswith(prefix):
        return None
    return local_attachment_path(company_id, rel[len(prefix):])


# ── S3Backend ─────────────────────────────────────────────────────────────────

def s3_client(endpoint: str, access_key: str, secret_key: str):
    """Single construction point for the aiobotocore S3 client, returning the
    async context manager that both S3Backend.store and the settings
    connectivity test consume - one place builds the client (DRY). aiobotocore
    is imported lazily so a build without it degrades at the call site instead of
    at import time."""
    import aiobotocore.session  # type: ignore[import]

    session = aiobotocore.session.get_session()
    return session.create_client(
        "s3",
        endpoint_url=endpoint or None,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
    )


_COPY_CHUNK_BYTES = 1024 * 1024


def _object_gone(exc: Exception) -> bool:
    """Whether the storage answered that the object does not exist."""
    return getattr(exc, "response", {}).get("Error", {}).get("Code") in ("NoSuchKey", "404")


class S3Backend:
    """Stores files in S3/R2/DO Spaces/MinIO via aiobotocore."""

    def __init__(self, endpoint: str, bucket: str, access_key: str, secret_key: str) -> None:
        self._endpoint = endpoint
        self._bucket = bucket
        self._access_key = access_key
        self._secret_key = secret_key

    async def store(
        self,
        company_id: str,
        att_id: str,
        content: bytes,
        mime: str,
    ) -> str:
        if not is_plain_name(att_id):
            raise Refused("error.attachment_not_found")
        key = f"attachments/{company_id}/{att_id}{_stored_extension(mime)}"

        async with s3_client(self._endpoint, self._access_key, self._secret_key) as client:
            await client.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=content,
                ContentType=mime,
            )

        return self._public_url(key)

    def _public_url(self, key: str) -> str:
        if self._endpoint:
            # MinIO / DO Spaces / R2 custom endpoint
            base = self._endpoint.rstrip("/")
            return f"{base}/{self._bucket}/{key}"
        # AWS S3
        return f"https://{self._bucket}.s3.amazonaws.com/{key}"

    async def read(self, company_id: str, url: str, max_bytes: int) -> bytes | None:
        """Read back an object this backend stored for ``company_id``, by its public URL.

        Any other URL, or an object larger than ``max_bytes``, yields None."""
        return await self._read_name(company_id, self._name(company_id, url), max_bytes)

    def _name(self, company_id: str, url: str) -> str:
        """The stored name of an object at this company's public URL; "" for any other."""
        base = self._public_url(f"attachments/{company_id}/")
        name = url[len(base):] if url.startswith(base) else ""
        return name if is_plain_name(name) else ""

    async def size(self, company_id: str, url: str) -> int | None:
        name = self._name(company_id, url)
        if not name:
            return None
        async with s3_client(self._endpoint, self._access_key, self._secret_key) as client:
            try:
                resp = await client.head_object(Bucket=self._bucket, Key=f"attachments/{company_id}/{name}")
            except Exception as exc:
                if _object_gone(exc):
                    return None
                raise
        return int(resp.get("ContentLength") or 0)

    async def chunks(self, company_id: str, url: str, chunk_bytes: int) -> AsyncIterator[bytes]:
        name = self._name(company_id, url)
        if not name:
            return
        async with s3_client(self._endpoint, self._access_key, self._secret_key) as client:
            resp = await client.get_object(Bucket=self._bucket, Key=f"attachments/{company_id}/{name}")
            async with resp["Body"] as stream:
                while chunk := await stream.read(chunk_bytes):
                    yield chunk

    async def read_stored(self, company_id: str, stored_id: str, mime: str, max_bytes: int) -> bytes | None:
        """Read back the object stored under ``stored_id``, or None when there is none."""
        return await self._read_name(company_id, stored_id + _stored_extension(mime), max_bytes)

    async def _read_name(self, company_id: str, name: str, max_bytes: int) -> bytes | None:
        if not is_plain_name(name):
            return None
        async with s3_client(self._endpoint, self._access_key, self._secret_key) as client:
            try:
                resp = await client.get_object(Bucket=self._bucket, Key=f"attachments/{company_id}/{name}")
            except Exception as exc:
                if _object_gone(exc):
                    return None
                raise
            if int(resp.get("ContentLength") or 0) > max_bytes:
                return None
            async with resp["Body"] as stream:
                data = await stream.read(max_bytes + 1)
        return data if len(data) <= max_bytes else None

    async def delete(self, company_id: str, stored_id: str, mime: str) -> None:
        name = stored_id + _stored_extension(mime)
        if not is_plain_name(name):
            raise Refused("error.attachment_not_found")
        async with s3_client(self._endpoint, self._access_key, self._secret_key) as client:
            await client.delete_object(Bucket=self._bucket, Key=f"attachments/{company_id}/{name}")

    async def copy_missing(self, dest: Path, companies: set[str]) -> None:
        """Copy the files of *companies* into *dest*, as <company_id>/<name>, except those
        already there or in the local attachment folder. Raises when any cannot be read."""
        local = LocalBackend()._root
        async with s3_client(self._endpoint, self._access_key, self._secret_key) as client:
            listing = {"Bucket": self._bucket, "Prefix": "attachments/"}
            while True:
                page = await client.list_objects_v2(**listing)
                for key in (obj["Key"] for obj in page.get("Contents", [])):
                    parts = key.split("/")[1:]
                    if len(parts) != 2 or not all(map(is_plain_name, parts)):
                        continue  # not a file this backend stored
                    if parts[0] not in companies:
                        continue
                    target = dest.joinpath(*parts)
                    if target.exists() or local.joinpath(*parts).exists():
                        continue
                    try:
                        resp = await client.get_object(Bucket=self._bucket, Key=key)
                    except Exception as exc:
                        if _object_gone(exc):
                            continue  # deleted since it was listed
                        raise
                    target.parent.mkdir(parents=True, exist_ok=True)
                    partial = target.with_name("partial")
                    with partial.open("wb") as fh:
                        async with resp["Body"] as stream:
                            while chunk := await stream.read(_COPY_CHUNK_BYTES):
                                await asyncio.to_thread(fh.write, chunk)
                    partial.replace(target)
                if not page.get("IsTruncated"):
                    return
                listing["ContinuationToken"] = page["NextContinuationToken"]

    async def delete_company(self, company_id: str) -> None:
        if not is_plain_name(str(company_id)):
            raise ValueError(f"Invalid company id: {company_id!r}")
        prefix = f"attachments/{company_id}/"
        async with s3_client(self._endpoint, self._access_key, self._secret_key) as client:
            listing = {"Bucket": self._bucket, "Prefix": prefix}
            while True:
                page = await client.list_objects_v2(**listing)
                keys = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
                if keys:
                    resp = await client.delete_objects(Bucket=self._bucket, Delete={"Objects": keys, "Quiet": True})
                    if resp.get("Errors"):
                        raise OSError(f"{len(resp['Errors'])} stored files could not be deleted")
                if not page.get("IsTruncated"):
                    return
                listing["ContinuationToken"] = page["NextContinuationToken"]


# ── Backend factory ───────────────────────────────────────────────────────────

def _build_backend() -> StorageBackend:
    from celerp.config import settings
    if settings.storage_backend == "s3":
        return S3Backend(
            endpoint=settings.storage_s3_endpoint,
            bucket=settings.storage_s3_bucket,
            access_key=settings.storage_s3_access_key,
            secret_key=settings.storage_s3_secret_key,
        )
    return LocalBackend()


# Module-level singleton — resolved once at import time.
# Tests can monkey-patch this to inject a fake backend.
_backend: StorageBackend = _build_backend()


def get_backend() -> StorageBackend:
    return _backend


# ── Public API ────────────────────────────────────────────────────────────────

def files_in_cloud() -> bool:
    """Whether new files are kept in cloud storage."""
    return isinstance(get_backend(), S3Backend)


class CloudFilesUnreadable(RuntimeError):
    """The files kept in cloud storage could not be copied for a backup."""


async def _companies_here() -> set[str]:
    """The ids of the companies in this database."""
    from sqlalchemy import select

    from celerp.db import get_session_ctx
    from celerp.models.company import Company
    async with get_session_ctx() as session:
        return {str(cid) for cid in await session.scalars(select(Company.id))}


async def copy_cloud_files(dest: Path) -> str | None:
    """Copy the files kept in cloud storage that *dest* does not hold yet, for a backup:
    those of the companies in this database, as other installations may share the storage.
    Returns the start of the URLs records keep for them (restored files are local:
    ``LOCAL_URL_PREFIX``), or None when files are only stored locally."""
    if not files_in_cloud():
        return None
    backend, companies = get_backend(), await _companies_here()
    try:
        await backend.copy_missing(dest, companies)
    except Exception as exc:
        if getattr(exc, "errno", None) == errno.ENOSPC:
            raise
        logger.warning("Files in cloud storage could not be copied for the backup", exc_info=True)
        raise CloudFilesUnreadable(t("error.backup_cloud_files_unreadable")) from exc
    return backend._public_url("attachments/")


async def text_columns(session) -> list:
    """(table, column, type) of every column that can hold the address of an attachment."""
    import sqlalchemy as sa

    return (await session.execute(sa.text(
        "SELECT c.table_name, c.column_name, c.data_type FROM information_schema.columns c "
        "JOIN information_schema.tables t USING (table_schema, table_name) "
        "WHERE c.table_schema = current_schema() AND t.table_type = 'BASE TABLE' "
        "AND c.is_generated = 'NEVER' "
        "AND c.data_type IN ('json', 'jsonb', 'text', 'character varying')"))).all()


async def cloud_files_left_out(copied: str | None) -> bool:
    """Whether a record leads to an attachment of a company in this database that is neither on
    this computer nor among the files copied for a backup. *copied* is what ``copy_cloud_files``
    returned: the records are asked, as files stay in cloud storage when new ones are kept elsewhere."""
    import sqlalchemy as sa

    from celerp.db import get_session_ctx

    here = [LOCAL_URL_PREFIX, *([copied] if copied else [])]
    reached = "".join(f"(?<!{re.escape(start.removesuffix('/attachments/'))})" for start in here)
    address = f"{reached}/attachments/({'|'.join(sorted(await _companies_here()))})/"
    async with get_session_ctx() as session:
        quote = session.get_bind().dialect.identifier_preparer.quote
        for table, column, _kind in await text_columns(session):
            if await session.scalar(
                    sa.text(f"SELECT EXISTS (SELECT 1 FROM {quote(table)} "
                            f"WHERE CAST({quote(column)} AS text) ~ :address)"), {"address": address}):
                return True
    return False


async def delete_company_files(company_id: str) -> None:
    """Delete every attachment file stored for a company, wherever it was stored:
    the configured backend and, when that is a cloud backend, the local attachment
    folder that holds files stored before it was configured. Raises when any
    backend cannot delete."""
    backends = [get_backend()]
    if not isinstance(backends[0], LocalBackend):
        backends.append(LocalBackend())
    for backend in backends:
        await backend.delete_company(company_id)


async def delete_stored_file(company_id: str, stored_id: str, mime: str) -> None:
    """Delete one stored file and its list thumbnail, from the configured backend and from the
    local folder, which holds restored files and those kept before cloud storage was set up.
    Files already gone count as deleted. Raises when a backend cannot delete."""
    for backend in (get_backend(), LocalBackend()):
        await backend.delete(company_id, stored_id, mime)
        await backend.delete(company_id, thumbnail_id(stored_id), _THUMB_MIME)


async def store_upload(
    company_id: str,
    file: UploadFile,
    attachment_type: AttachmentType | None = None,
) -> dict:
    """Save an uploaded file; return attachment metadata dict.

    If attachment_type is provided, it overrides MIME-based inference.
    Callers pass attachment_type="view_360" for 360 images uploaded as image/jpeg.
    """
    content = await file.read()
    return await store_file(company_id, content, file.filename, upload_mime(file), attachment_type)


def upload_mime(file: UploadFile) -> str:
    """The content type an upload is stored as: the one it was sent with, else (nothing
    sent, or only the generic binary type) the one its name implies, else the generic
    binary type the allowlist refuses."""
    sent = (file.content_type or "").split(";", 1)[0].strip().lower()
    sent = {"image/x-png": "image/png", "image/jpg": "image/jpeg",
            "image/pjpeg": "image/jpeg"}.get(sent, sent)
    if sent and sent != "application/octet-stream":
        return sent
    return mimetypes.guess_type(file.filename or "")[0] or "application/octet-stream"


async def store_file(
    company_id: str,
    content: bytes,
    filename: str | None,
    mime: str,
    attachment_type: AttachmentType | None = None,
    *,
    att_id: str | None = None,
) -> dict:
    """Save file content of an allowed type and size; return attachment metadata dict.

    The file is stored under ``att_id`` when the caller derives one, so storing the same
    file again overwrites it rather than adding a copy; otherwise under a new random id.
    Raises ValueError for a file over the size limit or of a type outside the allowlist.
    """
    check_file_size(len(content))
    if not content:
        raise Refused("auth.file_empty")
    if not accepts_mime(mime):
        raise Refused("error.file_type_unsupported", mime=mime)

    att_type: AttachmentType = attachment_type or infer_attachment_type(mime)
    att_id = att_id or str(uuid.uuid4())
    filename = filename or f"file_{att_id}"

    url = await get_backend().store(company_id, att_id, content, mime)

    meta = {
        "id": att_id,
        "type": att_type,
        "filename": filename,
        "url": url,
        "size": len(content),
        "mime": mime,
    }
    # The preview is best effort: the original is stored and returned whatever happens to
    # the thumbnail, so a failed derivative never turns a completed upload into an error.
    thumb = await asyncio.to_thread(make_thumbnail, content, mime)
    if thumb is not None:
        try:
            await get_backend().store(company_id, thumbnail_id(att_id), thumb, _THUMB_MIME)
        except Exception:
            logger.warning("thumbnail store failed for attachment %s", att_id)
    return meta


class CompanyGone(HTTPException):
    """The company was deleted before its file could be stored."""

    def __init__(self) -> None:
        from celerp.accounting_roles import catalog_refusal

        super().__init__(status_code=404, detail=catalog_refusal("posting.company_not_found"))


class CompanyFiles:
    """The files stored for one company inside ``storing()``."""

    def __init__(self, company_id: str) -> None:
        self.company_id = str(company_id)
        self._stored: dict[str, str] = {}

    async def file(self, content: bytes, filename: str | None, mime: str,
                   attachment_type: AttachmentType | None = None, *, att_id: str | None = None) -> dict:
        """Store file content as ``store_file`` does; returns its attachment metadata."""
        meta = await store_file(self.company_id, content, filename, mime, attachment_type, att_id=att_id)
        self._stored[meta["id"]] = meta["mime"]
        return meta

    async def upload(self, file: UploadFile, attachment_type: AttachmentType | None = None) -> dict:
        """Store an uploaded file as ``store_upload`` does; returns its attachment metadata."""
        meta = await store_upload(self.company_id, file, attachment_type)
        self._stored[meta["id"]] = meta["mime"]
        return meta

    async def discard(self, meta: dict) -> None:
        """Delete a file stored in this block that will not be attached, with its thumbnail."""
        mime = self._stored.pop(meta["id"], None)
        if mime is None:
            return
        try:
            await delete_stored_file(self.company_id, meta["id"], mime)
        except Exception:
            logger.warning("could not delete unattached file %s", meta["id"])

    async def discard_all(self) -> None:
        for file_id, mime in list(self._stored.items()):
            await self.discard({"id": file_id, "mime": mime})


@asynccontextmanager
async def storing(session: AsyncSession, company_id) -> AsyncIterator[CompanyFiles]:
    """Store files for a company and record them in one unit, committed on leaving the block.

    The company is held from before the first file is stored until the commit, so a company
    reset either waits and then deletes the files with the company, or has already deleted
    the company and nothing is stored (``CompanyGone``). When the block fails, every file
    stored in it is deleted again, thumbnail included. When the commit reports a failure,
    the files are deleted only once the database confirms the transaction did not land: a
    commit can land before its error arrives, leaving records that point at the files."""
    if not await hold_company(session, company_id):
        raise CompanyGone()
    files = CompanyFiles(company_id)
    try:
        yield files
    except BaseException:
        await session.rollback()
        await files.discard_all()
        raise
    xact = await session.scalar(text("SELECT pg_current_xact_id()::text"))
    try:
        await session.commit()
    except BaseException:
        try:
            landed = await _commit_landed(session.bind, xact)
        except Exception:
            logger.warning("could not tell whether the commit storing files for company %s landed",
                           company_id)
            landed = True
        if not landed:
            await files.discard_all()
        raise


async def _commit_landed(engine, xact: str) -> bool:
    """Whether transaction ``xact`` committed, read on a fresh connection. A transaction
    still in progress counts as landed, since it may yet commit."""
    async with engine.connect() as conn:
        status = await conn.scalar(text("SELECT pg_xact_status(CAST(CAST(:x AS text) AS xid8))"), {"x": xact})
    return status != "aborted"


# Entity type -> the event that attaches a stored file to one entity of that type.
FILE_ATTACHED_EVENTS = {
    "contact": "crm.contact.file_attached",
    "doc": "doc.file_attached",
    "list": "list.file_attached",
    "item": "item.file.attached",
}


def register_file_attached_event(entity_type: str, event_type: str) -> None:
    """Let a module's entity type hold files: ``event_type`` attaches one to it.

    A type already registered is refused, so a module never redirects another's files."""
    if entity_type in FILE_ATTACHED_EVENTS and FILE_ATTACHED_EVENTS[entity_type] != event_type:
        raise ValueError(f"Files on {entity_type!r} are already attached by {FILE_ATTACHED_EVENTS[entity_type]!r}.")
    FILE_ATTACHED_EVENTS[entity_type] = event_type


def item_file_role(
    existing_files: list[dict], mime: str, *, as_hero: bool = False, document_tag: str | None = None
) -> tuple[bool, str | None]:
    """Whether a file attached to an item becomes its hero, and the tag it carries.

    An image becomes the hero when the item has none yet, or when ``as_hero`` asks for it
    to replace the current one. An untagged image is tagged as a product image."""
    is_image = mime.startswith("image/")
    has_hero = any(f.get("is_hero") for f in existing_files)
    if document_tag is None and is_image:
        document_tag = "product_images"
    return is_image and (as_hero or not has_hero), document_tag


@asynccontextmanager
async def discarded_if_refused(company_id, meta: dict):
    """Delete the stored file (``meta`` from store_file) again if the block recording it fails.

    Every path that stores a file and then records it runs the recording inside this, so
    a refused or failed recording never leaves a stored file that nothing points to."""
    try:
        yield
    except BaseException:
        try:
            await delete_stored_file(str(company_id), meta["id"], meta["mime"])
        except Exception:
            logger.warning("could not delete stored file %s after its attachment was refused", meta["id"])
        raise


async def attach_file(
    session: AsyncSession,
    company_id,
    entity_type: str,
    entity_id: str,
    meta: dict,
    actor_id,
    *,
    source: str = "api",
    idempotency_key: str | None = None,
    document_tag: str | None = None,
    is_hero: bool | None = None,
    description: str | None = None,
    metadata_: dict | None = None,
    remote: dict | None = None,
):
    """Attach a stored file (``meta`` from store_file) to one contact, document or item.
    ``remote`` records the platform file it was pulled from ({platform: {id, src, store}}).

    Returns the ledger entry of the file-attached event. When the attachment is refused
    (the record is gone), the stored file is deleted again (discarded_if_refused)."""
    data = {
        "entity_id": entity_id,
        "entity_type": entity_type,
        "file_id": meta["id"],
        "filename": meta["filename"],
        "mime": meta["mime"],
        "size": meta["size"],
        "url": meta.get("url", ""),
        "document_tag": document_tag,
        "description": description,
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
    }
    if is_hero is not None:
        data["is_hero"] = is_hero
    if remote is not None:
        data["remote"] = remote
    async with discarded_if_refused(company_id, meta):
        return await emit_event(
            session,
            company_id=company_id,
            entity_id=entity_id,
            entity_type=entity_type,
            event_type=FILE_ATTACHED_EVENTS[entity_type],
            data=data,
            actor_id=actor_id,
            location_id=None,
            source=source,
            idempotency_key=idempotency_key or str(uuid.uuid4()),
            metadata_=metadata_ or {},
        )


def thumbnail_id(att_id: str) -> str:
    """Storage id of the list thumbnail derived from attachment ``att_id``."""
    return f"{att_id}_thumb"


def make_thumbnail(content: bytes, mime: str) -> bytes | None:
    """Return a JPEG thumbnail (longest side ``_THUMB_MAX_SIDE``) or None.

    None for non-image mimes, for images above ``_MAX_IMAGE_PIXELS`` and for bytes
    Pillow cannot decode: the original upload is kept either way and the list simply
    shows no preview. Pillow decodes synchronously; callers on the event loop run this
    in a thread.
    """
    if mime not in _IMAGE_MIMES:
        return None
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(content)) as im:
            if im.width * im.height > _MAX_IMAGE_PIXELS:
                logger.warning("thumbnail skipped: %sx%s image exceeds the pixel limit", im.width, im.height)
                return None
            # JPEG decodes straight to a reduced size; other formats ignore the hint.
            im.draft("RGB", (_THUMB_MAX_SIDE, _THUMB_MAX_SIDE))
            im.load()
            # Honour the camera orientation tag so a portrait photo previews upright.
            im = ImageOps.exif_transpose(im) or im
            if im.mode in ("RGBA", "LA", "P"):
                rgba = im.convert("RGBA")
                flat = Image.new("RGB", rgba.size, (255, 255, 255))
                flat.paste(rgba, mask=rgba.getchannel("A"))
                im = flat
            elif im.mode != "RGB":
                im = im.convert("RGB")
            im.thumbnail((_THUMB_MAX_SIDE, _THUMB_MAX_SIDE))
            out = io.BytesIO()
            im.save(out, format="JPEG", quality=82, optimize=True)
            return out.getvalue()
    except Exception:
        logger.warning("thumbnail generation failed for %s upload", mime)
        return None


# Thumbnails are made on request at most this many at a time per process, so a list page full
# of older images cannot hold several full-size originals in memory at once. Further views
# wait their turn; one that waits too long gets no preview this time.
_MAX_THUMBNAIL_JOBS = 2
_THUMBNAIL_JOB_WAIT_S = 60
_ORIGINAL_READ_TIMEOUT_S = 15
_thumbnail_jobs = 0


def _backend_holding(url: str) -> StorageBackend:
    """The backend that stored the file at ``url``: cloud URLs belong to the configured
    backend, anything else to the local attachment folder."""
    return get_backend() if url.startswith(("http://", "https://")) else LocalBackend()


def company_file_name(company_id, url) -> str | None:
    """The stored file name when ``url`` is a file stored for this company by any backend,
    otherwise None."""
    if not isinstance(url, str) or not url.startswith(("/", "http://", "https://")):
        return None
    marker = f"attachments/{company_id}/"
    at = url.find(marker)
    if at < 0 or (at and url[at - 1] != "/"):
        return None
    name = url[at + len(marker):]
    return name if is_plain_name(name) else None


async def read_company_file(company_id, url: str, max_bytes: int) -> bytes | None:
    """Content of a file stored for this company, read through the backend holding it;
    None when it is missing or larger than ``max_bytes``."""
    return await _backend_holding(url).read(str(company_id), url, max_bytes)


async def company_file_size(company_id, url: str) -> int | None:
    """Size of a file stored for this company, without reading it; None when missing."""
    return await _backend_holding(url).size(str(company_id), url)


def company_file_chunks(company_id, url: str, chunk_bytes: int) -> AsyncIterator[bytes]:
    """A file stored for this company, ``chunk_bytes`` at a time."""
    return _backend_holding(url).chunks(str(company_id), url, chunk_bytes)


async def store_company_file(company_id, name: str, content: bytes) -> str:
    """Store ``content`` for this company under the stored file name ``name`` through the
    configured backend; returns the new URL. Raises ValueError when ``name`` does not end in
    the stored extension of an allowed type."""
    mime = stored_file_type(name)
    if mime is None:
        raise Refused("error.file_type_unsupported", mime=name)
    return await get_backend().store(str(company_id), name.rpartition(".")[0], content, mime)


_MISSING_PREFIX = "missing-"


def missing_file_url(company_id) -> str:
    """The URL recorded for a file whose contents did not come with the company's records.
    It names no stored file, so opening it says the file is missing."""
    return f"{LOCAL_URL_PREFIX}{company_id}/{_MISSING_PREFIX}{uuid.uuid4().hex}"


def is_missing_file(url) -> bool:
    return (isinstance(url, str) and url.startswith(LOCAL_URL_PREFIX)
            and url.rpartition("/")[2].startswith(_MISSING_PREFIX))


async def get_or_create_thumbnail(session: AsyncSession, company_id: str, attachment: dict) -> bytes | None:
    """Return the list thumbnail bytes of a stored image attachment, or None.

    The thumbnail is read from the backend that holds the original, under the id derived
    from the attachment, so no recorded URL is ever followed. An image stored before
    thumbnails existed gets one made from its original and stored on first request.
    None, storing nothing, when the file is not an image, its original is not this
    company's, the read fails or times out, the original does not decode, the thumbnail
    cannot be stored, or no slot frees up in time. Views never change the item.
    """
    global _thumbnail_jobs
    att_id = str(attachment.get("id") or "")
    mime = attachment.get("mime")
    if mime not in _IMAGE_MIMES or not is_plain_name(att_id):
        return None
    backend = _backend_holding(str(attachment.get("url") or ""))
    try:
        existing = await backend.read_stored(company_id, thumbnail_id(att_id), _THUMB_MIME, MAX_FILE_BYTES)
    except Exception:
        logger.warning("thumbnail read failed for attachment %s", att_id)
        return None
    if existing is not None:
        return existing
    deadline = time.monotonic() + _THUMBNAIL_JOB_WAIT_S
    while _thumbnail_jobs >= _MAX_THUMBNAIL_JOBS:
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(0.25)
    _thumbnail_jobs += 1
    try:
        content = await asyncio.wait_for(
            backend.read(company_id, str(attachment.get("url") or ""), MAX_FILE_BYTES),
            _ORIGINAL_READ_TIMEOUT_S,
        )
        if content is None:
            return None
        thumb = await asyncio.to_thread(make_thumbnail, content, mime)
        if thumb is None:
            return None
        # Held from the store to the end of the caller's transaction, like every company file.
        if not await hold_company(session, company_id):
            return None
        await backend.store(company_id, thumbnail_id(att_id), thumb, _THUMB_MIME)
        return thumb
    except Exception:
        logger.warning("thumbnail generation failed for attachment %s", att_id)
        return None
    finally:
        _thumbnail_jobs -= 1


def merge_attachments(existing: list[dict], new_entry: dict) -> list[dict]:
    """Add or replace attachment by id."""
    updated = [a for a in existing if a.get("id") != new_entry["id"]]
    updated.append(new_entry)
    return updated


def remove_attachment(existing: list[dict], att_id: str) -> list[dict]:
    return [a for a in existing if a.get("id") != att_id]


def resolve_preview_image_id(
    existing_preview: str | None,
    attachments: list[dict],
    removed_id: str | None = None,
) -> str | None:
    """Return the preview_image_id to store after an attachment change.

    - If existing_preview refers to a still-valid image attachment, keep it.
    - If it was removed, fall back to the first remaining image.
    - If there are no image attachments, return None.
    """
    images = [a for a in attachments if a.get("type") == "image"]
    if not images:
        return None
    if existing_preview and existing_preview != removed_id:
        if any(a["id"] == existing_preview for a in images):
            return existing_preview
    return images[0]["id"]
