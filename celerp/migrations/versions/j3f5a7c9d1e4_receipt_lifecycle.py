# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""An online payment keeps its release and its card disputes no invoice holds

Revision ID: j3f5a7c9d1e4
Revises: i2e4f6a8b0c3
Create Date: 2026-12-14

receipt_allocations keeps, by payment reference, when Stripe released the payment and the
card disputes of it no invoice holds, so a reallocation, a deletion or a company that is
gone never drops them. A release or a dispute step can arrive before any allocation, so
seq may be NULL. The disputes kept on unmatched payments move to their payment's row,
merged by dispute, and unmatched_payments.disputes is dropped. A downgrade refuses,
naming them, while any payment keeps a dispute here or has a row no allocation wrote (the
old schema has nowhere to keep them).
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

from celerp.json_text import dump_json
from celerp.migrations._locks import lock_tables

revision = "j3f5a7c9d1e4"
down_revision = "i2e4f6a8b0c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    lock_tables(bind, "unmatched_payments", "receipt_allocations")
    op.alter_column("receipt_allocations", "seq", existing_type=sa.BigInteger, nullable=True)
    op.add_column("receipt_allocations", sa.Column("released_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("receipt_allocations", sa.Column("disputes", sa.JSON, nullable=True))
    op.add_column("unmatched_refunds", sa.Column("allocation_seq", sa.BigInteger, nullable=True))
    kept: dict[str, dict] = {}
    for reference, disputes in bind.execute(sa.text(
            "SELECT reference, disputes FROM unmatched_payments WHERE disputes IS NOT NULL ORDER BY reference")):
        held = json.loads(disputes) if isinstance(disputes, str) else disputes
        kept.setdefault(reference.split(":", 1)[0], {}).update(held or {})
    for receipt, disputes in sorted(kept.items()):
        bind.execute(sa.text(
            "INSERT INTO receipt_allocations (reference, disputes) VALUES (:r, CAST(:d AS JSON)) "
            "ON CONFLICT (reference) DO UPDATE SET disputes = EXCLUDED.disputes"),
            {"r": receipt, "d": dump_json(disputes)})
    op.drop_column("unmatched_payments", "disputes")


def downgrade_refusal(bind) -> str | None:
    """Any payment keeping a dispute here, or with a row no allocation wrote, stops the downgrade, naming it."""
    held = bind.execute(sa.text(
        "SELECT reference FROM receipt_allocations WHERE disputes IS NOT NULL OR seq IS NULL "
        "ORDER BY reference")).scalars().all()
    if not held:
        return None
    return ("Cannot downgrade online payments keeping a release or card dispute no invoice holds: "
            + "; ".join(f"payment {r}" for r in held))


def downgrade() -> None:
    bind = op.get_bind()
    lock_tables(bind, "unmatched_payments", "receipt_allocations")
    refusal = downgrade_refusal(bind)
    if refusal:
        raise RuntimeError(refusal)
    op.add_column("unmatched_payments", sa.Column("disputes", sa.JSON, nullable=True))
    op.drop_column("unmatched_refunds", "allocation_seq")
    op.drop_column("receipt_allocations", "disputes")
    op.drop_column("receipt_allocations", "released_at")
    op.alter_column("receipt_allocations", "seq", existing_type=sa.BigInteger, nullable=False)
