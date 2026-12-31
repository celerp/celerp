# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Indexes on what a document's cost of sales is read from, so posting or reversing it does not
read every record of the company. Built without blocking writes, each on its own; a build that
fails drops only that index and the upgrade finishes (build_lookup_index).

Revision ID: h5c8d1e4f7a2
Revises: w4s8d2t6p3q5
Create Date: 2026-12-29
"""

from alembic import op
import sqlalchemy as sa

from celerp.migrations._lookup_index import build_lookup_index

revision = "h5c8d1e4f7a2"
down_revision = "w4s8d2t6p3q5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The indexes are written out so the restamp walker proves the revision by them.
    with op.get_context().autocommit_block():
        build_lookup_index("ix_projections_original_doc", "projections", lambda: op.create_index(
            "ix_projections_original_doc", "projections", ["company_id", sa.text("(state ->> 'original_doc_id')")],
            postgresql_where=sa.text("entity_type = 'doc'"), postgresql_concurrently=True))
        build_lookup_index("ix_projections_id_prefix", "projections", lambda: op.create_index(
            "ix_projections_id_prefix", "projections", ["company_id", sa.text("entity_id text_pattern_ops")],
            postgresql_concurrently=True))
        build_lookup_index("ix_projections_cost_moves", "projections", lambda: op.create_index(
            "ix_projections_cost_moves", "projections", ["company_id"],
            postgresql_where=sa.text(r"entity_id LIKE 'je\:auto\:%\:cost-move\:%'"), postgresql_concurrently=True))
        build_lookup_index("ix_ledger_cogs_taken", "ledger", lambda: op.create_index(
            "ix_ledger_cogs_taken", "ledger", ["id"],
            postgresql_where=sa.text("(metadata -> 'cogs_taken') IS NOT NULL"), postgresql_concurrently=True))


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name in ("ix_projections_original_doc", "ix_projections_id_prefix", "ix_projections_cost_moves"):
            op.drop_index(name, table_name="projections", postgresql_concurrently=True, if_exists=True)
        op.drop_index("ix_ledger_cogs_taken", table_name="ledger", postgresql_concurrently=True, if_exists=True)
