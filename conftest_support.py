# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Side-effect-free helpers for the root conftest.

Kept in a separate module (never collected as a test, never provisions a
database on import) so the per-worker config-isolation rule can be unit tested
without importing the root conftest, which spins up Postgres at import time.
"""
from __future__ import annotations

import atexit
import os
import sys
import tempfile
import uuid
from collections.abc import MutableMapping

_CONFIG_PREFIX = "celerp-test-config-"
_DATA_PREFIX = "celerp-test-data-"
_RUN_VAR = "CELERP_TEST_RUN"
_SESSION_VAR = "CELERP_TEST_SESSION"


def worker_label(environ: MutableMapping[str, str]) -> str:
    """This process's name in its test run: the run, then the xdist worker ("main" outside one),
    then the process id for a session started inside another session's process.

    The controller's conftest runs first and records a fresh run id in *environ*; its
    workers inherit that environment, so every worker of one run shares the run id and
    two runs on one machine at once never do. A label by worker alone was the same
    "gw1" in both runs, so their per-worker files were one file.

    A pytest that a test starts inherits that test's whole environment, run and worker
    included, so by those alone it was its parent: it recreated the parent's database empty
    under the parent's later tests, and its exit removed the parent's config and data
    directory. So the label a session takes is recorded in *environ*. A session is top-level
    only when none is recorded, or when it is an xdist worker of a top-level controller
    ("<run>-main"); any other session adds its process id. That covers a nested session's
    own xdist workers and a child that dropped the worker variable, which by worker alone
    were a sibling worker or the controller.
    """
    run = environ.setdefault(_RUN_VAR, uuid.uuid4().hex[:12])
    worker = environ.get("PYTEST_XDIST_WORKER")
    label = f"{run}-{worker or 'main'}"
    taken = environ.get(_SESSION_VAR)
    if taken and not (worker and taken == f"{run}-main"):
        label = f"{label}-{os.getpid()}"
    environ[_SESSION_VAR] = label
    return label


def _is_own(path: str | None, prefix: str, tmpdir: str | None) -> bool:
    if path is None:
        return False
    tmpdir = tmpdir or tempfile.gettempdir()
    return os.path.dirname(path) == tmpdir and os.path.basename(path).startswith(prefix)


def is_own_test_config(path: str | None, tmpdir: str | None = None) -> bool:
    """True for a config path this harness itself created (our per-worker temp).

    Used to tell an inherited value we set from a genuine external CELERP_CONFIG:
    only the former may be recomputed per worker, the latter is always honored.
    """
    return _is_own(path, _CONFIG_PREFIX, tmpdir)


def resolve_worker_config(existing: str | None, worker: str, tmpdir: str | None = None) -> str:
    """Return the config.toml path this worker must use.

    An xdist worker inherits the controller process's environment, where the root
    conftest already ran and set CELERP_CONFIG to the controller's ("main") path.
    A plain setdefault would then leave every worker pointing at that one shared
    file, so concurrent read/write across workers corrupts it mid-write (a torn
    file fails tomllib.load and 500s unrelated requests). So whenever the inherited
    value is one of our own temp paths (or unset), recompute it for THIS worker; a
    genuine external CELERP_CONFIG is always left untouched.
    """
    tmpdir = tmpdir or tempfile.gettempdir()
    own = os.path.join(tmpdir, f"{_CONFIG_PREFIX}{worker}.toml")
    if existing is None or is_own_test_config(existing, tmpdir):
        return own
    return existing


def resolve_worker_data_dir(existing: str | None, worker: str, tmpdir: str | None = None) -> str:
    """Return the data directory (DATA_DIR) this worker must use.

    Unset, settings.data_dir is one folder for the installation, shared by every
    worker and by the Celerp installed on this computer, if any. Runtime state kept
    there (uploads, caches, the System Recovery in-progress marker that puts the
    API into maintenance) would then cross from one process into another. Same
    rule as resolve_worker_config: our own temp path or unset is recomputed per
    worker, a genuine external DATA_DIR is always honored.
    """
    tmpdir = tmpdir or tempfile.gettempdir()
    own = os.path.join(tmpdir, f"{_DATA_PREFIX}{worker}")
    if existing is None or _is_own(existing, _DATA_PREFIX, tmpdir):
        return own
    return existing


def _replace_worker_db(url: str, worker: str, create: bool) -> str:
    """Drop the database <base>_<worker> on the server of *url* (the base), then create it
    empty when *create*; return its asyncpg URL. Only connections this role holds on it are
    ended first; the base database itself is never touched."""
    import re
    from urllib.parse import urlsplit, urlunsplit
    import psycopg2

    parts = urlsplit(url.replace("+asyncpg", ""))
    base_db = parts.path.lstrip("/") or "postgres"
    worker_db = f"{base_db}_{re.sub(r'[^a-zA-Z0-9]', '_', worker)}"
    conn = psycopg2.connect(host=parts.hostname, port=parts.port, user=parts.username,
                            password=parts.password, dbname=base_db)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid() AND usename = current_user",
                (worker_db,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{worker_db}"')
            if create:
                cur.execute(f'CREATE DATABASE "{worker_db}"')
    finally:
        conn.close()
    return urlunsplit(parts._replace(path=f"/{worker_db}")).replace(
        "postgresql://", "postgresql+asyncpg://")


def provision_worker_db(url: str, worker: str) -> str:
    """Create an empty database <base>_<worker> on the shared server; return its asyncpg URL.

    The worker database is the run's own throwaway, but its name is reused by every
    run against the same base. A run that stopped before its teardown leaves rows
    behind (one leftover User makes every later first-user registration answer
    "System already bootstrapped"), and create_all never changes a leftover table.
    So an existing one is dropped and created again.
    """
    return _replace_worker_db(url, worker, create=True)


TEST_DATABASE_VAR = "CELERP_TEST_DATABASE_URL"
# The container the run started, set only by provision_test_database for the xdist workers.
_PROVISIONED_VAR = "CELERP_TEST_PROVISIONED_DATABASE_URL"
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class RefusedTestDatabase(Exception):
    """CELERP_TEST_DATABASE_URL names a server the tests may not use."""


def opted_in_test_database(environ: MutableMapping[str, str]) -> str | None:
    """The existing Postgres the run may use, or None when the run starts its own container.

    Only CELERP_TEST_DATABASE_URL opts in, never the application's DATABASE_URL: an .env can
    carry a staging or production one, and the run drops and creates databases on its server.
    The opt-in must name a database with "test" in its name on this machine.
    """
    from urllib.parse import parse_qs, urlsplit

    url = environ.get(TEST_DATABASE_VAR, "")
    if not url:
        return None
    parts = urlsplit(url)
    host = parts.hostname or (parse_qs(parts.query).get("host") or [""])[0]
    name = parts.path.lstrip("/")
    if (parts.scheme.split("+")[0] in ("postgresql", "postgres") and "test" in name
            and (host in _LOCAL_HOSTS or host == "" or host.startswith("/"))):
        return url
    raise RefusedTestDatabase(
        f'{TEST_DATABASE_VAR} must name a Postgres database with "test" in its name on this machine '
        f"(localhost, 127.0.0.1, ::1 or a unix socket); got database {name!r} on {host or 'a socket'!r}. "
        "Unset it to run the tests on a throwaway container.")


def provision_test_database(environ: MutableMapping[str, str], start_container, label: str) -> str:
    """Point DATABASE_URL at the test database of the session *label* (worker_label) and return it.

    *start_container* starts a throwaway Postgres and returns its URL; it runs only without an
    opt-in, and the xdist workers use that container as is, at whatever host Docker gives it
    (only an opt-in is held to this machine). A worker gets its own database on the server, and
    so does a session started inside another, which drops it again at exit: its name carries a
    process id, so no later run reuses it.
    The server's settings are never changed: a server the harness starts gets its durability
    settings at start, any other keeps its own.
    """
    url = opted_in_test_database(environ) or environ.get(_PROVISIONED_VAR)
    if url is None:
        url = environ[_PROVISIONED_VAR] = start_container()
    session = label.split("-", 1)[1]  # the worker ("main" outside xdist), then a process id when nested
    if session != "main":
        base, url = url, provision_worker_db(url, session)
        if "-" in session:
            atexit.register(_replace_worker_db, base, session, False)
    environ["DATABASE_URL"] = url
    return url


def skip_relay_check_in(set_attr=setattr) -> None:
    """Boot the API without checking in with the relay, with or without a relay token: both
    boot-time check-ins do nothing. *set_attr* is ``monkeypatch.setattr`` in a test (undone
    after it) or ``setattr`` in a child process that boots the app."""
    import celerp.main as main_mod

    async def _skipped(*_args, **_kwargs) -> None:
        return None

    for name in ("_try_auto_activate", "_try_sync_existing_entitlement"):
        set_attr(main_mod, name, _skipped)


_SESSION_BINDINGS = ("SessionLocal", "LifecycleSessionLocal", "get_session_ctx", "get_lifecycle_session_ctx")


def restore_session_bindings() -> list[str]:
    """Point every app module's own copy of a celerp.db session factory back at celerp.db's.

    A module that does ``from celerp.db import get_session_ctx`` binds whatever celerp.db
    holds when it is first imported. Imported first inside a test that monkeypatched
    celerp.db (to a scratch database or the test session), it keeps the patched factory
    after monkeypatch restores celerp.db, and every later test on the worker uses it.
    Returns the bindings it repaired."""
    import celerp.db as db

    repaired = []
    for name, module in list(sys.modules.items()):
        if module is None or module is db or not name.startswith(("celerp", "ui")):
            continue
        for attr in _SESSION_BINDINGS:
            held = module.__dict__.get(attr)
            if held is not None and held is not getattr(db, attr):
                setattr(module, attr, getattr(db, attr))
                repaired.append(f"{name}.{attr}")
    return repaired
