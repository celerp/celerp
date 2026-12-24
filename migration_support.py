# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Shared harness for the company migration lifecycle tests.

A small in-test source adapter and sink stand in for real sources and domain
modules, so the runner, scan store and routes are exercised without depending
on any one source format. The fake source file is a magic header followed by a
JSON description of the source it pretends to be.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import tracemalloc
import uuid
import zipfile
from collections.abc import AsyncIterator, Sequence
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from celerp.importers.adapters.base import (
    ArtifactSpec,
    DetectionResult,
    MappingQuestion,
    MigrationDecisions,
    ScanError,
    SourceScan,
)
from celerp.importers.schema import (
    CIFCompanyProfile,
    CIFCoverageEntry,
    CIFImportBundle,
    CIFImportManifest,
    CIFJournalEntry,
    CIFJournalLine,
    CIFLocation,
    CIFMode,
    CIFTolerance,
    ReconciliationExpectation,
    ReconciliationExpectations,
    ReconciliationMeasure,
)
from celerp.importers.sinks import DestinationMeasurement, SinkBatchResult, SinkEntityMapping
from test_helpers import DATABASE_URL, worker_state_tables
from ui.i18n import t

# Every run-scoped endpoint, as (method, path suffix).
RUN_ROUTES = (("get", ""), ("get", "/reconciliation"), ("get", "/reconciliation/pack"),
              ("post", "/start"), ("post", "/cancel"), ("post", "/finalize"), ("post", "/discard"),
              ("get", "/xero-attachments"), ("post", "/xero-attachments"), ("post", "/xero-attachments/stop"))


def run_route(client, method: str, url: str, headers: dict):
    """Call a RUN_ROUTES endpoint with the body it needs to reach its owner check: a stop
    names the operation it acts on."""
    body = {"json": {"operation_id": str(uuid.uuid4())}} if url.endswith("/xero-attachments/stop") else {}
    return getattr(client, method)(url, headers=headers, **body)

FAKE_MAGIC = b"FAKESRC1\n"
FAKE_KEY = "fake_source"
OWNER_EMAIL = "owner@example.com"
OWNER_PASSWORD = "ownerpw123"


def fake_spec(**overrides) -> dict:
    """A clean, migratable fake source: a company, three locations and one journal."""
    spec = {
        "company": "Fake Co",
        "currency": "USD",
        "schema": "7",
        "period": ["2026-01-01", "2026-03-31"],
        "first_transaction": "2026-01-05",
        "locations": 3,
        "journal": True,
        "coverage": [
            {"source_type": "Company", "count": 1, "coverage_class": "mapped", "target": "company"},
            {"source_type": "Location", "count": 3, "coverage_class": "mapped", "target": "location"},
            {"source_type": "Payment", "count": 1, "coverage_class": "mapped", "target": "settlement"},
        ],
        "questions": [],
        "expected_locations": None,
    }
    spec.update(overrides)
    return spec


def fake_bytes(spec: dict | None = None) -> bytes:
    return FAKE_MAGIC + json.dumps(spec or fake_spec()).encode()


def _read(artifacts) -> dict:
    return json.loads(artifacts[0].path.read_bytes()[len(FAKE_MAGIC):])


