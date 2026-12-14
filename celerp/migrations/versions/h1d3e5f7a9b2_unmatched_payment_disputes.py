# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""An unmatched payment keeps the card disputes of a share Stripe moved to it

Revision ID: h1d3e5f7a9b2
Revises: g9b1c6d3e8f7
Create Date: 2026-12-13

A card dispute recorded on a share of a payment Stripe split, which Stripe then takes off
every invoice, goes with the payment among the unmatched payments:
unmatched_payments.disputes holds it, in the shape a payment entry holds its disputes,
until a person records the payment on an invoice or Stripe gives it to one. No row changes
on upgrade (NULL reads as none); a downgrade refuses, naming them, while any unmatched
payment holds a dispute (the old schema has nowhere to keep it).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from celerp.migrations._locks import lock_tables

revision = "h1d3e5f7a9b2"
down_revision = "g9b1c6d3e8f7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("unmatched_payments", sa.Column("disputes", sa.JSON, nullable=True))


def downgrade_refusal(bind) -> str | None:
    """Any unmatched payment holding a dispute stops the downgrade before the schema changes, naming it.
    Asked from above a revision that moved the column's disputes off (j3f5a7c9d1e4), the column is not
    there yet: that revision refuses while it keeps any and gives the column back empty, so none is held."""
    if "disputes" not in {c["name"] for c in sa.inspect(bind).get_columns("unmatched_payments")}:
        return None
    held = bind.execute(sa.text(
        "SELECT reference FROM unmatched_payments WHERE disputes IS NOT NULL ORDER BY reference")).scalars().all()
    if not held:
        return None
    return "Cannot downgrade unmatched payments holding a card dispute: " + "; ".join(f"payment {r}" for r in held)


def downgrade() -> None:
    bind = op.get_bind()
    lock_tables(bind, "unmatched_payments")
    refusal = downgrade_refusal(bind)
    if refusal:
        raise RuntimeError(refusal)
    op.drop_column("unmatched_payments", "disputes")
