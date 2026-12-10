# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""A Xero access close the relay did not confirm is retried

Revision ID: e7f4a9b1c2d5
Revises: d5e2f8a3b0c4
Create Date: 2026-12-03

migration_relay_closes names each Xero fetch at the relay whose close was not confirmed; the
startup sweep asks the relay again until it is. It holds no company's data. The released
schema cannot hold an owed close, so the downgrade refuses while one is owed.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from celerp.migrations._locks import lock_tables

revision = "e7f4a9b1c2d5"
down_revision = "d5e2f8a3b0c4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "migration_relay_closes",
        sa.Column("cloud_id", sa.String(64), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade_refusal(bind) -> str | None:
    """A close the relay has not confirmed would be forgotten with the table, leaving the
    client's Xero access open at the relay. Any owed close stops the downgrade, naming it."""
    owed = bind.execute(sa.text("SELECT cloud_id FROM migration_relay_closes ORDER BY cloud_id")).scalars().all()
    if not owed:
        return None
    return ("Cannot downgrade Xero access closes: the relay has not yet confirmed closing "
            + ", ".join(owed) + ". Start the app so it closes them, then downgrade.")


def downgrade() -> None:
    bind = op.get_bind()
    lock_tables(bind, "migration_relay_closes")
    refusal = downgrade_refusal(bind)
    if refusal:
        raise RuntimeError(refusal)
    op.drop_table("migration_relay_closes")