class FakeAdapter:
    key = FAKE_KEY
    display_name = "Fake source"
    adapter_version = "1"
    accepts = ""

    def __init__(self, max_bytes: int = 64 * 1024 * 1024) -> None:
        self.artifact_specs = (ArtifactSpec("source_file", "Source file", (".fake",), max_bytes),)
        self.inspect_calls = 0

    def detect(self, artifacts) -> DetectionResult:
        if len(artifacts) == 1 and artifacts[0].path.read_bytes()[: len(FAKE_MAGIC)] == FAKE_MAGIC:
            return DetectionResult(True)
        return DetectionResult(False, "Not a fake source file.")

    def inspect(self, artifacts, company=None) -> SourceScan:
        self.inspect_calls += 1
        spec = _read(artifacts)
        if spec.get("unreadable"):
            raise ScanError("This file is damaged.")
        counts = {"Location": spec["locations"], "Payment": 1 if spec["journal"] else 0}
        counts = {k: v for k, v in counts.items() if v}
        return SourceScan(
            source_system=FAKE_KEY,
            source_schema_version=spec["schema"],
            company_name=spec["company"],
            base_currency=spec["currency"],
            period_start=date.fromisoformat(spec["period"][0]),
            period_end=date.fromisoformat(spec["period"][1]),
            currencies=(spec["currency"],),
            object_counts=counts,
            features=("locations",),
            coverage=tuple(CIFCoverageEntry(**c) for c in spec["coverage"]),
            questions=tuple(MappingQuestion(**{**q, "options": tuple(q["options"])}) for q in spec["questions"]),
        )

    def build_manifest(self, artifacts, decisions: MigrationDecisions) -> CIFImportManifest:
        spec = _read(artifacts)
        if decisions.mode == CIFMode.CUTOVER:
            if decisions.cutover_date < date.fromisoformat(spec["first_transaction"]):
                raise ScanError(t("migration.err_cutover_before_first"))
        common = {"source_system": FAKE_KEY}
        journals = []
        if spec["journal"]:
            journals.append(CIFJournalEntry(
                **common, source_type="Payment", source_external_id="pay-1:journal", fallback=True,
                entry_date=date.fromisoformat(spec["first_transaction"]),
                lines=[CIFJournalLine(account_external_id="1000", debit=Decimal("5")),
                       CIFJournalLine(account_external_id="2000", credit=Decimal("5"))],
            ))
        bundle = CIFImportBundle(
            company=CIFCompanyProfile(**common, source_type="Company", source_external_id="company",
                                      name=spec["company"], base_currency=spec["currency"]),
            locations=[CIFLocation(**common, source_type="Location", source_external_id=f"loc-{i}",
                                   name=f"Store {i}") for i in range(1, spec["locations"] + 1)],
            journals=journals,
        )
        return CIFImportManifest(
            source=spec["company"], source_system=FAKE_KEY, source_schema_version=spec["schema"],
            adapter_version=self.adapter_version, mode=decisions.mode, cutover_date=decisions.cutover_date,
            exported_at=datetime(2026, 4, 1, tzinfo=timezone.utc), bundle=bundle,
            coverage=[CIFCoverageEntry(**c) for c in spec["coverage"]],
        )

    def source_expectations(self, artifacts, decisions) -> ReconciliationExpectations:
        spec = _read(artifacts)
        expected = spec["expected_locations"]
        rows = [ReconciliationExpectation(
            measure=ReconciliationMeasure.DOCUMENT_COUNT, key="Location",
            expected=Decimal(spec["locations"] if expected is None else expected),
            tolerance=CIFTolerance(kind="exact"),
        )]
        for extra in spec.get("extra_expectations", []):
            rows.append(ReconciliationExpectation(
                measure=extra["measure"], key=extra.get("key", ""), expected=Decimal(extra["expected"]),
                tolerance=CIFTolerance(kind="exact"),
            ))
        return ReconciliationExpectations(expectations=rows, unread=spec.get("unread", {}))

    def read_attachment(self, artifacts, decisions, key: str) -> bytes:
        raise ScanError("The fake source carries no attachments.")


