# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""One fetch table holds both jobs: the attachments fetch of an import run and the Xero
snapshot fetch, which has no run yet. The revision keeps every attachments row, the CHECK
ties a run to the attachments job only, one snapshot fetch at a time per user in each company
and one with no company, and the downgrade deletes snapshot rows before it restores the run as required,
refusing while one still holds Xero access at the relay or a relay close is owed."""

from __future__ import annotations

import importlib
import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from .conftest import run_migration_ops

CREATED = "c7v8w9x0y1z2_migration_attachment_fetches"
JOB = "d5e2f8a3b0c4_attachment_fetch_job"
RELAY_CLOSES = "e7f4a9b1c2d5_relay_closes"
OWNER_KEYS = "f8a5b2c6d3e7_fetch_owner_keys"


@pytest.fixture()
def base_db():
    """An isolated schema with the tables the fetch table references, then the table as created."""
    base_url = os.environ["DATABASE_URL"].replace("+asyncpg", "+psycopg2")
    schema = f"fetchjob_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE SCHEMA "{schema}"'))
    admin.dispose()

    engine = create_engine(base_url, connect_args={"options": f"-csearch_path={schema}"})
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id UUID PRIMARY KEY, email TEXT NOT NULL)"))
        conn.execute(text("CREATE TABLE migration_runs (id UUID PRIMARY KEY)"))
    run_migration_ops(engine, CREATED)
    yield engine
    engine.dispose()

    admin = create_engine(base_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    admin.dispose()


def _user(conn) -> uuid.UUID:
    user_id = uuid.uuid4()
    conn.execute(text("INSERT INTO users (id, email) VALUES (:id, :email)"),
                 {"id": user_id, "email": f"{user_id.hex[:8]}@example.com"})
    return user_id


def _run(conn) -> uuid.UUID:
    run_id = uuid.uuid4()
    conn.execute(text("INSERT INTO migration_runs (id) VALUES (:id)"), {"id": run_id})
    return run_id


def _fetch(conn, user_id, run_id=None, job: str | None = None, company_id=None) -> uuid.UUID:
    fetch_id = uuid.uuid4()
    columns = "id, migration_run_id, started_by_user_id, operation_id, status, organisation, error, progress, created_at"
    values = ":id, :run, :user, :op, 'fetching', 'Demo Books', '', '{}', NOW()"
    if job is not None:
        columns += ", job"
        values += ", :job"
    if company_id is not None:
        columns += ", started_in_company_id"
        values += ", :company"
    conn.execute(text(f"INSERT INTO migration_attachment_fetches ({columns}) VALUES ({values})"),
                 {"id": fetch_id, "run": run_id, "user": user_id, "op": uuid.uuid4(), "job": job, "company": company_id})
    return fetch_id


def _rows(engine) -> dict:
    with engine.connect() as conn:
        return dict(conn.execute(text("SELECT id, job FROM migration_attachment_fetches")).all())


def _nullable(engine) -> str:
    with engine.connect() as conn:
        return conn.execute(text(
            "SELECT is_nullable FROM information_schema.columns WHERE table_schema = current_schema()"
            " AND table_name = 'migration_attachment_fetches' AND column_name = 'migration_run_id'")).scalar_one()


def test_attachment_fetch_job_migration_round_trip(base_db):
    revision = JOB
    with base_db.begin() as conn:
        user_id = _user(conn)
        existing = _fetch(conn, user_id, _run(conn))

    run_migration_ops(base_db, revision)
    assert _rows(base_db) == {existing: "attachments"}
    assert _nullable(base_db) == "YES"
    with base_db.connect() as conn:
        columns = set(conn.execute(text(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema()"
            " AND table_name = 'migration_attachment_fetches'")).scalars())
    assert {"job", "scan_owner", "scan_token", "started_in_company_id"} <= columns

    # A snapshot fetch has no run; an attachments fetch always has one.
    with pytest.raises(IntegrityError):
        with base_db.begin() as conn:
            _fetch(conn, user_id, _run(conn), job="snapshot")
    with pytest.raises(IntegrityError):
        with base_db.begin() as conn:
            _fetch(conn, user_id, None, job="attachments")
    with pytest.raises(IntegrityError):
        with base_db.begin() as conn:
            _fetch(conn, user_id, None)

    with base_db.begin() as conn:
        second_user = _user(conn)
        snapshot = _fetch(conn, user_id, None, job="snapshot")
        other = _fetch(conn, second_user, None, job="snapshot")
    # One snapshot fetch per user with no company, and one per user in each company.
    with pytest.raises(IntegrityError):
        with base_db.begin() as conn:
            _fetch(conn, user_id, None, job="snapshot")
    co_a, co_b = uuid.uuid4(), uuid.uuid4()
    with base_db.begin() as conn:
        in_a = _fetch(conn, user_id, None, job="snapshot", company_id=co_a)
        in_b = _fetch(conn, user_id, None, job="snapshot", company_id=co_b)
    with pytest.raises(IntegrityError):
        with base_db.begin() as conn:
            _fetch(conn, user_id, None, job="snapshot", company_id=co_a)
    assert _rows(base_db) == {existing: "attachments", snapshot: "snapshot", other: "snapshot",
                              in_a: "snapshot", in_b: "snapshot"}

    run_migration_ops(base_db, revision, "downgrade")
    with base_db.connect() as conn:
        assert conn.execute(text("SELECT id FROM migration_attachment_fetches")).scalars().all() == [existing]
    assert _nullable(base_db) == "NO"
    with pytest.raises(IntegrityError):
        with base_db.begin() as conn:
            _fetch(conn, user_id, None)


def test_a_read_goes_with_its_company_and_login_and_one_whose_company_is_gone_owes_its_close(base_db):
    """The owner keys revision: a read of a company already deleted goes, its relay fetch is
    owed a close, a live company's read stays and is deleted with that company from then on,
    and a read is deleted with the login that started it."""
    with base_db.begin() as conn:
        conn.execute(text("CREATE TABLE companies (id UUID PRIMARY KEY)"))
    run_migration_ops(base_db, JOB)
    run_migration_ops(base_db, RELAY_CLOSES)
    live, gone = uuid.uuid4(), uuid.uuid4()
    with base_db.begin() as conn:
        user_id = _user(conn)
        conn.execute(text("INSERT INTO companies (id) VALUES (:id)"), {"id": live})
        kept = _fetch(conn, user_id, None, job="snapshot", company_id=live)
        orphan = _fetch(conn, user_id, None, job="snapshot", company_id=gone)
        conn.execute(text("UPDATE migration_attachment_fetches SET cloud_id = 'cloud-' || left(id::text, 8)"))

    run_migration_ops(base_db, OWNER_KEYS)
    with base_db.connect() as conn:
        assert conn.execute(text("SELECT id FROM migration_attachment_fetches")).scalars().all() == [kept]
        assert conn.execute(text("SELECT cloud_id FROM migration_relay_closes")).scalars().all() == [
            f"cloud-{str(orphan)[:8]}"]
    with base_db.begin() as conn:
        conn.execute(text("DELETE FROM companies WHERE id = :id"), {"id": live})
    assert _rows(base_db) == {}
    with base_db.begin() as conn:  # a login's read goes with the login
        _fetch(conn, user_id, None, job="snapshot")
    with base_db.begin() as conn:
        conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})
    assert _rows(base_db) == {}

    run_migration_ops(base_db, OWNER_KEYS, "downgrade")
    with base_db.begin() as conn:
        user_id = _user(conn)
        _fetch(conn, user_id, None, job="snapshot", company_id=gone)
    assert len(_rows(base_db)) == 1
    with pytest.raises(IntegrityError):
        with base_db.begin() as conn:
            conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})


def _refusal(engine, module: str) -> str | None:
    declared = importlib.import_module(f"celerp.migrations.versions.{module}").downgrade_refusal
    with engine.connect() as conn:
        return declared(conn)


@pytest.mark.parametrize("status, refused", [("fetching", True), ("confirming", True), ("failed", False)])
def test_a_downgrade_refuses_while_a_read_holds_xero_access_or_a_close_is_owed(base_db, status, refused):
    """The released schema has no snapshot fetch and no owed close, so a downgrade that would
    forget a read still holding Xero access at the relay, or a close the relay has not
    confirmed, refuses before the schema changes and names them; a read that has ended (its
    close owed apart) goes, and with nothing open the downgrade runs."""
    with base_db.begin() as conn:
        conn.execute(text("CREATE TABLE companies (id UUID PRIMARY KEY)"))
    for revision in (JOB, RELAY_CLOSES, OWNER_KEYS):
        run_migration_ops(base_db, revision)
    with base_db.begin() as conn:
        _fetch(conn, _user(conn), None, job="snapshot")
        conn.execute(text("UPDATE migration_attachment_fetches SET cloud_id = 'cloud-open-read', status = :s"),
                     {"s": status})
        conn.execute(text("INSERT INTO migration_relay_closes (cloud_id, created_at) VALUES ('cloud-owed', NOW())"))
    run_migration_ops(base_db, OWNER_KEYS, "downgrade")

    assert "cloud-owed" in (_refusal(base_db, RELAY_CLOSES) or "")
    with pytest.raises(RuntimeError, match="cloud-owed"):
        run_migration_ops(base_db, RELAY_CLOSES, "downgrade")
    with base_db.begin() as conn:
        conn.execute(text("DELETE FROM migration_relay_closes"))
    assert _refusal(base_db, RELAY_CLOSES) is None
    run_migration_ops(base_db, RELAY_CLOSES, "downgrade")

    if refused:
        assert "cloud-open-read" in (_refusal(base_db, JOB) or "")
        with pytest.raises(RuntimeError, match="cloud-open-read"):
            run_migration_ops(base_db, JOB, "downgrade")
        assert list(_rows(base_db).values()) == ["snapshot"]
    else:
        assert _refusal(base_db, JOB) is None
        run_migration_ops(base_db, JOB, "downgrade")
        with base_db.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM migration_attachment_fetches")).scalar_one() == 0
