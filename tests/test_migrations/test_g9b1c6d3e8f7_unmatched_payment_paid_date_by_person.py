# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A downgrade below the day a person set for an unmatched payment refuses, by name, while
any payment carries one, and leaves the rows and schema as they were; one with only
payments Stripe dated or never dated goes through."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text

from alembic_support import alembic_run

from .conftest import head_rev, schema_of, throwaway_db, upgrade_to

_BELOW = "f7a4b0c5d2e6"


def _keep(sync_url: str, reference: str, set_by: str | None = None) -> None:
    eng = create_engine(sync_url)
    try:
        with eng.begin() as conn:
            conn.execute(text(
                "INSERT INTO unmatched_payments (reference, amount_minor, currency, former_company, paid_at, "
                "paid_at_set_by) VALUES (:r, 100, 'USD', 'c', CASE WHEN :b IS NULL THEN NULL "
                "ELSE TIMESTAMPTZ '2026-07-10 00:00+00' END, :b)"), {"r": reference, "b": set_by})
    finally:
        eng.dispose()


def _version_and_rows(sync_url: str) -> tuple[str, int]:
    eng = create_engine(sync_url)
    try:
        with eng.connect() as conn:
            return (conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one(),
                    conn.execute(text("SELECT count(*) FROM unmatched_payments")).scalar_one())
    finally:
        eng.dispose()


def test_a_payment_a_person_dated_stops_the_downgrade_by_name():
    with throwaway_db("paid_by_down") as (_, sync_url):
        upgrade_to(sync_url, head_rev())
        _keep(sync_url, "pi_undated")
        _keep(sync_url, "pi_dated", set_by="user-1")
        before = schema_of(sync_url)
        with pytest.raises(RuntimeError, match="payment pi_dated"):
            alembic_run(sync_url, "downgrade", _BELOW)
        assert _version_and_rows(sync_url) == (head_rev(), 2)
        assert schema_of(sync_url) == before


def test_payments_no_person_dated_downgrade():
    with throwaway_db("paid_by_down_ok") as (_, sync_url):
        upgrade_to(sync_url, head_rev())
        _keep(sync_url, "pi_undated")
        alembic_run(sync_url, "downgrade", _BELOW)
        assert _version_and_rows(sync_url) == (_BELOW, 1)
