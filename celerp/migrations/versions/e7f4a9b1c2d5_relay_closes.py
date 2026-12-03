# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""A Xero access close the relay did not confirm is retried

Revision ID: e7f4a9b1c2d5
Revises: d5e2f8a3b0c4
Create Date: 2026-12-03

migration_relay_closes names each Xero fetch at the relay whose close was not confirmed; the
startup sweep asks the relay again until it is. It holds no company's data.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "e7f4a9b1c2d5"
down_revision = "d5e2f8a3b0c4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "migration_relay_closes",
        sa.Column("cloud_id", sa.String(64), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("migration_relay_closes")
