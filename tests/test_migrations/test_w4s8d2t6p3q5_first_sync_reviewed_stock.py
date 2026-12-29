# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""The revision that keeps, on a connection's first sync, the store stock figures the
person reviewed adds that one column, leaves every first sync as it was (no reviewed
figures: their stock is decided by the figures both sides hold), runs a second time
without change, and reverses to the older shape."""

from __future__ import annotations

from sqlalchemy import create_engine, text

from alembic_support import alembic_run

from .conftest import schema_of, throwaway_db, upgrade_to

REVISION = "w4s8d2t6p3q5"
PARENT = "v3q7c9s1o2p4"


def _columns(sync_url: str) -> set[str]:
    return {column for name, column, *_ in schema_of(sync_url)["columns"] if name == "connector_first_syncs"}


def test_first_sync_reviewed_stock_revision_up_and_down():
    with throwaway_db("reviewedstock") as (_, sync_url):
        upgrade_to(sync_url, PARENT)
        assert "reviewed_stock" not in _columns(sync_url)
        engine = create_engine(sync_url)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO connector_first_syncs (company_id, connector, state, progress) "
                              "VALUES ('c-1', 'shopify', 'completed', '{}')"))
        upgrade_to(sync_url, REVISION)
        assert "reviewed_stock" in _columns(sync_url)
        with engine.begin() as conn:
            assert conn.execute(text("SELECT state, reviewed_stock FROM connector_first_syncs")).all() == [
                ("completed", None)]
        alembic_run(sync_url, "downgrade", PARENT)
        assert "reviewed_stock" not in _columns(sync_url)
        upgrade_to(sync_url, REVISION)
        assert "reviewed_stock" in _columns(sync_url)
        engine.dispose()
