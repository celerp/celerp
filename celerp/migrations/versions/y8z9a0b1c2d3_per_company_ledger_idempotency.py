# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Scope ledger idempotency uniqueness to the company.

Revision ID: y8z9a0b1c2d3
Revises: x7y8z9a0b1c2
Create Date: 2026-06-11

The ledger idempotency_key was globally unique (uq_ledger_idempotency). But
idempotency keys are inherently per-company — different companies legitimately
reuse the same key (e.g. auto-JE keys derived from per-company doc numbers like
"je:doc:PF-2606-0008:invoice.finalized:c"). With a global unique index, the
second company to finalize the same doc number collided, which (combined with
emit_event's rollback-on-conflict) silently rolled back the finalize.

Replace the global unique index with a per-company unique constraint. This is a
safe loosening: the existing data already satisfied the stricter global unique,
so no row conflicts and nothing is rewritten. The downgrade tightens it back, so a key two
companies hold stops it before the schema changes.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from celerp.migrations._locks import lock_tables

revision = "y8z9a0b1c2d3"
down_revision = "x7y8z9a0b1c2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("uq_ledger_idempotency", table_name="ledger")
    op.create_unique_constraint(
        "uq_ledger_company_idempotency", "ledger", ["company_id", "idempotency_key"]
    )


def downgrade_refusal(bind) -> str | None:
    """The old index holds each key once across all companies: a key more than one company holds
    (a restored copy beside its original) stops the downgrade before the schema changes, naming it.
    No entry is dropped or renamed to fit the old index."""
    held = bind.execute(sa.text(
        "SELECT idempotency_key FROM ledger WHERE idempotency_key IS NOT NULL GROUP BY idempotency_key "
        "HAVING count(DISTINCT company_id) > 1 ORDER BY idempotency_key")).scalars().all()
    if not held:
        return None
    return "Cannot downgrade ledger keys held by more than one company: " + "; ".join(held)


def downgrade() -> None:
    bind = op.get_bind()
    lock_tables(bind, "ledger")
    refusal = downgrade_refusal(bind)
    if refusal:
        raise RuntimeError(refusal)
    op.drop_constraint("uq_ledger_company_idempotency", "ledger", type_="unique")
    op.create_index(
        "uq_ledger_idempotency", "ledger", ["idempotency_key"], unique=True
    )