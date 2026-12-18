# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""A person can date an unmatched payment Stripe never dated

Revision ID: g9b1c6d3e8f7
Revises: f7a4b0c5d2e6
Create Date: 2026-12-04

An unmatched payment kept without the time it was paid (an earlier release kept one
when Stripe had not reported its settlement yet, and no later delivery dates it) can
only be recorded on an invoice once it has that time. A person now sets the day it was
paid; unmatched_payments.paid_at_set_by names who did, so the list says the day is a
person's and a time Stripe reports later replaces it. No row changes on upgrade; a
downgrade refuses, naming them, while any payment carries a day a person set (the old
schema would show that day as one Stripe reported).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from celerp.migrations._locks import lock_tables

revision = "g9b1c6d3e8f7"
down_revision = "f7a4b0c5d2e6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("unmatched_payments", sa.Column("paid_at_set_by", sa.String(64), nullable=True))


def downgrade_refusal(bind) -> str | None:
    """Any payment dated by a person stops the downgrade before the schema changes, naming it."""
    held = bind.execute(sa.text(
        "SELECT reference FROM unmatched_payments WHERE paid_at_set_by IS NOT NULL ORDER BY reference")).scalars().all()
    if not held:
        return None
    return "Cannot downgrade unmatched payments dated by a person: " + "; ".join(f"payment {r}" for r in held)


def downgrade() -> None:
    bind = op.get_bind()
    lock_tables(bind, "unmatched_payments")
    refusal = downgrade_refusal(bind)
    if refusal:
        raise RuntimeError(refusal)
    op.drop_column("unmatched_payments", "paid_at_set_by")
