# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""A Xero read is deleted with the company it was started from and the login that started it

Revision ID: f8a5b2c6d3e7
Revises: e7f4a9b1c2d5
Create Date: 2026-12-04

migration_attachment_fetches.started_in_company_id becomes a key to companies that deletes
the read with its company, so a company reset reaches it, and started_by_user_id deletes the
read with its login, as the other per-login import tables do, so removing a login is never
held back by a read. A read whose company is already gone is deleted first, and its relay
fetch is recorded in migration_relay_closes for the running app to close there; a migration
makes no network calls. A database built whole from the models already has both keys as they
end here; there only the orphan cleanup runs, so the migration replays there once without
recreating either key.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "f8a5b2c6d3e7"
down_revision = "e7f4a9b1c2d5"
branch_labels = None
depends_on = None

_COMPANY_KEY = "migration_attachment_fetches_started_in_company_id_fkey"
_USER_KEY = "migration_attachment_fetches_started_by_user_id_fkey"
_ORPHAN = ("started_in_company_id IS NOT NULL AND NOT EXISTS "
           "(SELECT 1 FROM companies c WHERE c.id = migration_attachment_fetches.started_in_company_id)")


def upgrade() -> None:
    op.execute(sa.text(
        "INSERT INTO migration_relay_closes (cloud_id, created_at) "
        f"SELECT DISTINCT cloud_id, CURRENT_TIMESTAMP FROM migration_attachment_fetches WHERE cloud_id IS NOT NULL AND {_ORPHAN} "
        "ON CONFLICT (cloud_id) DO NOTHING"))
    op.execute(sa.text(f"DELETE FROM migration_attachment_fetches WHERE {_ORPHAN}"))
    if _ondelete(_COMPANY_KEY) is None:
        op.create_foreign_key(_COMPANY_KEY, "migration_attachment_fetches", "companies", ["started_in_company_id"],
                              ["id"], ondelete="CASCADE")
    if _ondelete(_USER_KEY) != "CASCADE":
        _user_key(ondelete="CASCADE")


def downgrade() -> None:
    _user_key(ondelete=None)
    op.drop_constraint(_COMPANY_KEY, "migration_attachment_fetches", type_="foreignkey")


def _user_key(ondelete: str | None) -> None:
    op.drop_constraint(_USER_KEY, "migration_attachment_fetches", type_="foreignkey")
    op.create_foreign_key(_USER_KEY, "migration_attachment_fetches", "users", ["started_by_user_id"], ["id"],
                          ondelete=ondelete)


def _ondelete(name: str) -> str | None:
    """The live key *name*'s ON DELETE action ("NO ACTION" when it has none), or None when it is missing."""
    keys = sa.inspect(op.get_bind()).get_foreign_keys("migration_attachment_fetches")
    found = next((k for k in keys if k["name"] == name), None)
    return None if found is None else (found.get("options") or {}).get("ondelete", "NO ACTION").upper()
