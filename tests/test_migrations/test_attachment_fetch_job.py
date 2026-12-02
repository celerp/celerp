# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""One fetch table holds both jobs: the attachments fetch of an import run and the Xero
snapshot fetch, which has no run yet. The revision keeps every attachments row, the CHECK
ties a run to the attachments job only, one snapshot fetch at a time per user in each company
and one with no company, and the downgrade deletes snapshot rows before it restores the run as required."""

from __future__ import annotations

import os
import pathlib
import re
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from .conftest import run_migration_ops

CREATED = "c7v8w9x0y1z2_migration_attachment_fetches"
VERSIONS = pathlib.Path(__file__).resolve().parents[2] / "celerp" / "migrations" / "versions"


def _job_revision() -> str:
    """The one later revision that changes the fetch table."""
    found = [p.stem for p in VERSIONS.glob("*.py")
             if p.stem != CREATED and re.search(r"migration_attachment_fetches", p.read_text())]
    assert len(found) == 1, found
    return found[0]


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
    revision = _job_revision()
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
