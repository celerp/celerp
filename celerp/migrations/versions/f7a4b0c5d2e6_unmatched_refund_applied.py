# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""A refund kept with the unmatched payments can be applied to an invoice by a person

Revision ID: f7a4b0c5d2e6
Revises: e6f3a9b4c1d5
Create Date: 2026-12-03

A refund Stripe names no invoice for (a refund of a payment split over several invoices
with no credit note) waits until a person applies it to the invoice it gives money back
on. unmatched_refunds.applied_document names that invoice while it is applied, and
applications counts the times it was applied, so applying it again after an undo is a
new entry. No row changes.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "f7a4b0c5d2e6"
down_revision = "e6f3a9b4c1d5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("unmatched_refunds", sa.Column("applied_document", sa.String(255), nullable=True))
    op.add_column("unmatched_refunds", sa.Column("applications", sa.Integer, nullable=False,
                                                 server_default="0"))


def downgrade() -> None:
    op.drop_column("unmatched_refunds", "applications")
    op.drop_column("unmatched_refunds", "applied_document")
