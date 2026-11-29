# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""A payment kept among the unmatched payments may name no invoice

Revision ID: d5e2f8a3b0c4
Revises: c4d1e7a2f9b3
Create Date: 2026-11-30

A payment taken in Stripe that pays no invoice (a payment link, a one-off charge) is kept
among the unmatched payments with no invoice until a person records it on one, so
unmatched_payments.document becomes nullable. No row changes.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "d5e2f8a3b0c4"
down_revision = "c4d1e7a2f9b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("unmatched_payments", "document", existing_type=sa.String(255), nullable=True)


def downgrade() -> None:
    # Fails while a kept payment names no invoice: it is never dropped to fit the old column.
    op.alter_column("unmatched_payments", "document", existing_type=sa.String(255), nullable=False)
