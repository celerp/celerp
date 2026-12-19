# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Tables of tax authority compliance: the credentials a compliance module uses, stored as
ciphertext under a key file outside the database (celerp/compliance/credentials.py), the
approval trail of the module version each taxpayer runs (celerp/compliance/records.py), and
the statutory operations sent to the tax authority (celerp/compliance/operations.py)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import sqlalchemy as sa
from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, LargeBinary, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from celerp.models.base import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ComplianceCredentialRow(Base):
    """One credential of a company's compliance module. A module holds only the handle; the
    secret is AES-GCM ciphertext with its nonce, shown by label and fingerprint only. A replace
    rewrites ciphertext, nonce and fingerprint under the same handle; ``ended_at`` set means
    the credential was deleted: its ciphertext and nonce are emptied and the row stays."""

    __tablename__ = "compliance_credentials"

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(as_uuid=True), ForeignKey("companies.id"), nullable=False,
                                                  index=True)
    module: Mapped[str] = mapped_column(String(100), nullable=False)
    handle: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    label: Mapped[str] = mapped_column(String(100), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(16), nullable=False)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False,
                                                 server_default=sa.func.now())
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ComplianceRecordRow(Base):
    """One record of the approval trail: ``evidence`` (the fiscal check's comparison),
    ``approval`` (the approved baseline), ``classification``, ``submission`` and
    ``authorization``. Rows are only ever added; a later row supersedes an earlier one."""

    __tablename__ = "compliance_records"

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(as_uuid=True), ForeignKey("companies.id"), nullable=False,
                                                  index=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    module: Mapped[str] = mapped_column(String(100), nullable=False)
    module_version: Mapped[str] = mapped_column(String(50), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    actor: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False,
                                                 server_default=sa.func.now())


class StatutoryOperationRow(Base):
    """One state of a statutory operation (an issue, void, return or delivery sent to the tax
    authority). Rows are only ever added: ``seq`` 1 opens the operation as ``pending`` and
    holds its idempotency key, what it submits (``request``, frozen, with ``request_digest`` its
    SHA-256) and its link in the company's record chain of the series
    (``prev_hash``, ``record_hash``, ``signature``); each change adds the next ``seq``, and the
    newest row is the operation's state. One a restored copy carries from its backup opens as
    ``outcome_unknown`` and is no link of the chain (``operations.carry_operation``)."""

    __tablename__ = "statutory_operations"
    __table_args__ = (
        sa.UniqueConstraint("operation_id", "seq", name="uq_statutory_operations_seq"),
        sa.Index("uq_statutory_operations_idempotency", "company_id", "idempotency_key", unique=True,
                 postgresql_where=sa.text("seq = 1"), sqlite_where=sa.text("seq = 1")),
    )

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    company_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(as_uuid=True), ForeignKey("companies.id"), nullable=False,
                                                  index=True)
    operation_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    document_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    series: Mapped[str] = mapped_column(String(100), nullable=False)
    number: Mapped[str] = mapped_column(String(100), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    request: Mapped[str | None] = mapped_column(Text, nullable=True)
    request_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    response: Mapped[str | None] = mapped_column(Text, nullable=True)
    authority_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    prev_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    record_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    signature: Mapped[str | None] = mapped_column(String(128), nullable=True)
    module: Mapped[str] = mapped_column(String(100), nullable=False)
    module_version: Mapped[str] = mapped_column(String(50), nullable=False)
    actor: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False,
                                                 server_default=sa.func.now())
