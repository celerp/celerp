# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""A refund kept with the unmatched payments can be applied to an invoice by a person

Revision ID: f7a4b0c5d2e6
Revises: e6f3a9b4c1d5
Create Date: 2026-12-03

A refund Stripe names no invoice for (a refund of a payment split over several invoices
with no credit note) waits until a person applies it to the invoice it gives money back
on. unmatched_refunds.applied_document and applied_company name that invoice and its
company while it is applied, and applications counts the times it was applied, so
applying it again after an undo is a new entry. closed_at marks a refund whose reversal
arrived too: the cycle is over and both are kept closed, so a delivery of either again
changes nothing. No row changes on upgrade;
a downgrade refuses, naming them, while any refund is applied by a person or closed (the
old schema would drop that state and let the refund wait to be applied again).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from celerp.migrations._locks import lock_tables

revision = "f7a4b0c5d2e6"
down_revision = "e6f3a9b4c1d5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("unmatched_refunds", sa.Column("applied_document", sa.String(255), nullable=True))
    op.add_column("unmatched_refunds", sa.Column("applied_company", sa.String(64), nullable=True))
    op.add_column("unmatched_refunds", sa.Column("applications", sa.Integer, nullable=False,
                                                 server_default="0"))
    op.add_column("unmatched_refunds", sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True))


def downgrade_refusal(bind) -> str | None:
    """The old schema has no person's application and no closed cycle, so dropping them
    would put a refund applied by a person, or one Stripe reversed, back to waiting to
    be applied. Any such refund stops the downgrade before the schema changes, naming it."""
    held = bind.execute(sa.text("""
        SELECT refund_id, cycle, transition FROM unmatched_refunds
        WHERE applied_document IS NOT NULL OR applications > 0 OR closed_at IS NOT NULL
        ORDER BY refund_id, cycle, transition
    """)).all()
    if not held:
        return None
    return "Cannot downgrade unmatched refunds applied by a person or closed: " + "; ".join(
        f"refund {refund_id} cycle {cycle} {transition}" for refund_id, cycle, transition in held)


def downgrade() -> None:
    bind = op.get_bind()
    lock_tables(bind, "unmatched_refunds")
    refusal = downgrade_refusal(bind)
    if refusal:
        raise RuntimeError(refusal)
    op.drop_column("unmatched_refunds", "closed_at")
    op.drop_column("unmatched_refunds", "applications")
    op.drop_column("unmatched_refunds", "applied_company")
    op.drop_column("unmatched_refunds", "applied_document")
