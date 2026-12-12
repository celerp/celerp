# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The upgrade gives every unmatched payment no dispute; a downgrade below it refuses, by name,
while any unmatched payment keeps a card dispute, and leaves the rows and schema as they were;
one with no dispute kept goes through."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text

from alembic_support import alembic_run

from .conftest import head_rev, schema_of, throwaway_db, upgrade_to

_BELOW = "g9b1c6d3e8f7"


def _run(sync_url: str, sql: str, **params):
    eng = create_engine(sync_url)
    try:
        with eng.begin() as conn:
            result = conn.execute(text(sql), params)
            return result.all() if result.returns_rows else None
    finally:
        eng.dispose()


def _keep(sync_url: str, reference: str, disputes: str | None = None) -> None:
    _run(sync_url, "INSERT INTO unmatched_payments (reference, amount_minor, currency, former_company, disputes) "
                   "VALUES (:r, 100, 'USD', 'c', CAST(:d AS json))", r=reference, d=disputes)


def test_an_unmatched_payment_from_before_keeps_no_dispute():
    with throwaway_db("kept_disputes_up") as (_, sync_url):
        upgrade_to(sync_url, _BELOW)
        _run(sync_url, "INSERT INTO unmatched_payments (reference, amount_minor, currency, former_company) "
                       "VALUES ('pi_old', 100, 'USD', 'c')")
        upgrade_to(sync_url, head_rev())
        assert _run(sync_url, "SELECT reference, disputes FROM unmatched_payments") == [("pi_old", None)]


def test_a_payment_keeping_a_dispute_stops_the_downgrade_by_name():
    with throwaway_db("kept_disputes_down") as (_, sync_url):
        upgrade_to(sync_url, head_rev())
        _keep(sync_url, "pi_plain")
        _keep(sync_url, "pi_split:balance", '{"dp_1": {"state": "funds_withdrawn"}}')
        before = schema_of(sync_url)
        with pytest.raises(RuntimeError, match="payment pi_split:balance"):
            alembic_run(sync_url, "downgrade", _BELOW)
        assert _run(sync_url, "SELECT version_num FROM alembic_version") == [(head_rev(),)]
        assert _run(sync_url, "SELECT count(*) FROM unmatched_payments") == [(2,)]
        assert schema_of(sync_url) == before


def test_payments_keeping_no_dispute_downgrade():
    with throwaway_db("kept_disputes_down_ok") as (_, sync_url):
        upgrade_to(sync_url, head_rev())
        _keep(sync_url, "pi_plain")
        alembic_run(sync_url, "downgrade", _BELOW)
        assert _run(sync_url, "SELECT version_num FROM alembic_version") == [(_BELOW,)]
        assert _run(sync_url, "SELECT count(*) FROM unmatched_payments") == [(1,)]
