# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""A connection's first sync keeps the store stock figures the person reviewed

Revision ID: w4s8d2t6p3q5
Revises: v3q7c9s1o2p4
Create Date: 2026-12-26

connector_first_syncs.reviewed_stock: per linked item, the store figure the person saw on the
first sync's preview becoming Celerp's, with where the store held it. The Shopify stock push
sets Celerp's count over that figure only, and only there. Existing first syncs keep none: their stock is decided by the figures both sides
hold. A run on a database that already has the column changes nothing.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "w4s8d2t6p3q5"
down_revision = "v3q7c9s1o2p4"
branch_labels = None
depends_on = None

def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns("connector_first_syncs")
    return any(c["name"] == "reviewed_stock" for c in columns)


def upgrade() -> None:
    if not _has_column():
        op.add_column("connector_first_syncs", sa.Column("reviewed_stock", sa.JSON(), nullable=True))


def downgrade() -> None:
    if _has_column():
        op.drop_column("connector_first_syncs", "reviewed_stock")
