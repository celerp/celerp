"""A partial unique index refuses only what its predicate names on every dialect the schema is built on.

Module authors build the core tables on SQLite in their own tests (the module template's conftest does),
so a unique index that carries its predicate for PostgreSQL only becomes a full unique index there and
refuses rows Celerp accepts: two plain locations in one company, for example.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import celerp.models  # noqa: F401  (registers every core table on Base.metadata)
from celerp.models.base import Base
from celerp.models.company import Company, Location, WorkCenter


def _partial_unique_indexes():
    for table in Base.metadata.sorted_tables:
        for index in table.indexes:
            if index.unique and index.dialect_options["postgresql"].get("where") is not None:
                yield table.name, index


def test_every_partial_unique_index_has_the_same_predicate_on_sqlite():
    found = list(_partial_unique_indexes())
    assert found, "no partial unique index in the core schema: the scan would pass on nothing"
    missing = [
        f"{table}.{index.name}" for table, index in found
        if str(index.dialect_options["sqlite"].get("where")) != str(index.dialect_options["postgresql"]["where"])
    ]
    assert missing == []


@pytest.fixture()
def sqlite_session(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'core.db'}")
    tables = [Base.metadata.tables[n] for n in ("companies", "locations", "work_centers")]
    Base.metadata.create_all(engine, tables=tables)
    with Session(engine) as session:
        company = Company(id=uuid.uuid4(), name="Demo Co", slug=f"demo-{uuid.uuid4().hex[:8]}", settings={})
        session.add(company)
        session.commit()
        yield session, company.id
    engine.dispose()


@pytest.mark.parametrize("model,extra", [(Location, {"type": "warehouse"}), (WorkCenter, {})])
def test_many_plain_rows_and_one_default_per_company_on_sqlite(sqlite_session, model, extra):
    session, company_id = sqlite_session
    session.add_all([model(company_id=company_id, name=n, **extra) for n in ("Main", "Second", "Third")])
    session.add(model(company_id=company_id, name="Default", is_default=True, **extra))
    session.commit()
    session.add(model(company_id=company_id, name="Another default", is_default=True, **extra))
    with pytest.raises(IntegrityError):
        session.commit()
