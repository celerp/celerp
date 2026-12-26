# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""A connection's first sync keeps the store stock figures the person reviewed

Revision ID: w4s8d2t6p3q5
Revises: v3q7c9s1o2p4
Create Date: 2026-12-26

connector_first_syncs.reviewed_stock: per linked item, the store figure the person saw on the
first sync's preview becoming Celerp's. The Shopify stock push sets Celerp's count over that
figure only. Existing first syncs keep none: their stock is decided by the figures both sides
hold. A run on a database that already has the column changes nothing.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "w4s8d2t6p3q5"
down_revision = "v3q7c9s1o2p4"
branch_labels = None
depends_on = None

_TABLE = "connector_first_syncs"
_COLUMN = "reviewed_stock"


def _has_column() -> bool:
    return _COLUMN in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    if not _has_column():
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.JSON(), nullable=True))


def downgrade() -> None:
    if _has_column():
        op.drop_column(_TABLE, _COLUMN)
