# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Statutory operations, compliance credentials and compliance records; per-period counters

Revision ID: v3q7c9s1o2p4
Revises: u2n6p8r4s1t3
Create Date: 2026-12-03

Three tables rows are only ever added to: each state of an operation sent to the tax authority,
the encrypted credentials a compliance module signs or sends with, and the approval records the
fiscal check reads. Each company's document counters move to per-period counters
(celerp/services/counter_upgrade.py); a run after the move writes nothing. Settings are read as
text and written back through the json text helpers, so a SQL_ASCII database upgrades the same
as a UTF8 one. A downgrade is refused while compliance records exist.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from celerp.migrations._locks import lock_tables
from celerp.services.counter_upgrade import (
    downgrade_counters_connection, downgrade_refusal_connection, upgrade_counters_connection,
)

revision = "v3q7c9s1o2p4"
down_revision = "u2n6p8r4s1t3"
branch_labels = None
depends_on = None


def _company() -> sa.Column:
    return sa.Column("company_id", sa.Uuid(as_uuid=True), sa.ForeignKey("companies.id"), nullable=False)


def _created_at() -> sa.Column:
    return sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


TABLES = ("statutory_operations", "compliance_credentials", "compliance_records")


def upgrade() -> None:
    """Creates each table a startup from the current model has not already created, then moves
    the counters. The table DDL stays in this body: the auto-stamp walker reads it from here."""
    present = set(sa.inspect(op.get_bind()).get_table_names())
    if "statutory_operations" not in present:
        op.create_table(
            "statutory_operations",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            _company(),
            sa.Column("operation_id", sa.String(64), nullable=False),
            sa.Column("seq", sa.Integer(), nullable=False),
            sa.Column("document_id", sa.String(255), nullable=False),
            sa.Column("series", sa.String(100), nullable=False),
            sa.Column("number", sa.String(100), nullable=False),
            sa.Column("kind", sa.String(20), nullable=False),
            sa.Column("state", sa.String(20), nullable=False),
            sa.Column("idempotency_key", sa.String(64), nullable=False),
            sa.Column("request", sa.Text, nullable=True),
            sa.Column("request_digest", sa.String(64), nullable=True),
            sa.Column("response", sa.Text(), nullable=True),
            sa.Column("authority_ref", sa.String(255), nullable=True),
            sa.Column("prev_hash", sa.String(64), nullable=True),
            sa.Column("record_hash", sa.String(64), nullable=True),
            sa.Column("signature", sa.String(128), nullable=True),
            sa.Column("module", sa.String(100), nullable=False),
            sa.Column("module_version", sa.String(50), nullable=False),
            sa.Column("actor", sa.String(100), nullable=True),
            _created_at(),
            sa.UniqueConstraint("operation_id", "seq", name="uq_statutory_operations_seq"),
        )
        op.create_index("ix_statutory_operations_company_id", "statutory_operations", ["company_id"])
        op.create_index("ix_statutory_operations_operation_id", "statutory_operations", ["operation_id"])
        op.create_index("ix_statutory_operations_document_id", "statutory_operations", ["document_id"])
        op.create_index("uq_statutory_operations_idempotency", "statutory_operations",
                        ["company_id", "idempotency_key"], unique=True, postgresql_where=sa.text("seq = 1"))
    if "compliance_credentials" not in present:
        op.create_table(
            "compliance_credentials",
            sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
            _company(),
            sa.Column("module", sa.String(100), nullable=False),
            sa.Column("handle", sa.String(64), nullable=False, unique=True),
            sa.Column("label", sa.String(100), nullable=False),
            sa.Column("fingerprint", sa.String(16), nullable=False),
            sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
            sa.Column("nonce", sa.LargeBinary(), nullable=False),
            _created_at(),
            sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_compliance_credentials_company_id", "compliance_credentials", ["company_id"])
    if "compliance_records" not in present:
        op.create_table(
            "compliance_records",
            sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
            _company(),
            sa.Column("kind", sa.String(20), nullable=False),
            sa.Column("module", sa.String(100), nullable=False),
            sa.Column("module_version", sa.String(50), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("reference", sa.String(100), nullable=True),
            sa.Column("actor", sa.String(100), nullable=True),
            _created_at(),
        )
        op.create_index("ix_compliance_records_company_id", "compliance_records", ["company_id"])
    conn = op.get_bind()
    lock_tables(conn, "companies")
    for (company_id,) in conn.execute(sa.text("SELECT id FROM companies ORDER BY id")).all():
        upgrade_counters_connection(conn, company_id)


def downgrade_refusal(bind) -> str | None:
    """Operations sent to the tax authority, credentials and approval records are kept by law and
    an older release has nowhere to keep them; nor can it number by branch, authority range or
    financial year."""
    present = set(sa.inspect(bind).get_table_names())
    for table in TABLES:
        if table in present and bind.execute(sa.text(f"SELECT EXISTS (SELECT 1 FROM {table})")).scalar():
            return ("Cannot downgrade: tax compliance records exist, and the older release has nowhere to keep "
                    "them. Stay on this release: these records are kept by law.")
    return downgrade_refusal_connection(bind)


def downgrade() -> None:
    """Drops the three tables and turns the counters back into the old shape."""
    bind = op.get_bind()
    lock_tables(bind, "companies")
    refusal = downgrade_refusal(bind)
    if refusal:
        raise RuntimeError(refusal)
    present = set(sa.inspect(bind).get_table_names())
    for table in TABLES:
        if table in present:
            op.drop_table(table)
    downgrade_counters_connection(bind)
