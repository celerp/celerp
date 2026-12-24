# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import sqlalchemy as sa
from sqlalchemy import Boolean, DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from celerp.models.base import Base


class Company(Base):
    __tablename__ = "companies"

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    slug: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    settings: Mapped[dict] = mapped_column(sa.JSON, default=dict, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=sa.true())
    # Set only by migration provisioning and cleared by finalize: a staged company's own
    # tokens reach the migration routes and nothing else (celerp.services.auth).
    is_migration_staged: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa.false(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class Location(Base):
    __tablename__ = "locations"
    __table_args__ = (
        UniqueConstraint("company_id", "name", name="uq_location_company_name"),
        # At most one default location per company; make_default_location moves it.
        sa.Index("uq_location_one_default", "company_id", unique=True,
                 postgresql_where=sa.text("is_default"), sqlite_where=sa.text("is_default")),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("companies.id"), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    type: Mapped[str] = mapped_column(String(64), nullable=False)
    address: Mapped[dict | None] = mapped_column(sa.JSON, nullable=True)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class WorkCenter(Base):
    """An operational manufacturing station (Bench, Polishing, Oven) - master data like Location.

    Optionally carries a WIP location, an hourly labor rate and a capacity (capacity is reserved for
    later scheduling work). Runs may reference a work centre via work_center_id.

    hours_per_day is the working day length used to turn daily labour into hours; the
    company's default centre supplies it to the To-Make board. A partial unique index
    keeps at most one default centre per company.
    """
    __tablename__ = "work_centers"
    __table_args__ = (
        UniqueConstraint("company_id", "name", name="uq_work_center_company_name"),
        sa.Index("uq_work_center_one_default", "company_id",
                 unique=True, postgresql_where=sa.text("is_default"), sqlite_where=sa.text("is_default")),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("companies.id"), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    wip_location_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid(as_uuid=True), nullable=True)
    labor_rate: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    capacity: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    hours_per_day: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        sa.Index(
            "uq_users_install_owner_true", "is_install_owner", unique=True,
            postgresql_where=sa.text("is_install_owner IS TRUE"),
            sqlite_where=sa.text("is_install_owner IS TRUE"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(320), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    auth_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_install_owner: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default=sa.false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
