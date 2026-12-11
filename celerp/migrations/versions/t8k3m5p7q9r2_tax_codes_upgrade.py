# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Tax codes for companies from before them

Revision ID: t8k3m5p7q9r2
Revises: e5c2b8d1f4a7
Create Date: 2026-11-27

Every company's tax lists gain ids, rate versions and a category; a negative purchase rate
becomes a withholding code; documents that withheld through a negative tax keep what they owe
and show it as withheld; item tax code names become code ids; the company is told what needs
its attention (celerp/localization/upgrade.py). A company already upgraded is left as it is,
so the step can run again. Going back is refused while a company holds what an older
release cannot read (downgrade_refusal).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from celerp.localization.upgrade import codes_downgrade_refusal, upgrade_connection
from celerp.migrations._locks import lock_tables

revision = "t8k3m5p7q9r2"
down_revision = "e5c2b8d1f4a7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    lock_tables(conn, "companies", "ledger", "projections")
    for (company_id,) in conn.execute(sa.text("SELECT id FROM companies ORDER BY id")).all():
        upgrade_connection(conn, company_id)


def downgrade_refusal(bind) -> str | None:
    return codes_downgrade_refusal(bind)


def downgrade() -> None:
    """Nothing to put back once the refusal finds nothing an older release cannot read."""
    bind = op.get_bind()
    lock_tables(bind, "companies", "ledger", "projections")
    refusal = downgrade_refusal(bind)
    if refusal:
        raise RuntimeError(refusal)
