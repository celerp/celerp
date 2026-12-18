# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Index the payment events by the reference of the payment they record, and the journal
entries by the source key they are posted under, so the Stripe import finds the entries that
posted a balance move's source by key instead of reading every payment event or journal entry
of the company once per move.

``text_pattern_ops`` lets the source-key prefix match use the index under any collation. Each
index is built without blocking ledger writes (build_lookup_index): a valid one already built
from the models is kept, an INVALID one is rebuilt, and a build that fails is dropped and the
upgrade finishes; the lookups read without it (slower, same rows) until the next start builds it.

Revision ID: e6f3a9b4c1d5
Revises: d5e2f8a3b0c4
Create Date: 2026-12-01
"""

from alembic import op
import sqlalchemy as sa

from celerp.migrations._lookup_index import build_lookup_index

revision = "e6f3a9b4c1d5"
down_revision = "d5e2f8a3b0c4"
branch_labels = None
depends_on = None

_NAMES = ("ix_ledger_payment_reference", "ix_ledger_je_source_key")


def upgrade() -> None:
    # The indexes are written out so the restamp walker proves the revision by them.
    with op.get_context().autocommit_block():
        build_lookup_index("ix_ledger_payment_reference", "ledger", lambda: op.create_index(
            "ix_ledger_payment_reference", "ledger", ["company_id", sa.text("(data ->> 'reference')")],
            postgresql_where=sa.text("event_type = 'doc.payment.received'"),
            postgresql_concurrently=True))
        build_lookup_index("ix_ledger_je_source_key", "ledger", lambda: op.create_index(
            "ix_ledger_je_source_key", "ledger",
            ["company_id", sa.text("(metadata ->> 'source_key') text_pattern_ops")],
            postgresql_where=sa.text("event_type = 'acc.journal_entry.created'"),
            postgresql_concurrently=True))


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name in _NAMES:
            op.drop_index(name, table_name="ledger", postgresql_concurrently=True, if_exists=True)
