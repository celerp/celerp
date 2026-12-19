# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""A payment kept among the unmatched payments may name no invoice

Revision ID: d5e2f8a3b0c4
Revises: e5c2b8d1f4a7
Create Date: 2026-11-30

A payment taken in Stripe that pays no invoice (a payment link, a one-off charge) is kept
among the unmatched payments with no invoice until a person records it on one, so
unmatched_payments.document becomes nullable. No row changes.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from celerp.migrations._locks import lock_tables

revision = "d5e2f8a3b0c4"
down_revision = "e5c2b8d1f4a7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("unmatched_payments", "document", existing_type=sa.String(255), nullable=True)


def downgrade_refusal(bind) -> str | None:
    """The old column needs an invoice: a kept payment that names none stops the downgrade before
    the schema changes, naming it. It is never dropped to fit the old column."""
    held = bind.execute(sa.text(
        "SELECT reference FROM unmatched_payments WHERE document IS NULL ORDER BY reference")).scalars().all()
    if not held:
        return None
    return "Cannot downgrade kept payments that name no invoice: " + "; ".join(f"payment {r}" for r in held)


def downgrade() -> None:
    bind = op.get_bind()
    lock_tables(bind, "unmatched_payments")
    refusal = downgrade_refusal(bind)
    if refusal:
        raise RuntimeError(refusal)
    op.alter_column("unmatched_payments", "document", existing_type=sa.String(255), nullable=False)
