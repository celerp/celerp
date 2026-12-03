# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""A Xero snapshot read is deleted with the company it was started from

Revision ID: f8a5b2c6d3e7
Revises: e7f4a9b1c2d5
Create Date: 2026-12-04

migration_attachment_fetches.started_in_company_id becomes a key to companies that deletes
the read with its company, so a company reset reaches it. A read whose company is already
gone is deleted first, and its relay fetch is recorded in migration_relay_closes for the
running app to close there; a migration makes no network calls.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "f8a5b2c6d3e7"
down_revision = "e7f4a9b1c2d5"
branch_labels = None
depends_on = None

_ORPHAN = ("started_in_company_id IS NOT NULL AND NOT EXISTS "
           "(SELECT 1 FROM companies c WHERE c.id = migration_attachment_fetches.started_in_company_id)")


def upgrade() -> None:
    op.execute(sa.text(
        "INSERT INTO migration_relay_closes (cloud_id, created_at) "
        f"SELECT DISTINCT cloud_id, CURRENT_TIMESTAMP FROM migration_attachment_fetches WHERE cloud_id IS NOT NULL AND {_ORPHAN} "
        "ON CONFLICT (cloud_id) DO NOTHING"))
    op.execute(sa.text(f"DELETE FROM migration_attachment_fetches WHERE {_ORPHAN}"))
    op.create_foreign_key("migration_attachment_fetches_started_in_company_id_fkey", "migration_attachment_fetches",
                          "companies", ["started_in_company_id"], ["id"], ondelete="CASCADE")


def downgrade() -> None:
    op.drop_constraint("migration_attachment_fetches_started_in_company_id_fkey", "migration_attachment_fetches",
                       type_="foreignkey")
