# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""One fetch table for both Xero jobs

Revision ID: d5e2f8a3b0c4
Revises: c4d1e7a2f9b3
Create Date: 2026-11-29

migration_attachment_fetches also holds the Xero snapshot fetch, which reads a Xero
organisation before any import run exists. ``job`` names the kind (every existing row is an
attachments fetch); ``scan_owner`` and ``scan_token`` record whose scan the snapshot becomes
and the scan directory it is written into. A run belongs to an attachments fetch only, and a
user holds one snapshot fetch at a time. The downgrade deletes snapshot fetches, which have no
run, before it makes the run required again.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "d5e2f8a3b0c4"
down_revision = "c4d1e7a2f9b3"
branch_labels = None
depends_on = None

# Names are written out so the restamp walker proves the revision by its columns and index.
def upgrade() -> None:
    op.add_column("migration_attachment_fetches", sa.Column("job", sa.String(16), nullable=False, server_default="attachments"))
    op.add_column("migration_attachment_fetches", sa.Column("scan_owner", sa.JSON(), nullable=True))
    op.add_column("migration_attachment_fetches", sa.Column("scan_token", sa.String(64), nullable=True))
    op.alter_column("migration_attachment_fetches", "migration_run_id", existing_type=sa.Uuid(), nullable=True)
    op.create_check_constraint("ck_migration_attachment_fetches_job_run", "migration_attachment_fetches", "(job = 'attachments') = (migration_run_id IS NOT NULL)")
    op.create_index("uq_migration_attachment_fetches_snapshot_user", "migration_attachment_fetches", ["started_by_user_id"], unique=True,
                    postgresql_where=sa.text("job = 'snapshot'"), sqlite_where=sa.text("job = 'snapshot'"))


def downgrade() -> None:
    op.execute(sa.text("DELETE FROM migration_attachment_fetches WHERE job = 'snapshot'"))
    op.drop_index("uq_migration_attachment_fetches_snapshot_user", table_name="migration_attachment_fetches")
    op.drop_constraint("ck_migration_attachment_fetches_job_run", "migration_attachment_fetches", type_="check")
    op.alter_column("migration_attachment_fetches", "migration_run_id", existing_type=sa.Uuid(), nullable=False)
    op.drop_column("migration_attachment_fetches", "scan_token")
    op.drop_column("migration_attachment_fetches", "scan_owner")
    op.drop_column("migration_attachment_fetches", "job")
