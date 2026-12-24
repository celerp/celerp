# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Tax numbers as dated identity rows for companies from before them

Revision ID: u2n6p8r4s1t3
Revises: t8k3m5p7q9r2
Create Date: 2026-12-02

The company's and each contact's single free-text tax id becomes one identity row (the pack's
default scheme at home, whole under "other" abroad or when too long) and the old key is removed;
contacts change through keyed ledger events, and the counts join the upgrade notice
(celerp/localization/upgrade.py). A run after the move writes nothing. Going back is refused while a company or contact holds
identity rows (downgrade_refusal).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from celerp.localization.upgrade import identities_downgrade_refusal, upgrade_identities_connection
from celerp.migrations._locks import lock_tables

revision = "u2n6p8r4s1t3"
down_revision = "t8k3m5p7q9r2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    lock_tables(conn, "companies", "ledger", "projections")
    for (company_id,) in conn.execute(sa.text("SELECT id FROM companies ORDER BY id")).all():
        upgrade_identities_connection(conn, company_id)


def downgrade_refusal(bind) -> str | None:
    return identities_downgrade_refusal(bind)


def downgrade() -> None:
    """Nothing to put back once the refusal finds nothing an older release cannot read."""
    bind = op.get_bind()
    lock_tables(bind, "companies", "ledger", "projections")
    refusal = downgrade_refusal(bind)
    if refusal:
        raise RuntimeError(refusal)
