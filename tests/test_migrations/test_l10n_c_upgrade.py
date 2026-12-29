# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Upgrading to statutory numbering keeps every counter's next number. A counter saved as one
next number with the day it last numbered becomes a counter per period holding that number for
that day's period; a re-run changes nothing; a fault partway through rolls the whole upgrade back
and the next run completes. A database from either released version, on either encoding Celerp
creates, gains the compliance tables and converts its counters."""
from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, inspect, text

from celerp.cli import _migrate_to_head
from celerp.models.base import Base
from .conftest import throwaway_db, upgrade_to
from .test_r1s2t3u4v5w6_projections_canonical_number_lookup import ENCODINGS
from .test_s2t3u4v5w6x7_json_text_utf8 import RELEASED_HEAD, _sql

B_HEAD = "u2n6p8r4s1t3"
TABLES = ("statutory_operations", "compliance_credentials", "compliance_records")
OLD = {
    "invoice": {"prefix": "FACTÜRA", "pattern": "{PREFIX}-{YY}{MM}-{####}", "next": 42,
                "year": 2026, "month": 11, "day": 5},
    "quotation": {"prefix": "QUO", "pattern": "{PREFIX}-{####}", "next": 7, "year": 2025, "month": 3, "day": 2},
    "bill": {"prefix": "BILL", "pattern": "{PREFIX}-{####}", "next": 9},
}


def _seed(sync_url: str, count: int = 2) -> list[str]:
    return [str(_sql(sync_url, "INSERT INTO companies (id, name, slug, settings, created_at) VALUES "
                               "(gen_random_uuid(), :n, :n, CAST(:s AS json), now()) RETURNING id",
                     {"n": f"seq-{uuid.uuid4().hex[:6]}",
                      "s": json.dumps({"timezone": "UTC", "fiscal_year_start": "01-01", "sequences": OLD}, ensure_ascii=False)})[0][0])
            for _ in range(count)]


def _sequences(sync_url: str, cid: str) -> dict:
    return json.loads(_sql(sync_url, "SELECT CAST(settings AS text) FROM companies WHERE id = CAST(:c AS uuid)",
                           {"c": cid})[0][0]).get("sequences") or {}


def _tables(sync_url: str) -> set[str]:
    return {r[0] for r in _sql(sync_url, "SELECT table_name FROM information_schema.tables "
                                         "WHERE table_schema = 'public'")}


def _assert_converted(sequences: dict, monkeypatch) -> None:
    """Old keys gone, and each counter gives the number it gave before, in the period it last numbered."""
    from celerp_docs.sequences import next_doc_ref
    from company_today_support import freeze

    for name, counter in sequences.items():
        assert not {"next", "year", "month", "day"} & set(counter), (name, counter)
        assert "period_counters" in counter, (name, counter)
    assert sequences["invoice"]["prefix"] == "FACTÜRA"
    freeze(monkeypatch, datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc))
    co = SimpleNamespace(settings={"timezone": "UTC", "fiscal_year_start": "01-01", "sequences": sequences})
    assert next_doc_ref(co, "invoice", (), day=date(2026, 11, 20)) == "FACTÜRA-2611-0042"
    assert next_doc_ref(co, "invoice", (), day=date(2026, 12, 1)) == "FACTÜRA-2612-0001"
    assert next_doc_ref(co, "quotation", ()) == "QUO-0007"
    # Never numbered: the saved next number is kept.
    assert next_doc_ref(co, "bill", ()) == "BILL-0009"


def test_counter_conversion_imports_where_no_module_has_loaded():
    """`celerp migrate` runs before any module loads, so only core is importable; the upgrade
    still reaches the numbering of the Documents module shipped with this release."""
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    probe = ("import sys; from celerp.services import counter_upgrade; "
             "assert 'celerp_docs' not in sys.modules; "
             "print(counter_upgrade._numbering().convert_stored_counters.__name__)")
    run = subprocess.run([sys.executable, "-c", probe], cwd=root, capture_output=True, text=True,
                         env={"PATH": "", "PYTHONPATH": str(root)}, timeout=60)
    assert run.returncode == 0, run.stderr[-2000:]
    assert run.stdout.strip() == "convert_stored_counters"


def test_counter_conversion_from_old_shape(monkeypatch):
    from celerp.services import counter_upgrade
    from celerp_docs.sequences import convert_counters

    converted = convert_counters(OLD, date(2026, 11, 20))
    assert convert_counters(converted, date(2026, 11, 20)) == converted
    assert OLD["invoice"]["next"] == 42  # the input is not changed in place
    _assert_converted(converted, monkeypatch)

    with throwaway_db("seqconv") as (async_url, sync_url):
        upgrade_to(sync_url, B_HEAD)
        first, second = _seed(sync_url)
        real = counter_upgrade.upgrade_counters_connection
        calls = []

        def faulty(conn, company_id):
            calls.append(company_id)
            moved = real(conn, company_id)
            if len(calls) == 2:
                raise RuntimeError("fault partway through the counter conversion")
            return moved

        monkeypatch.setattr(counter_upgrade, "upgrade_counters_connection", faulty)
        with pytest.raises((Exception, SystemExit)):
            _migrate_to_head(async_url)
        assert len(calls) == 2
        assert _sequences(sync_url, first) == OLD == _sequences(sync_url, second)
        assert not set(TABLES) & _tables(sync_url)
        assert _sql(sync_url, "SELECT version_num FROM alembic_version")[0][0] == B_HEAD

        monkeypatch.setattr(counter_upgrade, "upgrade_counters_connection", real)
        _migrate_to_head(async_url)
        after = {cid: _sequences(sync_url, cid) for cid in (first, second)}
        for sequences in after.values():
            _assert_converted(sequences, monkeypatch)

        engine = create_engine(sync_url)
        try:
            with engine.begin() as conn:
                assert real(conn, first) == 0
        finally:
            engine.dispose()
        assert _sequences(sync_url, first) == after[first]


@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("start", [RELEASED_HEAD, "c4d1e7a2f9b3"])
def test_upgrade_from_released_heads_sql_ascii_utf8(monkeypatch, encoding, start):
    with throwaway_db("l10nc", encoding) as (async_url, sync_url):
        upgrade_to(sync_url, start)
        (cid,) = _seed(sync_url, 1)
        _migrate_to_head(async_url)
        assert set(TABLES) <= _tables(sync_url)
        _assert_converted(_sequences(sync_url, cid), monkeypatch)
        engine = create_engine(sync_url)
        try:
            with engine.connect() as conn:
                for table in TABLES:
                    assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 0
                    # The migration's DDL creates every column the model declares.
                    assert {c["name"] for c in inspect(conn).get_columns(table)} == set(
                        Base.metadata.tables[table].columns.keys()), table
        finally:
            engine.dispose()


def test_counters_go_back_to_the_old_shape_and_new_numbering_refuses_a_downgrade():
    """Going back a release, each counter continues from its latest period; a branch series,
    authority range or financial-year pattern has no old shape and refuses the downgrade."""
    from celerp_docs.sequences import _old_release_cannot_number, convert_counters, restore_counters

    restored = restore_counters(convert_counters(OLD, date(2026, 11, 20)))
    assert {k: restored["invoice"][k] for k in ("next", "year", "month")} == {"next": 42, "year": 2026, "month": 11}
    assert restored["quotation"]["next"] == 7 and "year" not in restored["quotation"]
    assert restored["bill"]["next"] == 9 and "period_counters" not in restored["bill"]
    assert not _old_release_cannot_number(convert_counters(OLD, date(2026, 11, 20)))
    for extra in ({"branch_series": {"b1": "{PREFIX}-B1-{####}"}}, {"authority_range": {"invoice": {"to": 9}}},
                  {"pattern": "{PREFIX}-{FY}-{####}"}):
        assert _old_release_cannot_number({"invoice": {**OLD["invoice"], **extra}})


@pytest.mark.parametrize("pattern, periods, expected", [
    # monthly until November, yearly since: the yearly counter is the one in force
    ("{PREFIX}-{YYYY}-{####}", {"2026/11": 3, "2026": 41}, {"next": 41, "year": 2026, "month": 1, "day": 1}),
    # yearly until November, monthly since
    ("{PREFIX}-{YY}{MM}-{####}", {"2026": 41, "2026/11": 3, "2026/12": 5}, {"next": 5, "year": 2026, "month": 12, "day": 1}),
    # a year pattern dropped for one with no period
    ("{PREFIX}-{####}", {"2026": 41, "*": 8}, {"next": 8}),
    # a financial-year pattern replaced by a yearly one leaves its own keys behind
    ("{PREFIX}-{YYYY}-{####}", {"2026-04-01": 30, "2025": 9, "2026": 4}, {"next": 4, "year": 2026, "month": 1, "day": 1}),
    # the pattern in force has not numbered yet: nothing to continue from
    ("{PREFIX}-{YYYY}-{####}", {"2026/11": 3}, {}),
])
def test_going_back_continues_from_the_counter_of_the_pattern_in_force(pattern, periods, expected):
    """After a change of number format a series holds counters of both formats. Going back a
    release continues from the latest period of the format in force, never from a counter the
    earlier format left, so the older release does not give a number again."""
    from celerp_docs.sequences import restore_counters

    restored = restore_counters({"invoice": {"prefix": "INV", "pattern": pattern, "period_counters": periods}})
    assert restored["invoice"] == {"prefix": "INV", "pattern": pattern, **expected}


def test_a_stored_compliance_record_refuses_the_downgrade():
    """A credential (kept by law) has nowhere to go in the older release, nor a financial-year
    numbering pattern: going back is refused while either exists, and with neither it drops the
    compliance tables and puts the counters back in the old shape."""
    from importlib import import_module

    from alembic_support import alembic_run
    from celerp_docs.sequences import convert_counters

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    revision = import_module("celerp.migrations.versions.v3q7c9s1o2p4_statutory_compliance")
    downgrade_refusal = revision.downgrade_refusal
    with throwaway_db("l10ncdown") as (_async_url, sync_url):
        upgrade_to(sync_url, "v3q7c9s1o2p4")
        (cid,) = _seed(sync_url, 1)
        engine = create_engine(sync_url)
        try:
            with engine.begin() as conn:
                assert downgrade_refusal(conn) is None
                conn.execute(text(
                    "INSERT INTO compliance_credentials (id, company_id, module, handle, label, fingerprint, "
                    "ciphertext, nonce) VALUES (gen_random_uuid(), CAST(:c AS uuid), 'm', 'h1', 'l', 'f', "
                    "'\\x00', '\\x00')"), {"c": cid})
                assert downgrade_refusal(conn) == (
                    "Cannot downgrade: tax compliance records exist, and the older release has nowhere to keep "
                    "them. Stay on this release: these records are kept by law.")
            with pytest.raises(RuntimeError, match="tax compliance records"):
                alembic_run(sync_url, "downgrade", B_HEAD)
            # A record written after the run's first check: the revision asks again under its lock.
            with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
                with pytest.raises(RuntimeError, match="tax compliance records"):
                    revision.downgrade()
            assert set(TABLES) <= _tables(sync_url)
            with engine.begin() as conn:
                assert conn.execute(text("SELECT count(*) FROM compliance_credentials")).scalar() == 1
                conn.execute(text("DELETE FROM compliance_credentials"))
            with engine.begin() as conn:
                sequences = {**OLD, "invoice": {**OLD["invoice"], "pattern": "{PREFIX}-{FY}-{####}"}}
                conn.execute(text("UPDATE companies SET settings = CAST(:s AS json) WHERE id = CAST(:c AS uuid)"),
                             {"s": json.dumps({"sequences": sequences}), "c": cid})
                refusal = downgrade_refusal(conn)
                assert f"company {cid} numbers documents by branch, authority range or financial year" in refusal
                assert "Stay on this release, or change that numbering back" in refusal
            with pytest.raises(RuntimeError, match="financial year"):
                alembic_run(sync_url, "downgrade", B_HEAD)
            assert set(TABLES) <= _tables(sync_url)
            with engine.begin() as conn:
                conn.execute(text("UPDATE companies SET settings = CAST(:s AS json) WHERE id = CAST(:c AS uuid)"),
                             {"s": json.dumps({"sequences": convert_counters(OLD, date(2026, 11, 20))}), "c": cid})
            alembic_run(sync_url, "downgrade", B_HEAD)
            assert not set(TABLES) & _tables(sync_url)
            restored = _sequences(sync_url, cid)
            assert {k: restored["invoice"][k] for k in ("next", "year", "month")} == {"next": 42, "year": 2026, "month": 11}
            assert restored["bill"]["next"] == 9 and "period_counters" not in restored["bill"]
        finally:
            engine.dispose()
