# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The upgrade moves the card disputes kept on unmatched payments to their payment's row
without losing a step: steps of one dispute kept on two parts of the payment are merged by
step, and two different accounts of one step refuse the upgrade, leaving the database as it
was. A downgrade refuses, by name, while a payment keeps a release the older schema has
nowhere to hold. Every kept refund comes through the upgrade with no allocation of its own
(an older delivery named none), and the downgrade takes the column off again."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine, text

from alembic_support import alembic_run

from .conftest import schema_of, throwaway_db, upgrade_to

_BELOW, _THIS = "i2e4f6a8b0c3", "j3f5a7c9d1e4"


def _run(sync_url: str, sql: str, **params):
    eng = create_engine(sync_url)
    try:
        with eng.begin() as conn:
            result = conn.execute(text(sql), params)
            return result.all() if result.returns_rows else None
    finally:
        eng.dispose()


def _step(state: str, amount_minor: int = 9000, outcome: str | None = None) -> dict:
    return {"state": state, "outcome": outcome, "amount_minor": amount_minor, "currency": "usd",
            "occurred_at": f"2026-03-{10 if state == 'created' else 12}T10:00:00+00:00", "limit_minor": 9000}


def _keep(sync_url: str, reference: str, *steps: dict, state: str | None = None, outcome: str | None = None) -> None:
    disputes = {"dp_1": {"state": state or steps[-1]["state"], "outcome": outcome if state else steps[-1]["outcome"],
                         "pending": list(steps)}}
    _run(sync_url, "INSERT INTO unmatched_payments (reference, amount_minor, currency, former_company, disputes) "
                   "VALUES (:r, 100, 'USD', 'c', CAST(:d AS json))", r=reference, d=json.dumps(disputes))


def _kept(sync_url: str, receipt: str) -> dict:
    (raw,), = _run(sync_url, "SELECT disputes FROM receipt_allocations WHERE reference = :r", r=receipt)
    return (json.loads(raw) if isinstance(raw, str) else raw)["dp_1"]


def _kept_steps(sync_url: str, receipt: str) -> list[dict]:
    return _kept(sync_url, receipt)["pending"]


def test_steps_of_one_dispute_kept_on_two_parts_are_merged_not_replaced():
    with throwaway_db("lifecycle_merge") as (_, sync_url):
        upgrade_to(sync_url, _BELOW)
        _keep(sync_url, "pi_split:in_a", _step("funds_withdrawn"))
        _keep(sync_url, "pi_split:in_b", _step("created"))
        upgrade_to(sync_url, _THIS)
        assert _kept_steps(sync_url, "pi_split") == [_step("created"), _step("funds_withdrawn")]


def test_where_a_dispute_stands_on_one_part_is_kept_when_another_part_keeps_an_earlier_step():
    with throwaway_db("lifecycle_standing") as (_, sync_url):
        upgrade_to(sync_url, _BELOW)
        _keep(sync_url, "pi_split:in_a", state="closed", outcome="won")
        _keep(sync_url, "pi_split:in_b", _step("created"))
        upgrade_to(sync_url, _THIS)
        kept = _kept(sync_url, "pi_split")
        assert (kept["state"], kept["outcome"], kept["pending"]) == ("closed", "won", [_step("created")])


def test_two_accounts_of_one_step_refuse_the_upgrade_and_leave_the_database_as_it_was():
    with throwaway_db("lifecycle_conflict") as (_, sync_url):
        upgrade_to(sync_url, _BELOW)
        _keep(sync_url, "pi_split:in_a", _step("funds_withdrawn", 9000))
        _keep(sync_url, "pi_split:in_b", _step("funds_withdrawn", 8000))
        before = schema_of(sync_url)
        with pytest.raises(RuntimeError, match="pi_split"):
            alembic_run(sync_url, "upgrade", _THIS)
        assert _run(sync_url, "SELECT version_num FROM alembic_version") == [(_BELOW,)]
        assert schema_of(sync_url) == before


def test_a_payment_keeping_its_release_stops_the_downgrade_by_name():
    with throwaway_db("lifecycle_release_down") as (_, sync_url):
        upgrade_to(sync_url, _THIS)
        _run(sync_url, "INSERT INTO receipt_allocations (reference, seq, released_at) "
                       "VALUES ('pi_released', 3, '2026-03-07T10:00:00+00:00')")
        before = schema_of(sync_url)
        with pytest.raises(RuntimeError, match="payment pi_released"):
            alembic_run(sync_url, "downgrade", _BELOW)
        assert _run(sync_url, "SELECT version_num FROM alembic_version") == [(_THIS,)]
        assert schema_of(sync_url) == before


