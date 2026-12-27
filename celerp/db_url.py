"""Database URL for synchronous engines.

The app runs on asyncpg. Alembic and the CLI's maintenance engines run
synchronously on psycopg2, the driver the app ships. The driver is named
explicitly because a bare postgresql:// URL resolves to whatever driver the
installed SQLAlchemy defaults to, which is not necessarily one the app ships.
"""
from __future__ import annotations

import os

import sqlalchemy as sa

# Set by the desktop app and by the commands that start the bundled PostgreSQL.
BUNDLED_ENV = "CELERP_DB_BUNDLED"


def sync_url(db_url: str) -> str:
    """The configured Postgres URL with its driver set to psycopg2."""
    scheme, sep, rest = db_url.partition("://")
    if not sep or scheme.split("+", 1)[0] != "postgresql":
        return db_url
    return f"postgresql+psycopg2://{rest}"


def same_database(a: str | sa.engine.URL, b: str | sa.engine.URL) -> bool:
    """Whether two URLs name one database, whatever driver each names."""
    a, b = sa.engine.make_url(a), sa.engine.make_url(b)
    return ((a.host, a.port, a.database, dict(a.query))
            == (b.host, b.port, b.database, dict(b.query)))


def database_name(db_url: str) -> str:
    """What tells this database from another one in a file kept between starts, with no user or
    password: its address, or "bundled" for the one Celerp runs itself, whose port can change.
    What started that one says so in BUNDLED_ENV."""
    if os.environ.get(BUNDLED_ENV):
        return "bundled"
    url = sa.engine.make_url(db_url)
    host = str(url.query.get("host") or url.host or "localhost")
    return f"{'localhost' if host in ('127.0.0.1', '::1') else host}:{url.port or 5432}/{url.database}"