class FakeSink:
    """Writes locations with deterministic ids, so a replayed batch is skipped, not duplicated."""

    key = "fake"
    groups = frozenset({"company", "locations", "journals"})

    def __init__(self, batch_size: int = 2) -> None:
        self.batch_size = batch_size
        self.fail_on: dict[str, int] = {}        # source_external_id -> remaining failures
        self.on_batch = None                      # async callable(context, records), run before writing
        self.reconcile_error: Exception | None = None
        self.events: list[tuple] = []
        self.keys: list[str] = []

    async def import_batch(self, context, records: Sequence) -> SinkBatchResult:
        self.events.append(("import_batch", [r.source_external_id for r in records]))
        if self.on_batch is not None:
            await self.on_batch(context, records)
        result = SinkBatchResult()
        for record in records:
            if self.fail_on.get(record.source_external_id, 0) > 0:
                self.fail_on[record.source_external_id] -= 1
                raise RuntimeError(f"Sink failed on {record.source_external_id}.")
            self.keys.append(context.idempotency_key(record, "create"))
            if isinstance(record, CIFCompanyProfile):
                target, entity_type, created = str(context.company_id), "company", False
            elif isinstance(record, CIFLocation):
                target = str(uuid.uuid5(context.run_id, record.source_external_id))
                entity_type = "location"
                inserted = await context.session.execute(text(
                    "INSERT INTO locations (id, company_id, name, type, is_default, created_at) "
                    "VALUES (:id, :cid, :name, 'store', false, now()) ON CONFLICT (id) DO NOTHING RETURNING id"
                ), {"id": target, "cid": context.company_id, "name": record.name})
                created = inserted.first() is not None
            else:
                target, entity_type, created = str(uuid.uuid5(context.run_id, record.source_external_id)), "journal_entry", True
            if created:
                result.created += 1
            else:
                result.skipped += 1
            result.mappings.append(SinkEntityMapping(
                record.source_type, record.source_external_id, entity_type, target,
                "created" if created else "skipped",
            ))
        return result

    async def reconcile(self, context, expectations) -> list[DestinationMeasurement]:
        if self.reconcile_error is not None:
            raise self.reconcile_error
        count = (await context.session.execute(
            text("SELECT count(*) FROM locations WHERE company_id = :cid"), {"cid": context.company_id}
        )).scalar_one()
        return [DestinationMeasurement(ReconciliationMeasure.DOCUMENT_COUNT, "Location", None, Decimal(count))]


async def _chunks(data: bytes, size: int = 1024) -> AsyncIterator[bytes]:
    for i in range(0, len(data), size):
        yield data[i:i + size]


def zipped(files: Sequence[tuple[str, bytes]], folder: str = "export") -> bytes:
    """Several exported files packed as the one zip an upload takes, the same bytes on
    every call (each entry dated 1980-01-01, not the time it was packed)."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data in files:
            z.writestr(zipfile.ZipInfo(f"{folder}/{name}"), data)
    return out.getvalue()


async def upload_parts(*files: tuple[str, bytes], source: str | None = None):
    from celerp.services.migration_scan_store import UploadPart as StoreUploadPart
    if source is not None:
        yield StoreUploadPart("source", None, _chunks(source.encode()))
    for name, data in files:
        yield StoreUploadPart("files", name, _chunks(data))


def multipart(*files: tuple[str, bytes]) -> list:
    return [("files", (name, data, "application/octet-stream")) for name, data in files]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
def migration_env(tmp_path, monkeypatch):
    """Point the data dir at tmp, register the fake source and Manager adapter,
    register only the fake sink, and record scheduled runner tasks instead of starting
    them. The app already serves the migrations routes (celerp.main)."""
    from celerp.config import settings
    from celerp.importers import sinks
    from celerp.importers.adapters import registry
    from celerp.importers.adapters.manager_io.adapter import ManagerIOAdapter
    from celerp.services import migrations

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    adapter = FakeAdapter()
    monkeypatch.setattr(registry, "_ADAPTERS", (adapter, ManagerIOAdapter()))
    sink = FakeSink()
    monkeypatch.setattr(sinks, "_SINKS", {sink.key: sink})
    scheduled: list[uuid.UUID] = []
    monkeypatch.setattr(migrations, "schedule_run", lambda run_id: scheduled.append(run_id))
    return {"adapter": adapter, "sink": sink, "scheduled": scheduled, "data_dir": tmp_path}


@pytest.fixture
def code_config(tmp_path, monkeypatch):
    """Point config at a temp file that requires a known setup code."""
    from celerp.config import write_config
    cf = tmp_path / "celerp" / "config.toml"
    monkeypatch.setenv("CELERP_CONFIG", str(cf))
    code = "abcd1234"
    write_config({
        "database": {"url": "postgresql+asyncpg://x/y"},
        "auth": {"jwt_secret": "s" * 64, "setup_code_hash": hashlib.sha256(code.encode()).hexdigest()},
        "server": {"api_port": 8000, "ui_port": 8080, "headless": True},
        "cloud": {"token": ""},
    })
    return code


@pytest_asyncio.fixture
async def real_engine(_db_engine, monkeypatch):
    """A NullPool engine with production request timeouts on the worker DB, used as
    celerp.db.engine so the runner's own connections see committed test data."""
    import celerp.db

    engine = create_async_engine(
        DATABASE_URL, poolclass=NullPool,
        connect_args=celerp.db.REQUEST_CONNECT_ARGS,
    )

    from celerp.services.runtime_state import _drain_cache_bust

    tables = ", ".join(worker_state_tables())

    async def _truncate():
        async with engine.begin() as conn:
            await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
        _drain_cache_bust()

    await _truncate()
    monkeypatch.setattr(celerp.db, "engine", engine)
    try:
        yield engine
    finally:
        await _truncate()
        await engine.dispose()


