# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""One fetch table for both Xero jobs

Revision ID: d5e2f8a3b0c4
Revises: c4d1e7a2f9b3
Create Date: 2026-11-29

migration_attachment_fetches also holds the Xero snapshot fetch, which reads a Xero
organisation before any import run exists. ``job`` names the kind (every existing row is an
attachments fetch); ``scan_owner`` and ``scan_token`` record whose scan the snapshot becomes
and the scan directory it is written into; ``started_in_company_id`` the company a snapshot
was started from. A run belongs to an attachments fetch only, and a user holds one snapshot
fetch at a time in each company, and one with no company. The downgrade deletes snapshot fetches, which have no
run, before it makes the run required again, and refuses while one still holds Xero access at the relay.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from celerp.migrations._locks import lock_tables

revision = "d5e2f8a3b0c4"
down_revision = "c4d1e7a2f9b3"
branch_labels = None
depends_on = None

# Names are written out so the restamp walker proves the revision by its columns and index.
def upgrade() -> None:
    op.add_column("migration_attachment_fetches", sa.Column("job", sa.String(16), nullable=False, server_default="attachments"))
    op.add_column("migration_attachment_fetches", sa.Column("scan_owner", sa.JSON(), nullable=True))
    op.add_column("migration_attachment_fetches", sa.Column("scan_token", sa.String(64), nullable=True))
    op.add_column("migration_attachment_fetches", sa.Column("started_in_company_id", sa.Uuid(), nullable=True))
    op.alter_column("migration_attachment_fetches", "migration_run_id", existing_type=sa.Uuid(), nullable=True)
    op.create_check_constraint("ck_migration_attachment_fetches_job_run", "migration_attachment_fetches", "(job = 'attachments') = (migration_run_id IS NOT NULL)")
    companyless = "job = 'snapshot' AND started_in_company_id IS NULL"
    in_company = "job = 'snapshot' AND started_in_company_id IS NOT NULL"
    op.create_index("uq_migration_attachment_fetches_snapshot_user", "migration_attachment_fetches", ["started_by_user_id"], unique=True,
                    postgresql_where=sa.text(companyless), sqlite_where=sa.text(companyless))
    op.create_index("uq_migration_attachment_fetches_snapshot_company", "migration_attachment_fetches",
                    ["started_by_user_id", "started_in_company_id"], unique=True,
                    postgresql_where=sa.text(in_company), sqlite_where=sa.text(in_company))


# The fetch statuses that hold Xero access at the relay, as this revision's code names them.
_HOLDS_ACCESS = ("signing_in", "fetching", "waiting", "confirming")


def downgrade_refusal(bind) -> str | None:
    """A snapshot fetch that still holds Xero access at the relay would be deleted with no
    close owed for it, leaving the client's access open. Any such fetch stops the downgrade,
    naming it."""
    open_reads = bind.execute(sa.text(
        "SELECT cloud_id FROM migration_attachment_fetches WHERE job = 'snapshot' AND cloud_id IS NOT NULL"
        " AND status IN :holding ORDER BY cloud_id").bindparams(sa.bindparam("holding", expanding=True)),
        {"holding": list(_HOLDS_ACCESS)}).scalars().all()
    if not open_reads:
        return None
    return ("Cannot downgrade Xero snapshot fetches: these reads still hold Xero access at the relay: "
            + ", ".join(open_reads) + ". Stop them in the app, then downgrade.")


def downgrade() -> None:
    bind = op.get_bind()
    lock_tables(bind, "migration_attachment_fetches")
    refusal = downgrade_refusal(bind)
    if refusal:
        raise RuntimeError(refusal)
    op.execute(sa.text("DELETE FROM migration_attachment_fetches WHERE job = 'snapshot'"))
    op.drop_index("uq_migration_attachment_fetches_snapshot_company", table_name="migration_attachment_fetches")
    op.drop_index("uq_migration_attachment_fetches_snapshot_user", table_name="migration_attachment_fetches")
    op.drop_constraint("ck_migration_attachment_fetches_job_run", "migration_attachment_fetches", type_="check")
    op.alter_column("migration_attachment_fetches", "migration_run_id", existing_type=sa.Uuid(), nullable=False)
    op.drop_column("migration_attachment_fetches", "started_in_company_id")
    op.drop_column("migration_attachment_fetches", "scan_token")
    op.drop_column("migration_attachment_fetches", "scan_owner")
    op.drop_column("migration_attachment_fetches", "job")
