# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Tables of tax authority compliance: the credentials a compliance module uses, stored as
ciphertext under a key file outside the database (celerp/compliance/credentials.py)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import sqlalchemy as sa
from sqlalchemy import DateTime, ForeignKey, LargeBinary, String
from sqlalchemy.orm import Mapped, mapped_column

from celerp.models.base import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ComplianceCredentialRow(Base):
    """One credential of a company's compliance module. A module holds only the handle; the
    secret is AES-GCM ciphertext with its nonce, shown by label and fingerprint only. A replace
    rewrites ciphertext, nonce and fingerprint under the same handle; ``ended_at`` set means
    the credential was deleted."""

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