def maker(engine):
    return lambda: AsyncSession(bind=engine, expire_on_commit=False)


async def assert_rebuilds_from_ledger(engine, company_id) -> None:
    """Replaying the company's ledger gives back exactly the records the import stored."""
    from celerp.models.projections import Projection
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company

    async def stored() -> dict:
        async with maker(engine)() as s:
            rows = (await s.scalars(select(Projection).where(Projection.company_id == company_id))).all()
            return {(p.entity_type, p.entity_id): p.state for p in rows}

    before = await stored()
    assert before
    async with maker(engine)() as s:
        await lock_company(s, company_id)
        await ProjectionEngine.rebuild(s, company_id)
        await s.commit()
    assert await stored() == before


async def count(engine, table: str, where: str = "", **params) -> int:
    async with engine.connect() as conn:
        sql = f"SELECT count(*) FROM {table}" + (f" WHERE {where}" if where else "")
        return (await conn.execute(text(sql), params)).scalar_one()


@pytest_asyncio.fixture
async def rules_bind(real_engine):
    """Reach the database, for the test, as a role row security rules bind. A superuser or
    a role allowed to bypass them reads and deletes every row whatever the rules say, so
    where the database is reached as one, the test runs as a plain role made for it and
    granted the schema's tables."""
    from sqlalchemy import event

    async def bypasses() -> bool:
        async with real_engine.connect() as conn:
            return (await conn.execute(text(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"))).scalar_one()

    def as_role(dbapi_connection, _record):
        # Committed, so a later rollback on the connection (such as setting its isolation
        # level) does not undo it.
        cursor = dbapi_connection.cursor()
        cursor.execute(f"SET ROLE {role}")
        cursor.close()
        dbapi_connection.commit()

    role = None
    if await bypasses():
        role = f"rules_bind_{uuid.uuid4().hex[:12]}"
        async with real_engine.begin() as conn:
            schema = (await conn.execute(text("SELECT quote_ident(current_schema())"))).scalar_one()
            for sql in (f"CREATE ROLE {role} NOSUPERUSER NOBYPASSRLS NOLOGIN",
                        f"GRANT USAGE, CREATE ON SCHEMA {schema} TO {role}",
                        f"GRANT ALL ON ALL TABLES IN SCHEMA {schema} TO {role}",
                        f"GRANT ALL ON ALL SEQUENCES IN SCHEMA {schema} TO {role}"):
                await conn.execute(text(sql))
        event.listen(real_engine.sync_engine, "connect", as_role)
    try:
        assert not await bypasses()
        yield
    finally:
        if role:
            event.remove(real_engine.sync_engine, "connect", as_role)
            async with real_engine.begin() as conn:
                await conn.execute(text(f"DROP OWNED BY {role}"))
                await conn.execute(text(f"DROP ROLE {role}"))


async def staged_run(engine, *, spec: dict | None = None, decisions: dict | None = None,
                     start: bool = True, email: str = OWNER_EMAIL):
    """Commit an owner, a staged inactive company and a run built through the real
    scan store and service calls. Returns (run_id, company_id, user_id)."""
    from celerp.models.company import User
    from celerp.services import migration_scan_store as store
    from celerp.services import migrations, provisioning

    async with maker(engine)() as s:
        first = await s.scalar(select(User.id).limit(1)) is None
        user = User(email=email, name="Owner", is_install_owner=first)
        s.add(user)
        await s.flush()
        owner = store.company_owner(user.id, uuid.uuid4())
        scan = await store.create_scan(upload_parts(("books.fake", fake_bytes(spec))), owner=owner)
        scan, chosen = migrations.decide(scan, decisions or {"mode": "full_history"})
        scan = store.save_decisions(scan, chosen)
        company = await provisioning.provision_migration_company(s, owner=user, company_name="Fake Co")
        run = await migrations.create_run(s, company=company, user=user, scan=scan, decisions=chosen)
        ids = run.id, company.id, user.id
        await s.commit()
        await migrations.claim_source(s, run.id, token=scan.token, start=start)
        return ids


async def load_run(engine, run_id):
    from celerp.models.migration import MigrationRun
    async with maker(engine)() as s:
        return await s.get(MigrationRun, run_id)


async def resume_run(engine, run_id) -> None:
    """Request a start of a stopped run as its owner, then run it to its next stop."""
    from celerp.services import migrations

    async with maker(engine)() as s:
        run = await migrations.get_owned_migration_run(s, run_id, (await load_run(engine, run_id)).created_by_user_id)
        await migrations.request_start(s, run)
        await s.commit()
    await migrations.run_migration(run_id)


async def creator_run(session, run_id):
    """The run as its creator controls it, through the service's ownership check."""
    from celerp.models.migration import MigrationRun
    from celerp.services import migrations
    run_id = uuid.UUID(str(run_id))
    creator = (await session.get(MigrationRun, run_id)).created_by_user_id
    return await migrations.get_owned_migration_run(session, run_id, creator)


def smoke_records():
    """The packaged smoke's script (scripts/smoke_records.py), which is not a package."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent / "scripts" / "smoke_records.py"
    spec = importlib.util.spec_from_file_location("smoke_records", path)
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    return smoke


def posting_choices_from(readiness: list[dict]) -> dict:
    """The posting accounts a user finishing a migration would pick, by the rule the
    packaged smoke uses on a running copy."""
    return smoke_records().posting_choices(readiness)


async def finalize_run(session, run):
    """Finish ``run`` the way a user would, choosing its posting accounts."""
    from celerp.services import migrations
    from celerp.services.posting_readiness import readiness

    choices = posting_choices_from(await readiness(session, run.company_id) or [])
    return await migrations.finalize(session, run, choices)


async def finalize_body(client, headers: dict, run_id) -> dict:
    """The finalize request body a user would send for ``run_id``."""
    r = await client.get(f"/migrations/{run_id}/posting-accounts", headers=headers)
    assert r.status_code == 200, r.text
    return posting_choices_from(r.json()["roles"])


@pytest_asyncio.fixture
async def real_client(real_engine, monkeypatch):
    """An API client whose request sessions commit for real on `real_engine`, so
    routes, the runner and concurrent requests all see the same committed state.

    Patches go through `monkeypatch` (which `real_engine` also holds), so a test that
    patches one of the same names is undone in order and never leaks a patch."""
    from contextlib import asynccontextmanager
    from unittest.mock import MagicMock

    from httpx import ASGITransport, AsyncClient

    from celerp.db import get_session
    from celerp.main import app

    async def _session():
        async with maker(real_engine)() as s:
            yield s

    @asynccontextmanager
    async def _session_ctx():
        async with maker(real_engine)() as s:
            yield s

    monkeypatch.setattr("celerp.gateway.client._client", MagicMock())
    monkeypatch.setattr("celerp.gateway.state.get_session_token", MagicMock(return_value="test-session-token"))
    monkeypatch.setattr("celerp.middleware.get_session_ctx", _session_ctx)
    app.dependency_overrides[get_session] = _session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.pop(get_session, None)


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def scan_upload(client, data: bytes, *, token: str | None = None, source: str | None = None,
                      name: str = "books.fake", headers: dict | None = None):
    path = "/migrations/scan" if token else "/migrations/bootstrap/scan"
    return await client.post(path, files=multipart((name, data)),
                             data={"source": source} if source else None,
                             headers={**(auth(token) if token else {}), **(headers or {})})


def recognition_peak(monkeypatch) -> list[int]:
    """The peak memory each scan traces while it recognises its upload (or refuses it), from zero:
    the upload itself, which the test client and the route hold, is not counted."""
    from celerp.services import migration_scan_store as store

    peaks: list[int] = []
    recognise = store._recognise

    def traced(*args, **kwargs):
        tracemalloc.start()
        try:
            return recognise(*args, **kwargs)
        finally:
            peaks.append(tracemalloc.get_traced_memory()[1])
            tracemalloc.stop()

    monkeypatch.setattr(store, "_recognise", traced)
    return peaks


async def save_decisions(client, scan_token: str, *, token: str | None = None, **decisions):
    path = "/migrations/scan/decisions" if token else "/migrations/bootstrap/decisions"
    body = {"scan_token": scan_token, "mode": "full_history", "cutover_date": None,
            "mappings": {}, "prepared_by": None, **decisions}
    return await client.post(path, json=body, headers=auth(token) if token else {})


async def migrate_as_owner(client, owner_token: str, spec: dict | None = None,
                           company_name: str = "Moved Co", **decisions):
    """Scan, decide and start from an owner's session, which stays on its own company. Returns the run id."""
    r = await scan_upload(client, fake_bytes(spec), token=owner_token)
    assert r.status_code == 200, r.text
    scan_token = r.json()["scan_token"]
    r = await save_decisions(client, scan_token, token=owner_token, **decisions)
    assert r.status_code == 200, r.text
    r = await client.post("/migrations/start-from-scan", headers=auth(owner_token),
                          json={"scan_token": scan_token, "company_name": company_name, "timezone": "UTC"})
    assert r.status_code == 201, r.text
    return r.json()["run_id"]


class Interrupted(BaseException):
    """The process stopping mid-step (a shutdown, a crash): not a refusal."""


def interrupt_after(monkeypatch, module, name: str, when=lambda *a, **k: True, before: bool = False) -> None:
    """Stop the process once, right after (or before) `module.name` runs with arguments `when` accepts."""
    real, fired = getattr(module, name), []

    def hit(*args, **kwargs) -> bool:
        if fired or not when(*args, **kwargs):
            return False
        fired.append(name)
        return True

    if asyncio.iscoroutinefunction(real):
        async def wrapped(*args, **kwargs):
            if before and hit(*args, **kwargs):
                raise Interrupted
            out = await real(*args, **kwargs)
            if not before and hit(*args, **kwargs):
                raise Interrupted
            return out
    else:
        def wrapped(*args, **kwargs):
            if before and hit(*args, **kwargs):
                raise Interrupted
            out = real(*args, **kwargs)
            if not before and hit(*args, **kwargs):
                raise Interrupted
            return out
    monkeypatch.setattr(module, name, wrapped)


def every_dependency_answer_is_asked_and_accepted(adapter, artifacts) -> int:
    """Every answer to every question a scan depends on (base.SCAN_DEPENDENCIES), changed to it,
    back to the suggestion and to it again: the flow asks exactly the questions the import then
    needs and accepts the suggested answer to each, so a migration never waits on a question
    it cannot answer. Returns how many answers were tried."""
    from celerp.importers.adapters.base import SCAN_DEPENDENCIES
    from celerp.services import migration_scan_store as store, migrations

    first = store.ScanSession("t", ("bootstrap", None), adapter.key, artifacts, adapter.inspect(artifacts), None,
                              datetime.now(timezone.utc))
    tried = 0
    for question in (q for q in first.scan.questions if q.key in SCAN_DEPENDENCIES):
        for option in question.options:
            session = first
            for answer in (option, question.suggested, option):
                session, _ = migrations.decide(session, {"mode": "full_history", "mappings": {question.key: answer}})
                mappings = {q.key: q.suggested or q.options[0] for q in session.scan.questions} | {question.key: answer}
                session, decisions = migrations.decide(session, {"mode": "full_history", "mappings": mappings})
                migrations.require_answered(session, decisions)
                adapter.build_manifest(artifacts, decisions)
            tried += 1
    return tried