def test_a_kept_refund_comes_through_with_no_allocation_and_the_downgrade_takes_the_column_off():
    with throwaway_db("lifecycle_refund_routing") as (_, sync_url):
        upgrade_to(sync_url, _BELOW)
        _run(sync_url, "INSERT INTO unmatched_refunds (refund_id, cycle, transition, reference, amount_minor, "
                       "currency, former_company, document) VALUES ('re_old', 1, 'refunded', 'pi_x', 100, 'USD', "
                       "'c', 'in_a')")
        upgrade_to(sync_url, _THIS)
        assert _run(sync_url, "SELECT refund_id, allocation_seq FROM unmatched_refunds") == [("re_old", None)]
        alembic_run(sync_url, "downgrade", _BELOW)
        columns = {c for (c,) in _run(sync_url, "SELECT column_name FROM information_schema.columns "
                                                "WHERE table_name = 'unmatched_refunds'")}
        assert "allocation_seq" not in columns
        assert _run(sync_url, "SELECT refund_id, document FROM unmatched_refunds") == [("re_old", "in_a")]


def test_a_refund_kept_with_its_allocation_stops_the_downgrade_by_name():
    with throwaway_db("lifecycle_refund_down") as (_, sync_url):
        upgrade_to(sync_url, _THIS)
        _run(sync_url, "INSERT INTO unmatched_refunds (refund_id, cycle, transition, reference, amount_minor, "
                       "currency, former_company, document, allocation_seq) VALUES ('re_new', 1, 'refunded', "
                       "'pi_x', 100, 'USD', 'c', 'in_b', 4)")
        before = schema_of(sync_url)
        with pytest.raises(RuntimeError, match="refund re_new"):
            alembic_run(sync_url, "downgrade", _BELOW)
        assert _run(sync_url, "SELECT version_num FROM alembic_version") == [(_THIS,)]
        assert schema_of(sync_url) == before


def test_a_payment_still_owing_its_release_to_a_company_stops_the_downgrade_by_name():
    """A payment whose release a company reset left owed to the company now holding a part of it
    (kept until that company's own transaction records it) has nowhere to keep that in the older
    schema: the downgrade refuses, naming it, even before Stripe's release is kept on the row."""
    with throwaway_db("lifecycle_follow_up_down") as (_, sync_url):
        upgrade_to(sync_url, _THIS)
        _run(sync_url, "INSERT INTO receipt_allocations (reference, seq, follow_up) "
                       "VALUES ('pi_owed', 3, CAST('[\"c1\"]' AS json))")
        before = schema_of(sync_url)
        with pytest.raises(RuntimeError, match="payment pi_owed"):
            alembic_run(sync_url, "downgrade", _BELOW)
        assert _run(sync_url, "SELECT version_num FROM alembic_version") == [(_THIS,)]
        assert schema_of(sync_url) == before


def test_a_payment_whose_follow_up_was_recorded_downgrades_and_drops_the_column():
    """Once the company owed it has recorded what follows (the column is NULL again, never an empty
    list), the payment's row keeps nothing the older schema lacks: the downgrade goes ahead."""
    from celerp.models.payment_closure import ReceiptAllocation
    from celerp.services.payments import _owe
    row = ReceiptAllocation(reference="pi_done", seq=3, follow_up=["c1"])
    _owe(row, "c1", owed=False)
    assert row.follow_up is None
    with throwaway_db("lifecycle_follow_up_done") as (_, sync_url):
        upgrade_to(sync_url, _THIS)
        _run(sync_url, "INSERT INTO receipt_allocations (reference, seq, follow_up) VALUES ('pi_done', 3, NULL)")
        alembic_run(sync_url, "downgrade", _BELOW)
        columns = {c for (c,) in _run(sync_url, "SELECT column_name FROM information_schema.columns "
                                                "WHERE table_name = 'receipt_allocations'")}
        assert "follow_up" not in columns
        assert _run(sync_url, "SELECT reference, seq FROM receipt_allocations") == [("pi_done", 3)]
