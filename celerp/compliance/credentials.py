# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The compliance credential store: a company's authority credentials as AES-GCM ciphertext
under a 32-byte key in ``data_dir/compliance.key``, outside the database and the backup file
list. A row is shown by label and fingerprint only and never logged. A module holds only the
handle; ``celerp.modules.api.credential(handle)`` answers inside the ``scope`` core opens for
one operation of that company and module, from the rows as this process last loaded or wrote
them (``load`` before each scope)."""
from __future__ import annotations

import contextvars
import hashlib
import os
import secrets
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import KeyedRefusal
from celerp.config import settings
from celerp.models.compliance import ComplianceCredentialRow

KEY_BYTES = 32
NONCE_BYTES = 12
SECRET_MAX_BYTES = 64 * 1024
LABEL_MAX = 100
# The slot kinds whose module sends to an authority or signs records, so takes a credential.
CREDENTIAL_KINDS = ("authority_transport", "record_chain")


class CredentialKeyError(KeyedRefusal):
    """The key file is unreadable or not 32 bytes: no credential is stored or sent."""

    def __init__(self):
        super().__init__("compliance.err_key_unreadable")


class CredentialUnavailable(Exception):
    """A credential asked for outside its operation's scope, for another company or module,
    ended, or no longer readable. The text names the handle, never the secret."""


@dataclass(frozen=True)
class _Row:
    company_id: str
    module: str
    ciphertext: bytes
    nonce: bytes


# handle -> the live row as this process last loaded or wrote it.
_ROWS: dict[str, _Row] = {}
_SCOPE: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar("compliance_scope", default=None)


def key_path() -> Path:
    return Path(settings.data_dir) / "compliance.key"


def _create_key(path: Path) -> None:
    """Write a new key to a 0600 temporary file and link it into place, so two processes
    starting at once leave one file: the loser's link fails and it reads the winner's."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".compliance.key.")
    try:
        os.write(fd, os.urandom(KEY_BYTES))
        os.fsync(fd)
        os.close(fd)
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass
    finally:
        os.unlink(tmp)


def load_key(create: bool = True) -> bytes | None:
    """The key, created on first use when ``create``; None when absent and not created.
    Raises CredentialKeyError when the file cannot be read or is not 32 bytes."""
    path = key_path()
    try:
        if not path.exists():
            if not create:
                return None
            _create_key(path)
        key = path.read_bytes()
    except OSError:
        raise CredentialKeyError() from None
    if len(key) != KEY_BYTES:
        raise CredentialKeyError()
    return key


def fingerprint(secret: bytes) -> str:
    return hashlib.sha256(secret).hexdigest()[:16]


def _aad(company_id, module: str, handle: str) -> bytes:
    """Binds a ciphertext to its row, so one row's ciphertext never decrypts as another's."""
    return f"{company_id}:{module}:{handle}".encode()


def _seal(row: ComplianceCredentialRow, secret: bytes) -> None:
    nonce = os.urandom(NONCE_BYTES)
    row.ciphertext = AESGCM(load_key()).encrypt(nonce, secret, _aad(row.company_id, row.module, row.handle))
    row.nonce = nonce
    row.fingerprint = fingerprint(secret)


def _open(key: bytes | None, company_id, module: str, handle: str, ciphertext: bytes, nonce: bytes) -> bytes | None:
    """The secret, or None when the key is absent or another key sealed it."""
    if key is None:
        return None
    try:
        return AESGCM(key).decrypt(bytes(nonce), bytes(ciphertext), _aad(company_id, module, handle))
    except InvalidTag:
        return None


def _remember(row: ComplianceCredentialRow) -> None:
    if row.ended_at is None:
        _ROWS[row.handle] = _Row(str(row.company_id), row.module, bytes(row.ciphertext), bytes(row.nonce))
    else:
        _ROWS.pop(row.handle, None)


def as_json(row: ComplianceCredentialRow) -> dict:
    return {"handle": row.handle, "label": row.label, "fingerprint": row.fingerprint, "module": row.module,
            "created_at": row.created_at.isoformat()}


