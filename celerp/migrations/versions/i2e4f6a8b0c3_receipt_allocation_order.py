# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""An online payment keeps the order of the newest allocation the installation applied

Revision ID: i2e4f6a8b0c3
Revises: h1d3e5f7a9b2
Create Date: 2026-12-14

receipt_allocations holds, by payment reference, the sequence number of the newest
allocation delivery applied, so an older delivery that arrives later changes nothing.
No row is written on upgrade: a payment with no row applies its next delivery as before.
A downgrade drops the table; the older version reads no order, as it did before.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "i2e4f6a8b0c3"
down_revision = "h1d3e5f7a9b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "receipt_allocations",
        sa.Column("reference", sa.String(255), primary_key=True),
        sa.Column("seq", sa.BigInteger, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("receipt_allocations")
