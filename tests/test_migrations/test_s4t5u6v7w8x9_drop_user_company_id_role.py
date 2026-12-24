# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A downgrade below the revision that made the company links the one home of a user's company
refuses, by id, while any user belongs to no company, and leaves the rows and schema as they
were; when every user has a company it goes through and gives each user that company back."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text

from alembic_support import alembic_run

from .conftest import schema_of, throwaway_db, upgrade_to

_AT, _BELOW = "s4t5u6v7w8x9", "r3s4t5u6v7w8"
_CO, _LINKED, _ALONE = ("00000000-0000-0000-0000-00000000000c", "00000000-0000-0000-0000-0000000000a1",
                        "00000000-0000-0000-0000-0000000000a2")


def _seed(sync_url: str, *, alone: bool) -> None:
    eng = create_engine(sync_url)
    try:
        with eng.begin() as conn:
            for uid in (_LINKED, _ALONE) if alone else (_LINKED,):
                conn.execute(text("INSERT INTO users (id, email, name, is_active, created_at) "
                                  "VALUES (:u, :u || '@t.test', 'U', TRUE, now())"), {"u": uid})
            conn.execute(text("INSERT INTO companies (id, name, slug, settings, created_at) "
                              "VALUES (:c, 'Co', 'co', '{}', now())"), {"c": _CO})
            conn.execute(text("INSERT INTO user_companies (id, user_id, company_id, role, is_active) "
                              "VALUES (gen_random_uuid(), :u, :c, 'owner', TRUE)"), {"u": _LINKED, "c": _CO})
    finally:
        eng.dispose()


def _read(sync_url: str, sql: str):
    eng = create_engine(sync_url)
    try:
        with eng.connect() as conn:
            return conn.execute(text(sql)).all()
    finally:
        eng.dispose()


def test_a_user_with_no_company_stops_the_downgrade_by_id():
    with throwaway_db("user_role_down") as (_, sync_url):
        upgrade_to(sync_url, _AT)
        _seed(sync_url, alone=True)
        before = schema_of(sync_url)
        with pytest.raises(RuntimeError, match=f"user {_ALONE}"):
            alembic_run(sync_url, "downgrade", _BELOW)
        assert _read(sync_url, "SELECT version_num FROM alembic_version") == [(_AT,)]
        assert len(_read(sync_url, "SELECT id FROM users")) == 2
        assert schema_of(sync_url) == before


def test_every_user_with_a_company_downgrades_with_it():
    with throwaway_db("user_role_down_ok") as (_, sync_url):
        upgrade_to(sync_url, _AT)
        _seed(sync_url, alone=False)
        alembic_run(sync_url, "downgrade", _BELOW)
        assert _read(sync_url, "SELECT version_num FROM alembic_version") == [(_BELOW,)]
        assert [tuple(map(str, r)) for r in _read(sync_url, "SELECT id, company_id, role FROM users")] == \
            [(_LINKED, _CO, "owner")]