async def _live(session: AsyncSession, company_id, handle: str | None = None) -> list[ComplianceCredentialRow]:
    q = select(ComplianceCredentialRow).where(ComplianceCredentialRow.company_id == company_id,
                                              ComplianceCredentialRow.ended_at.is_(None))
    if handle is not None:
        q = q.where(ComplianceCredentialRow.handle == handle)
    return list((await session.execute(q.order_by(ComplianceCredentialRow.created_at.desc()))).scalars())


async def get(session: AsyncSession, company_id, handle: str) -> ComplianceCredentialRow | None:
    """The company's live credential ``handle``, or None (another company's reads as none)."""
    rows = await _live(session, company_id, handle)
    return rows[0] if rows else None


async def listing(session: AsyncSession, company_id) -> list[dict]:
    """The company's live credentials, newest first, each with its ``status``: None when it
    decrypts, else the reason it cannot be used ("Re-enter this credential" or the key file)."""
    from ui.i18n import t

    try:
        key, key_problem = load_key(create=False), None
    except CredentialKeyError as exc:
        key, key_problem = None, str(exc)
    out = []
    for row in await _live(session, company_id):
        readable = _open(key, row.company_id, row.module, row.handle, row.ciphertext, row.nonce) is not None
        out.append({**as_json(row), "status": None if readable else key_problem or t("compliance.credential_reenter")})
    return out


async def readable_handle(session: AsyncSession, company_id, module: str) -> str | None:
    """The handle of the company's newest live credential of ``module`` that decrypts, None
    when it has none or the key file cannot be read."""
    try:
        key = load_key(create=False)
    except CredentialKeyError:
        return None
    for row in await _live(session, company_id):
        if row.module == module and _open(key, row.company_id, row.module, row.handle, row.ciphertext,
                                          row.nonce) is not None:
            return row.handle
    return None


async def store(session: AsyncSession, company_id, *, module: str, label: str, secret: bytes) -> dict:
    row = ComplianceCredentialRow(company_id=company_id, module=module, label=label,
                                  handle="cred_" + secrets.token_hex(16), created_at=datetime.now(timezone.utc))
    _seal(row, secret)
    session.add(row)
    await session.flush()
    _remember(row)
    return as_json(row)


async def replace(session: AsyncSession, row: ComplianceCredentialRow, *, secret: bytes,
                  label: str | None = None) -> dict:
    """New ciphertext, nonce and fingerprint under the same handle, so an open operation uses
    the new secret at its next call."""
    _seal(row, secret)
    if label:
        row.label = label
    await session.flush()
    _remember(row)
    return as_json(row)


async def end(session: AsyncSession, row: ComplianceCredentialRow) -> None:
    """Delete the credential: its secret is overwritten with nothing; the row stays as the
    record of what was stored, by label and fingerprint."""
    row.ended_at = datetime.now(timezone.utc)
    row.ciphertext = row.nonce = b""
    await session.flush()
    _remember(row)


async def load(session: AsyncSession, company_id, module: str) -> None:
    """Refresh this process's rows of the company's module from the database, before a scope."""
    for handle in [h for h, r in _ROWS.items() if r.company_id == str(company_id) and r.module == module]:
        del _ROWS[handle]
    for row in await _live(session, company_id):
        if row.module == module:
            _remember(row)


@contextmanager
def scope(company_id, module: str):
    """The one operation's scope in which ``credential`` answers for that company and module."""
    token = _SCOPE.set((str(company_id), module))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def credential(handle: str) -> bytes:
    """The secret of ``handle`` inside a scope of its company and module. Raises
    CredentialUnavailable otherwise, or CredentialKeyError when the key file cannot be read."""
    from ui.i18n import t

    current, row = _SCOPE.get(), _ROWS.get(handle)
    if current is None or row is None or (row.company_id, row.module) != current:
        raise CredentialUnavailable(f"Credential {handle} is not available to this operation")
    secret = _open(load_key(create=False), row.company_id, row.module, handle, row.ciphertext, row.nonce)
    if secret is None:
        raise CredentialUnavailable(f"{handle}: {t('compliance.credential_reenter')}")
    return secret
