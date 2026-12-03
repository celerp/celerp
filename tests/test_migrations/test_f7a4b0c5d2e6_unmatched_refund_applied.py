# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A downgrade below the kept refunds' person and cycle state refuses, by name, while any
refund holds that state, and leaves the rows and schema as they were; one with only
waiting refunds goes through."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text

from alembic_support import alembic_run

from .conftest import head_rev, schema_of, throwaway_db, upgrade_to

_BELOW = "e6f3a9b4c1d5"


def _keep(sync_url: str, refund_id: str, **state) -> None:
    columns = ", ".join(state)
    values = ", ".join(f":{k}" for k in state)
    eng = create_engine(sync_url)
    try:
        with eng.begin() as conn:
            conn.execute(text(
                "INSERT INTO unmatched_refunds (refund_id, cycle, transition, reference, amount_minor, currency, "
                f"former_company, document{', ' + columns if state else ''}) "
                f"VALUES (:r, 1, 'applied', 'pi_x', 100, 'USD', 'c', ''{', ' + values if state else ''})"),
                {"r": refund_id, **state})
    finally:
        eng.dispose()


def _version_and_rows(sync_url: str) -> tuple[str, int]:
    eng = create_engine(sync_url)
    try:
        with eng.connect() as conn:
            return (conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one(),
                    conn.execute(text("SELECT count(*) FROM unmatched_refunds")).scalar_one())
    finally:
        eng.dispose()


@pytest.mark.parametrize("state", [{"applied_document": "doc:x", "applications": 1}, {"applications": 2},
                                   {"closed_at": "2026-03-07T10:00:00+00:00"}])
def test_a_refund_a_person_applied_or_a_closed_cycle_stops_the_downgrade_by_name(state):
    with throwaway_db("refund_down") as (_, sync_url):
        upgrade_to(sync_url, head_rev())
        _keep(sync_url, "re_waiting")
        _keep(sync_url, "re_held", **state)
        before = schema_of(sync_url)
        with pytest.raises(RuntimeError, match="refund re_held cycle 1 applied"):
            alembic_run(sync_url, "downgrade", _BELOW)
        assert _version_and_rows(sync_url) == (head_rev(), 2)
        assert schema_of(sync_url) == before


def test_only_waiting_refunds_downgrade():
    with throwaway_db("refund_down_ok") as (_, sync_url):
        upgrade_to(sync_url, head_rev())
        _keep(sync_url, "re_waiting")
        alembic_run(sync_url, "downgrade", _BELOW)
        assert _version_and_rows(sync_url) == (_BELOW, 1)
