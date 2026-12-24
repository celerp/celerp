# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Company migration lifecycle: decision validation, company isolation, the run
state machine and runner lock, resumable phases, discard, reconciliation and the
reconciliation pack."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text

from fixtures.manager_io.support import BASIC, FX, artifact
from migration_support import (
    RUN_ROUTES,
    run_route,
    creator_run,
    auth,
    count,
    fake_bytes,
    finalize_body,
    finalize_run,
    fake_spec,
    load_run,
    maker,
    migrate_as_owner,
    migration_env,  # noqa: F401 - fixture
    real_client,  # noqa: F401 - fixture
    real_engine,  # noqa: F401 - fixture
    save_decisions,
    scan_upload,
    staged_run,
    upload_parts,
)
from test_helpers import as_another_client, make_authed_token, register_admin
from ui.i18n import date_text, refusal_text, t

OWNER_ONLY = t("migration.err_owner_only", "en")
NOT_FOUND = t("migration.err_not_found", "en")

BLOCKED = [
    {"source_type": "Company", "count": 1, "coverage_class": "mapped", "target": "company"},
    {"source_type": "Location", "count": 3, "coverage_class": "mapped", "target": "location"},
    {"source_type": "Payslip", "count": 4, "coverage_class": "unsupported_financial_blocker", "target": None,
     "note": "Payroll is not supported yet."},
    {"source_type": "SalesQuote", "count": 2, "coverage_class": "unsupported_nonfinancial", "target": None},
]

QUESTIONS = [
    {"key": "acct:4000", "source_type": "Account", "source_external_id": "4000", "label": "Sales (4000)",
     "options": ["income", "other_income"], "suggested": "income"},
    {"key": "acct:4000:alt", "source_type": "Account", "source_external_id": "4000", "label": "Sales (4000) again",
     "options": ["income", "other_income"], "suggested": "income"},
    {"key": "tax:vat", "source_type": "TaxCode", "source_external_id": "vat", "label": "VAT",
     "options": ["standard", "exempt"], "suggested": None},
]


def _scan_json(env, scan_token):
    return env["data_dir"] / "migration_scans" / scan_token / "scan.json"


async def _scan_session(spec=None):
    from celerp.services import migration_scan_store as store
    return await store.create_scan(upload_parts(("books.fake", fake_bytes(spec))), owner=store.company_owner(uuid.uuid4(), uuid.uuid4()))


async def _manager_scan(path):
    from celerp.services import migration_scan_store as store
    return await store.create_scan(upload_parts((path.name, path.read_bytes())), owner=store.company_owner(uuid.uuid4(), uuid.uuid4()))


def _field_errors(call):
    from celerp.services.migrations import MigrationError
    with pytest.raises(MigrationError) as exc:
        call()
    assert exc.value.status_code == 422
    return fields_refused(exc.value.detail)


def fields_refused(detail) -> dict[str, str]:
    """A form refused field by field, as each field's refusal text."""
    return {e["field"]: refusal_text(e) for e in detail["errors"]}


async def _member_token(engine_or_session, company_id, role: str, email: str) -> str:
    """Add a user to a company with `role` and mint a DB-valid token for them."""
    from celerp.models.accounting import UserCompany
    from celerp.models.company import User

    async def _add(s):
        user = User(email=email, name=role.title())
        s.add(user)
        await s.flush()
        s.add(UserCompany(user_id=user.id, company_id=uuid.UUID(str(company_id)), role=role))
        await s.commit()
        return await make_authed_token(s, str(user.id), str(company_id), role)

    if hasattr(engine_or_session, "begin") and hasattr(engine_or_session, "dispose"):
        async with maker(engine_or_session)() as s:
            return await _add(s)
    return await _add(engine_or_session)


async def _finalize(engine, run_id):
    async with maker(engine)() as s:
        return await finalize_run(s, await creator_run(s, run_id))


@pytest.mark.asyncio
async def test_full_history_blocker_is_server_validated_not_hidden(client, session, migration_env):
    r = await scan_upload(client, fake_bytes(fake_spec(coverage=BLOCKED)))
    assert r.status_code == 200, r.text
    scan_token, scan = r.json()["scan_token"], r.json()["scan"]
    assert scan["blockers"] == [{"source_type": "Payslip", "count": 4, "reason": "Payroll is not supported yet."}]
    assert len(scan["warnings"]) == 1 and "SalesQuote" in scan["warnings"][0]

    r = await save_decisions(client, scan_token, mode="full_history")
    assert r.status_code == 422
    assert "Payslip (4)" in fields_refused(r.json()["detail"])["mode"]
    r = await save_decisions(client, scan_token, mode="everything")
    assert r.status_code == 422 and "mode" in fields_refused(r.json()["detail"])
    r = await save_decisions(client, scan_token, mode="cutover", cutover_date="2026-02-01")
    assert r.status_code == 200, r.text
    assert r.json()["scan"]["decisions"]["mode"] == "cutover"

    # The server re-validates at start: a Full history decision on a blocked source is refused.
    path = _scan_json(migration_env, scan_token)
    stored = json.loads(path.read_text())
    stored["decisions"]["mode"] = "full_history"
    stored["decisions"]["cutover_date"] = None
    path.write_text(json.dumps(stored))
    r = await client.post("/migrations/bootstrap/start", json={
        "scan_token": scan_token, "company_name": "Moved Co", "timezone": "UTC", "name": "Owner",
        "email": "owner@example.com", "password": "ownerpw123"})
    assert r.status_code == 422, r.text
    assert "mode" in fields_refused(r.json()["detail"])
    assert (await session.execute(text("SELECT count(*) FROM companies"))).scalar_one() == 0

    # An unclassified source type blocks the scan from being used at all.
    mystery = BLOCKED[:2] + [{"source_type": "Mystery", "count": 1, "coverage_class": "unclassified"}]
    r = await scan_upload(client, fake_bytes(fake_spec(coverage=mystery)))
    scan_token = r.json()["scan_token"]
    assert [b["source_type"] for b in r.json()["scan"]["blockers"]] == ["Mystery"]
    for mode, cutover in (("full_history", None), ("cutover", "2026-02-01")):
        r = await save_decisions(client, scan_token, mode=mode, cutover_date=cutover)
        assert r.status_code == 422 and "Mystery (1)" in fields_refused(r.json()["detail"])["mode"]


@pytest.mark.asyncio
async def test_cutover_date_and_opening_scope_validation(migration_env):
    from celerp.importers.adapters.manager_io.adapter import ManagerIOAdapter
    from celerp.services.migrations import validate_decisions

    scan = await _scan_session()
    for value, needle in (
        (None, t("migration.err_choose_cutover", "en")),
        ("2026-02-30", t("migration.err_cutover_format", "en")),
        ("01/02/2026", t("migration.err_cutover_format", "en")),
        ("2025-12-31", date_text(date(2026, 1, 1), "en")),
        ("2026-04-01", date_text(date(2026, 3, 31), "en")),
        ("2026-01-02", t("migration.err_cutover_before_first", "en")),
    ):
        errors = _field_errors(lambda: validate_decisions(scan, {"mode": "cutover", "cutover_date": value}))
        assert needle in errors["cutover_date"], (value, errors)
    chosen = validate_decisions(scan, {"mode": "cutover", "cutover_date": "2026-02-01"})
    assert (chosen.mode, chosen.cutover_date) == ("cutover", date(2026, 2, 1))
    assert validate_decisions(scan, {"mode": "full_history", "cutover_date": "2026-02-01"}).cutover_date is None

    # A business with foreign currency balances can cut over like any other.
    fx = await _manager_scan(FX)
    chosen = validate_decisions(fx, {"mode": "cutover", "cutover_date": "2026-02-28"})
    assert (chosen.mode, chosen.cutover_date) == ("cutover", date(2026, 2, 28))

    # Historical effects are carried once: before the cutover only open documents and their
    # settlements survive, and balances arrive as openings dated at the cutover.
    basic = await _manager_scan(BASIC)
    chosen = validate_decisions(basic, {"mode": "cutover", "cutover_date": "2026-02-15"})
    manifest = ManagerIOAdapter().build_manifest([artifact(BASIC)], chosen)
    assert manifest.bundle.bank_transfers == []
    assert {(j.source_type, j.entry_date) for j in manifest.bundle.journals} == {("OpeningBalances", date(2026, 2, 15))}
    openings = [a for a in manifest.bundle.inventory_adjustments if a.kind == "opening"]
    assert openings and all(a.adjustment_date == date(2026, 2, 15) for a in openings)


@pytest.mark.asyncio
async def test_mapping_decisions_are_validated_at_function_boundary(client, migration_env):
    from celerp.services.migrations import unanswered, validate_decisions

    spec = fake_spec(questions=QUESTIONS)
    scan = await _scan_session(spec)
    valid = {"acct:4000": "income", "acct:4000:alt": "income", "tax:vat": "exempt"}

    def errors_for(mappings):
        return _field_errors(lambda: validate_decisions(scan, {"mode": "full_history", "mappings": mappings}))

    assert "acct:9999" in errors_for({**valid, "acct:9999": "income"})
    # An unanswered question stays open, its suggestion never applied, and refuses the start (prepare_start).
    left_open = validate_decisions(scan, {"mode": "full_history",
                                          "mappings": {k: v for k, v in valid.items() if k != "tax:vat"}})
    assert "tax:vat" not in left_open.mappings and "tax:vat" in str(unanswered(scan, left_open))
    assert "tax:vat" in errors_for({**valid, "tax:vat": 5})
    assert "tax:vat" in errors_for({**valid, "tax:vat": "zero_rated"})
    assert "acct:4000:alt" in errors_for({**valid, "acct:4000:alt": "other_income"})
    assert "mappings" in _field_errors(lambda: validate_decisions(scan, {"mode": "full_history", "mappings": ["x"]}))
    assert validate_decisions(scan, {"mode": "full_history", "mappings": valid}).mappings == valid

    r = await scan_upload(client, fake_bytes(spec))
    scan_token = r.json()["scan_token"]
    r = await save_decisions(client, scan_token, mappings={**valid, "tax:vat": "zero_rated"})
    assert r.status_code == 422 and "tax:vat" in fields_refused(r.json()["detail"])
    r = await save_decisions(client, scan_token, mappings=valid, prepared_by="Example Accountant")
    assert r.status_code == 200, r.text
    saved = r.json()["scan"]["decisions"]
    for _ in range(2):  # Back to Coverage and forward again
        r = await client.post("/migrations/bootstrap/scan/read", json={"scan_token": scan_token})
        assert r.status_code == 200 and r.json()["scan"]["decisions"] == saved
    assert saved["mappings"] == valid


@pytest.mark.asyncio
async def test_migration_run_company_isolation(client, session, migration_env):
    """Only the run's creator, as an owner of its company, sees or controls it."""
    from celerp.models.company import Company
    from celerp.models.migration import MigrationRun

    admin_token = await register_admin(client)
    admin_company_id = (await session.execute(select(Company.id).where(Company.name == "Perm Co"))).scalar_one()
    run_id = await migrate_as_owner(client, admin_token)

    r = await client.get("/migrations/not-a-uuid", headers=auth(admin_token))
    assert r.status_code == 422

    # Another owner of the creator's working company cannot see or touch the run.
    co_owner_token = await _member_token(session, admin_company_id, "owner", "co-owner@example.com")
    for method, path in RUN_ROUTES:
        r = await run_route(client, method, f"/migrations/{run_id}{path}", auth(co_owner_token))
        assert r.status_code == 404 and refusal_text(r.json()["detail"]) == NOT_FOUND, (path, r.text)
    run = await session.get(MigrationRun, uuid.UUID(run_id))
    await session.refresh(run)
    assert run.status == "running" and run.cancel_requested_at is None

    # A non-owner cannot scan or start a migration.
    manager_token = await _member_token(session, admin_company_id, "admin", "manager@example.com")
    r = await scan_upload(client, fake_bytes(), token=manager_token)
    assert r.status_code == 403 and refusal_text(r.json()["detail"]) == OWNER_ONLY
    r = await client.post("/migrations/start-from-scan", headers=auth(manager_token),
                          json={"scan_token": "x" * 43, "company_name": "Nope", "timezone": "UTC"})
    assert r.status_code == 403 and refusal_text(r.json()["detail"]) == OWNER_ONLY

    # Once finished, a member of the moved company still has no view of the run; the creator keeps it.
    await session.refresh(run)  # the refused requests rolled back, which expires what the session held
    company = await session.get(Company, run.company_id)
    company.is_active, company.is_migration_staged = True, False
    run.status = "completed"
    run.reconciliation = {"generated_at": datetime.now(timezone.utc).isoformat(), "rows": [], "blockers": 0}
    await session.commit()
    member_token = await _member_token(session, run.company_id, "admin", "member@example.com")
    for method, path in RUN_ROUTES:
        r = await run_route(client, method, f"/migrations/{run_id}{path}", auth(member_token))
        assert r.status_code == 404 and refusal_text(r.json()["detail"]) == NOT_FOUND, (path, r.text)
    assert (await client.get(f"/migrations/{run_id}", headers=auth(admin_token))).status_code == 200
    r = await client.get(f"/migrations/{run_id}/reconciliation", headers=auth(admin_token))
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_migration_state_machine_rejects_illegal_transitions(real_client, real_engine, migration_env):
    from celerp.services import migrations

    sink = migration_env["sink"]
    admin_token = await register_admin(real_client)

    # An empty source package is refused before any company or run exists.
    companies = await count(real_engine, "companies")
    r = await scan_upload(real_client, fake_bytes(fake_spec(locations=0, journal=False, coverage=[])), token=admin_token)
    scan_token = r.json()["scan_token"]
    assert (await save_decisions(real_client, scan_token, token=admin_token)).status_code == 200
    r = await real_client.post("/migrations/start-from-scan", headers=auth(admin_token),
                               json={"scan_token": scan_token, "company_name": "Empty Co", "timezone": "UTC"})
    assert r.status_code == 422 and refusal_text(r.json()["detail"]) == t("migration.err_nothing_to_migrate", "en")
    assert await count(real_engine, "companies") == companies
    assert await count(real_engine, "migration_runs") == 0

    run_id = await migrate_as_owner(real_client, admin_token)
    headers = auth(admin_token)
    assert (await load_run(real_engine, uuid.UUID(run_id))).status == "running"
    r = await real_client.post(f"/migrations/{run_id}/start", headers=headers)
    assert r.status_code == 409 and refusal_text(r.json()["detail"]) == t("migration.err_cannot_start", "en")
    r = await real_client.post(f"/migrations/{run_id}/finalize", headers=headers)
    assert r.status_code == 409 and refusal_text(r.json()["detail"]) == t("migration.err_cannot_finalize", "en")

    # Cancel is persisted at once; the runner stops between batches at cancelled.
    cancel_responses = []

    async def cancel_during_first_batch(context, records):
        if not cancel_responses:
            cancel_responses.append(await real_client.post(f"/migrations/{run_id}/cancel", headers=headers))

    sink.on_batch = cancel_during_first_batch
    await migrations.run_migration(uuid.UUID(run_id))
    sink.on_batch = None
    assert cancel_responses[0].status_code == 202
    assert cancel_responses[0].json()["status"] == "cancel_requested"
    run = await load_run(real_engine, uuid.UUID(run_id))
    assert run.status == "cancelled" and run.cancel_requested_at is not None
    assert run.phase_state["company_settings"]["status"] == "done"
    assert run.phase_state.get("contacts_locations", {}).get("status") != "done"
    r = await real_client.post(f"/migrations/{run_id}/cancel", headers=headers)
    assert r.status_code == 409 and refusal_text(r.json()["detail"]) == t("migration.err_cannot_cancel", "en")

    # Resume: 202 after the intent is persisted, then the runner finishes.
    scheduled = len(migration_env["scheduled"])
    r = await real_client.post(f"/migrations/{run_id}/start", headers=headers)
    assert r.status_code == 202 and r.json()["status"] == "running"
    assert (await load_run(real_engine, uuid.UUID(run_id))).status == "running"
    assert migration_env["scheduled"][scheduled:] == [uuid.UUID(run_id)]
    await migrations.run_migration(uuid.UUID(run_id))
    assert (await load_run(real_engine, uuid.UUID(run_id))).status == "ready_to_finalize"
    assert await count(real_engine, "locations", "company_id = :c", c=run.company_id) == 3

    # Two concurrent finalize requests activate the company once.
    body = await finalize_body(real_client, headers, run_id)
    results = await asyncio.gather(*[real_client.post(f"/migrations/{run_id}/finalize", headers=headers, json=body)
                                     for _ in range(2)])
    assert sorted(r.status_code for r in results) == [200, 409]
    assert [refusal_text(r.json()["detail"]) for r in results if r.status_code == 409] == [
        t("migration.err_cannot_finalize", "en")]
    assert await count(real_engine, "companies", "id = :c AND is_active", c=run.company_id) == 1

    # A finished run cannot be restarted, cancelled or discarded, even once the company is deactivated.
    async with real_engine.begin() as conn:
        await conn.execute(text("UPDATE companies SET is_active = false WHERE id = :c"), {"c": run.company_id})
    for action, detail in (("start", t("migration.err_cannot_start", "en")),
                           ("cancel", t("migration.err_cannot_cancel", "en")),
                           ("finalize", t("migration.err_cannot_finalize", "en")),
                           ("discard", t("migration.err_no_unfinished", "en"))):
        r = await real_client.post(f"/migrations/{run_id}/{action}", headers=headers)
        assert r.status_code == 409 and refusal_text(r.json()["detail"]) == detail, (action, r.text)
    assert await count(real_engine, "companies", "id = :c", c=run.company_id) == 1


@pytest.mark.asyncio
async def test_migration_advisory_lock_prevents_double_runner(real_engine, migration_env, monkeypatch):
    from celerp.services import migrations
    from celerp.services.migrations import MigrationError, _lock_key

    sink = migration_env["sink"]
    run_id, company_id, _ = await staged_run(real_engine)
    before = await load_run(real_engine, run_id)

    async with real_engine.connect() as holder:
        # Another runner holds the run, taken as every runner takes it: a try that succeeds.
        assert (await as_another_client(holder.execute(text("SELECT pg_try_advisory_lock(hashtext(:k))"),
                                                       {"k": _lock_key(run_id)}))).scalar() is True
        await holder.commit()
        await migrations.run_migration(run_id)
        after = await load_run(real_engine, run_id)
        assert (after.status, after.phase_state, after.heartbeat_at) == (before.status, before.phase_state,
                                                                          before.heartbeat_at)
        assert await count(real_engine, "locations", "company_id = :c", c=company_id) == 0
        assert await count(real_engine, "migration_entity_maps") == 0
        assert sink.events == []

        async with real_engine.begin() as conn:
            await conn.execute(text("UPDATE migration_runs SET status = 'failed' WHERE id = :r"), {"r": run_id})
        async with maker(real_engine)() as s:
            run = await creator_run(s, run_id)
            with pytest.raises(MigrationError) as exc:
                await migrations.request_start(s, run)
            assert (exc.value.status_code, exc.value.detail) == (409, t("migration.err_already_running", "en"))
        assert (await load_run(real_engine, run_id)).status == "failed"
        await holder.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": _lock_key(run_id)})
        await holder.commit()

    async with real_engine.begin() as conn:
        await conn.execute(text("UPDATE migration_runs SET status = 'running' WHERE id = :r"), {"r": run_id})

    # Every batch transaction takes the company lock before the sink writes anything.
    real_lock = migrations.lock_company

    async def recording_lock(session, cid):
        sink.events.append(("lock_company", cid))
        return await real_lock(session, cid)

    monkeypatch.setattr(migrations, "lock_company", recording_lock)

    async def slow(context, records):
        await asyncio.sleep(0.1)

    sink.on_batch = slow
    await asyncio.gather(migrations.run_migration(run_id), migrations.run_migration(run_id))
    assert (await load_run(real_engine, run_id)).status == "ready_to_finalize"
    assert await count(real_engine, "locations", "company_id = :c", c=company_id) == 3
    imported = [i for kind, ids in sink.events if kind == "import_batch" for i in ids]
    assert len(imported) == len(set(imported)) == 5
    for i, event in enumerate(sink.events):
        if event[0] == "import_batch":
            assert i > 0 and sink.events[i - 1] == ("lock_company", company_id)


@pytest.mark.asyncio
async def test_migration_resume_is_idempotent_after_phase_failure(real_engine, migration_env):
    from celerp.models.migration import MigrationEntityMap
    from celerp.services import migrations

    sink = migration_env["sink"]
    spec = fake_spec(locations=5, coverage=fake_spec()["coverage"][:1] + [
        {"source_type": "Location", "count": 5, "coverage_class": "mapped", "target": "location"},
        {"source_type": "Payment", "count": 1, "coverage_class": "mapped", "target": "settlement"}])

    # A failing batch rolls back entirely and the failure is recorded before any retry.
    sink.fail_on = {"loc-4": 1}
    run_id, company_id, _ = await staged_run(real_engine, spec=spec)
    await migrations.run_migration(run_id)
    run = await load_run(real_engine, run_id)
    assert run.status == "failed"
    assert run.error_summary == {"phase": "contacts_locations", "batch_cursor": 2,
                                 "error_class": "RuntimeError", "message": "Sink failed on loc-4."}
    assert run.phase_state["contacts_locations"]["status"] == "failed"
    assert run.phase_state["contacts_locations"]["cursor"] == 2
    assert await count(real_engine, "locations", "company_id = :c", c=company_id) == 2

    async def resume(rid):
        async with maker(real_engine)() as s:
            run = await creator_run(s, rid)
            await migrations.request_start(s, run)
            await s.commit()
        await migrations.run_migration(rid)

    await resume(run_id)
    run = await load_run(real_engine, run_id)
    assert run.status == "ready_to_finalize" and run.error_summary == {}
    assert await count(real_engine, "locations", "company_id = :c", c=company_id) == 5
    async with maker(real_engine)() as s:
        maps = (await s.execute(select(MigrationEntityMap).where(
            MigrationEntityMap.migration_run_id == run_id))).scalars().all()
    by_id = {m.source_external_id: m for m in maps}
    assert len(maps) == len(by_id) == 7
    assert by_id["company"].status == "skipped"
    assert by_id["loc-1"].meta == {"group": "locations", "representation": "native"}
    assert by_id["pay-1:journal"].meta == {"group": "journals", "representation": "journal_fallback"}
    assert f"migration:{run_id}:Location:loc-1:create" in sink.keys

    # A crash after committed batches resumes without duplicates.
    class Crash(BaseException):
        pass

    async def crash_on_last(context, records):
        if any(r.source_external_id == "loc-5" for r in records):
            raise Crash()

    sink.fail_on = {}
    sink.on_batch = crash_on_last
    crashed, crashed_company, _ = await staged_run(real_engine, spec=spec, email="crash@example.com")
    with pytest.raises(Crash):
        await migrations.run_migration(crashed)
    sink.on_batch = None
    assert (await load_run(real_engine, crashed)).status == "running"
    assert await count(real_engine, "locations", "company_id = :c", c=crashed_company) == 4
    async with real_engine.begin() as conn:
        await conn.execute(text("UPDATE migration_runs SET heartbeat_at = :t WHERE id = :r"),
                           {"t": datetime.now(timezone.utc) - timedelta(minutes=10), "r": crashed})
    async with maker(real_engine)() as s:
        assert await migrations.mark_stale_runs_interrupted(s) == 1
    assert (await load_run(real_engine, crashed)).status == "interrupted"
    await resume(crashed)
    assert (await load_run(real_engine, crashed)).status == "ready_to_finalize"
    assert await count(real_engine, "locations", "company_id = :c", c=crashed_company) == 5
    assert await count(real_engine, "migration_entity_maps", "migration_run_id = :r", r=crashed) == 7


@pytest.mark.asyncio
async def test_discard_staged_company_is_complete_or_noop(real_client, real_engine, migration_env):
    from celerp.services import migrations

    admin_token = await register_admin(real_client)
    admin_companies = await count(real_engine, "companies")

    async def discard(token, run_id):
        return await real_client.post(f"/migrations/{run_id}/discard", headers=auth(token))

    # A staged company with nothing imported yet is removed completely.
    run_id = await migrate_as_owner(real_client, admin_token, company_name="First Move")
    company_id = (await load_run(real_engine, uuid.UUID(run_id))).company_id
    r = await discard(admin_token, run_id)
    assert r.status_code == 200 and r.json() == {"redirect": "/"}
    assert await count(real_engine, "companies", "id = :c", c=company_id) == 0
    assert await count(real_engine, "migration_runs") == 0
    assert not (migration_env["data_dir"] / "migration_runs" / run_id).exists()
    assert await count(real_engine, "users", "email = 'admin@perm.example'") == 1
    assert await count(real_engine, "companies") == admin_companies

    # Unsafe discards fail closed and leave the staged company intact and inactive.
    run_id = await migrate_as_owner(real_client, admin_token, company_name="Second Move")
    rid = uuid.UUID(run_id)
    await migrations.run_migration(rid)
    company_id = (await load_run(real_engine, rid)).company_id

    async def intact():
        assert await count(real_engine, "companies", "id = :c AND NOT is_active", c=company_id) == 1
        assert await count(real_engine, "locations", "company_id = :c", c=company_id) == 3
        assert await count(real_engine, "migration_runs", "id = :r", r=rid) == 1

    async with real_engine.begin() as conn:
        await conn.execute(text("CREATE TABLE mystery_rows (company_id uuid)"))
        await conn.execute(text("INSERT INTO mystery_rows VALUES (:c)"), {"c": company_id})
    try:
        r = await discard(admin_token, run_id)
        assert r.status_code == 409, r.text
        detail = r.json()["detail"]
        assert (detail["message_key"], detail["params"]) == ("migration.discard_unsafe_data", {"table": "mystery_rows"})
        await intact()
    finally:
        async with real_engine.begin() as conn:
            await conn.execute(text("DROP TABLE mystery_rows"))

    async with real_engine.connect() as holder:
        # Another runner holds the run, taken as every runner takes it: a try that succeeds.
        assert (await as_another_client(holder.execute(text("SELECT pg_try_advisory_lock(hashtext(:k))"),
                                                       {"k": migrations._lock_key(run_id)}))).scalar() is True
        await holder.commit()
        r = await discard(admin_token, run_id)
        assert r.status_code == 409 and refusal_text(r.json()["detail"]) == t("migration.err_already_running", "en")
        await intact()
        await holder.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": migrations._lock_key(run_id)})
        await holder.commit()

    r = await discard(admin_token, run_id)
    assert r.status_code == 200 and r.json() == {"redirect": "/"}
    for table in ("companies", "locations", "user_companies", "ledger", "projections"):
        column = "id" if table == "companies" else "company_id"
        assert await count(real_engine, table, f"{column} = :c", c=company_id) == 0, table
    assert await count(real_engine, "migration_entity_maps") == 0

    # An active or finalized company is never discarded.
    run_id = await migrate_as_owner(real_client, admin_token, company_name="Third Move")
    rid = uuid.UUID(run_id)
    await migrations.run_migration(rid)
    await _finalize(real_engine, rid)
    company_id = (await load_run(real_engine, rid)).company_id
    r = await discard(admin_token, run_id)
    assert r.status_code == 409 and refusal_text(r.json()["detail"]) == t("migration.err_no_unfinished", "en")
    assert await count(real_engine, "companies", "id = :c AND is_active", c=company_id) == 1

    # A first-run bootstrap discard returns the install to setup with no owner left.
    async with real_engine.begin() as conn:
        await conn.execute(text("TRUNCATE users, companies RESTART IDENTITY CASCADE"))
    r = await scan_upload(real_client, fake_bytes())
    scan_token = r.json()["scan_token"]
    assert (await save_decisions(real_client, scan_token)).status_code == 200
    r = await real_client.post("/migrations/bootstrap/start", json={
        "scan_token": scan_token, "company_name": "Moved Co", "timezone": "UTC", "name": "Owner",
        "email": "owner@example.com", "password": "ownerpw123"})
    assert r.status_code == 201, r.text
    r = await discard(r.json()["access_token"], r.json()["run_id"])
    assert r.status_code == 200 and r.json() == {"redirect": "/setup"}
    assert await count(real_engine, "users") == 0
    assert await count(real_engine, "companies") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("other_company", [False, True], ids=["removed", "kept"])
async def test_a_first_run_discard_removes_the_login_and_closes_its_xero_access(real_client, real_engine,
                                                                                migration_env, monkeypatch,
                                                                                other_company):
    """The owner removed by a first-run discard had a Xero read of its own and one started in
    the discarded company, each with pages stored: the login is gone with its read, each read's
    access is closed at the relay once the discard committed and the pages each stored are
    deleted. An owner kept by another company keeps its own read, its access and its pages."""
    import httpx
    from celerp.models.migration import MigrationAttachmentFetch
    from celerp.services import cloud_entitlement
    from celerp.services import migration_scan_store as store

    held = {"snap-1": "connected", "snap-2": "connected"}

    async def request(method, path, **_kw):
        held[path.rsplit("/", 1)[1]] = "closed"
        return httpx.Response(200, json={"status": "closed"})

    monkeypatch.setattr(cloud_entitlement, "authenticated_request", request)
    r = await scan_upload(real_client, fake_bytes())
    scan_token = r.json()["scan_token"]
    assert (await save_decisions(real_client, scan_token)).status_code == 200
    r = await real_client.post("/migrations/bootstrap/start", json={
        "scan_token": scan_token, "company_name": "Moved Co", "timezone": "UTC", "name": "Owner",
        "email": "owner@example.com", "password": "ownerpw123"})
    assert r.status_code == 201, r.text
    token, run_id = r.json()["access_token"], r.json()["run_id"]
    run = await load_run(real_engine, uuid.UUID(run_id))
    owner_id = run.created_by_user_id

    def stored(company_id) -> str:
        scan_owner = store.company_owner(owner_id, company_id)
        scan = store.reserve(scan_owner)
        store.write_part(scan, "page-1", [b"{}"], owner=scan_owner)
        return scan
    own_scan, company_scan = stored(uuid.uuid4()), stored(run.company_id)
    async with maker(real_engine)() as s:
        s.add(MigrationAttachmentFetch(job="snapshot", started_by_user_id=owner_id, operation_id=uuid.uuid4(),
                                       status="done", cloud_id="snap-1", organisation="Demo Books", progress={},
                                       scan_token=own_scan))
        s.add(MigrationAttachmentFetch(job="snapshot", started_by_user_id=owner_id, operation_id=uuid.uuid4(),
                                       started_in_company_id=run.company_id, status="fetching", cloud_id="snap-2",
                                       organisation="Demo Books", progress={}, scan_token=company_scan))
        await s.commit()

    if other_company:
        from celerp.models.company import User
        from celerp.services.provisioning import provision_additional_company
        async with maker(real_engine)() as s:
            await provision_additional_company(s, user=await s.get(User, owner_id), company_name="Second Co")
            await s.commit()

    r = await real_client.post(f"/migrations/{run_id}/discard", headers=auth(token))
    assert r.status_code == 200 and r.json() == {"redirect": "/" if other_company else "/setup"}, r.text
    assert await count(real_engine, "users") == int(other_company)
    assert await count(real_engine, "migration_attachment_fetches") == int(other_company)
    # asked once the discard committed
    assert held == {"snap-1": "connected" if other_company else "closed", "snap-2": "closed"}
    assert (store._scans_root() / own_scan).exists() == other_company
    assert not (store._scans_root() / company_scan).exists()


@pytest.mark.asyncio
async def test_reconciliation_provider_failure_blocks_finalize(real_engine, migration_env, monkeypatch):
    from celerp.models.company import Company
    from celerp.services import migrations
    from celerp.services.migrations import MigrationError

    sink = migration_env["sink"]

    async def finalize_error(run_id):
        with pytest.raises(MigrationError) as exc:
            await _finalize(real_engine, run_id)
        return exc.value

    async def inactive(company_id):
        async with maker(real_engine)() as s:
            return (await s.get(Company, company_id)).is_active is False

    # A provider error fails closed: the error is shown and no figure is invented.
    sink.reconcile_error = RuntimeError("Ledger measurement failed.")
    run_id, company_id, _ = await staged_run(real_engine)
    await migrations.run_migration(run_id)
    run = await load_run(real_engine, run_id)
    assert run.status == "failed"
    assert run.error_summary["phase"] == "reconciliation"
    assert "Ledger measurement failed." in run.error_summary["message"]
    assert run.reconciliation == {}
    error = await finalize_error(run_id)
    assert (error.status_code, error.detail) == (409, t("migration.err_cannot_finalize", "en"))
    assert await inactive(company_id)
    sink.reconcile_error = None

    # A measured difference fails verification and shows the differing row.
    run_id, company_id, _ = await staged_run(real_engine, spec=fake_spec(expected_locations=4),
                                             email="diff@example.com")
    await migrations.run_migration(run_id)
    run = await load_run(real_engine, run_id)
    assert run.status == "failed" and run.reconciliation["blockers"] == 1
    row = next(r for r in run.reconciliation["rows"] if r["key"] == "Location")
    assert (row["source"], row["celerp"], row["difference"], row["result"]) == ("4", "3", "-1", "fail")
    assert await inactive(company_id)

    # A category with no data on either side is n-a by an explicit rule; one Celerp cannot
    # measure while the source has a figure fails instead of reading as zero.
    spec = fake_spec(extra_expectations=[{"measure": "bank_cash", "key": "1000", "expected": "0"}])
    run_id, company_id, _ = await staged_run(real_engine, spec=spec, email="na@example.com")
    await migrations.run_migration(run_id)
    run = await load_run(real_engine, run_id)
    assert run.status == "ready_to_finalize", run.error_summary
    na = next(r for r in run.reconciliation["rows"] if r["check"] == "bank_cash")
    assert (na["celerp"], na["result"]) == ("0", "n-a") and na["rule"]
    unmeasured = fake_spec(extra_expectations=[{"measure": "bank_cash", "key": "1000", "expected": "12.50"}])
    other, _, _ = await staged_run(real_engine, spec=unmeasured, email="unmeasured@example.com")
    await migrations.run_migration(other)
    row = next(r for r in (await load_run(real_engine, other)).reconciliation["rows"] if r["check"] == "bank_cash")
    assert (row["celerp"], row["result"]) == (None, "fail")
    assert (await load_run(real_engine, other)).status == "failed"

    # Finalize re-checks verification under lock.
    async with real_engine.begin() as conn:
        await conn.execute(text(
            "DELETE FROM locations WHERE id = (SELECT id FROM locations WHERE company_id = :c LIMIT 1)"),
            {"c": company_id})
    error = await finalize_error(run_id)
    assert error.status_code == 409
    assert error.detail == t("migration.err_verification_stale", "en")
    run = await load_run(real_engine, run_id)
    assert run.status == "ready_to_finalize" and run.reconciliation["blockers"] == 1
    assert await inactive(company_id)

    # A database failure during finalize leaves the company inactive and the run staged.
    run_id, company_id, _ = await staged_run(real_engine, email="dbfail@example.com")
    await migrations.run_migration(run_id)

    async def broken(session, cid):
        raise RuntimeError("database went away")

    monkeypatch.setattr(migrations, "add_missing_required_defaults", broken)
    error = await finalize_error(run_id)
    assert error.status_code == 500
    assert (await load_run(real_engine, run_id)).status == "ready_to_finalize"
    assert await inactive(company_id)


@pytest.mark.asyncio
async def test_measured_difference_cannot_finish_even_when_reviewed(real_engine, migration_env):
    """The source states 4 stock locations and Celerp holds 3: a measured difference in what was
    imported. Celerp imports money and stock exactly or not at all, so the run fails verification
    naming how many figures differ, and a reviewer cannot finish it and activate the company."""
    from celerp.models.company import Company, User
    from celerp.services import migrations
    from celerp.services.migrations import MigrationError
    from migration_support import posting_choices_from
    from celerp.services.posting_readiness import readiness

    run_id, company_id, _ = await staged_run(
        real_engine, spec=fake_spec(expected_locations=4), email="reviewed@example.com",
    )
    await migrations.run_migration(run_id)
    run = await load_run(real_engine, run_id)
    assert run.status == "failed" and run.reconciliation["blockers"] == 1
    assert not migrations.reviewable_differences(run.reconciliation)
    async with maker(real_engine)() as s:
        message = (await migrations.run_view(s, await s.get(type(run), run_id)))["error"]["message"]
    assert message == t("migration.err_differences_not_exact", "en", n=1)

    async with maker(real_engine)() as s:
        choices = posting_choices_from(await readiness(s, company_id) or [])
        run = await creator_run(s, run_id)
        with pytest.raises(MigrationError) as denied:
            await migrations.finalize(s, run, choices, reviewed_by=await s.get(User, run.created_by_user_id))
    assert denied.value.status_code == 409
    finished = await load_run(real_engine, run_id)
    assert finished.status == "failed" and "reviewed_differences" not in finished.reconciliation
    async with maker(real_engine)() as s:
        company = await s.get(Company, company_id)
        assert company.is_active is False and company.is_migration_staged is True


@pytest.mark.asyncio
async def test_an_unexpected_error_while_judging_verification_fails_the_run_instead_of_leaving_it_verifying(
        real_engine, migration_env, monkeypatch):
    """Any error the runner meets after the figures are measured (here while judging a measured
    difference) ends the run as failed at the verification step, so the page shows a failed run the user can retry or discard, never one
    left verifying with nothing still working on it."""
    from celerp.services import migrations

    run_id, _, _ = await staged_run(real_engine, spec=fake_spec(expected_locations=4), email="judging@example.com")

    def broken(report):
        raise RuntimeError("judging failed")

    monkeypatch.setattr(migrations, "reviewable_differences", broken)
    await migrations.run_migration(run_id)
    run = await load_run(real_engine, run_id)
    assert run.status == "failed"
    assert run.error_summary["phase"] == run.current_phase == "reconciliation"
    assert run.phase_state["reconciliation"]["status"] == "failed"


@pytest.mark.asyncio
async def test_unread_history_fails_verification_and_finishes_only_when_accepted(real_engine, migration_env):
    """Every figure ties, yet part of the source was not read: the report fails a history check
    for it, finishing needs the explicit review, and the pack records it as incomplete."""
    from celerp.models.company import User
    from celerp.services import migrations
    from celerp.services.migrations import MigrationError
    from migration_support import posting_choices_from
    from celerp.services.posting_readiness import readiness

    run_id, company_id, _ = await staged_run(
        real_engine, spec=fake_spec(unread={"migration.qbd_unread_pages_label": 2}), email="unread@example.com")
    await migrations.run_migration(run_id)
    run = await load_run(real_engine, run_id)
    assert run.status == "ready_to_finalize", run.error_summary
    history = [r for r in run.reconciliation["rows"] if r["check"] == "history_complete"]
    assert [(r["key"], r["result"]) for r in history] == [("migration.qbd_unread_pages_label", "fail")]
    assert run.reconciliation["blockers"] == 1 and migrations.reviewable_differences(run.reconciliation)
    assert all(r["result"] == "pass" for r in run.reconciliation["rows"] if r["check"] != "history_complete")

    with pytest.raises(MigrationError) as denied:
        await _finalize(real_engine, run_id)
    assert denied.value.detail == t("migration.err_review_differences", "en")
    async with maker(real_engine)() as s:
        choices = posting_choices_from(await readiness(s, company_id) or [])
        run = await creator_run(s, run_id)
        await migrations.finalize(s, run, choices, reviewed_by=await s.get(User, run.created_by_user_id))
    finished = await load_run(real_engine, run_id)
    assert finished.status == "completed" and finished.reconciliation["reviewed_differences"]
    pack = migrations.reconciliation_pack_csv(finished)
    assert "history_complete,migration.qbd_unread_pages_label" in pack and "history moved is incomplete" in pack


@pytest.mark.asyncio
async def test_unmeasured_difference_cannot_be_reviewed_away(real_engine, migration_env):
    from celerp.services import migrations

    run_id, _, _ = await staged_run(
        real_engine,
        spec=fake_spec(extra_expectations=[{
            "measure": "bank_cash", "key": "1000", "expected": "12.50",
        }]),
        email="unmeasured-reviewed@example.com",
    )
    await migrations.run_migration(run_id)
    run = await load_run(real_engine, run_id)
    assert run.status == "failed"
    assert run.reconciliation["blockers"] == 1
    assert not migrations.reviewable_differences(run.reconciliation)


@pytest.mark.asyncio
async def test_unmeasured_failure_counts_only_unmeasured_checks_in_the_readers_language(
        real_engine, migration_env):
    from celerp.services import migrations
    from ui.i18n import _current_lang

    run_id, _, _ = await staged_run(
        real_engine,
        spec=fake_spec(expected_locations=4, extra_expectations=[{
            "measure": "bank_cash", "key": "1000", "expected": "12.50",
        }]),
        email="mixed-unmeasured@example.com",
    )
    await migrations.run_migration(run_id)
    run = await load_run(real_engine, run_id)
    assert run.status == "failed" and run.reconciliation["blockers"] == 2
    async with maker(real_engine)() as s:
        english = (await migrations.run_view(s, await s.get(type(run), run_id)))["error"]["message"]
        token = _current_lang.set("de")
        try:
            german = (await migrations.run_view(s, await s.get(type(run), run_id)))["error"]["message"]
        finally:
            _current_lang.reset(token)
    assert english == t("migration.err_unmeasured", "en", n=1)
    assert german == t("migration.err_unmeasured", "de", n=1) != english


@pytest.mark.asyncio
async def test_reconciliation_pack_matches_stored_verification(client, session, migration_env, monkeypatch):
    from celerp.models.migration import MigrationRun
    from celerp.services import migrations

    admin_token = await register_admin(client)
    run_id = await migrate_as_owner(client, admin_token, prepared_by="Example Accountant")
    pack = f"/migrations/{run_id}/reconciliation/pack"
    token = admin_token

    r = await client.get(pack, headers=auth(token))
    assert r.status_code == 409 and refusal_text(r.json()["detail"]) == t("migration.err_not_verified", "en")
    assert (await client.get("/migrations/nope/reconciliation/pack", headers=auth(token))).status_code == 422
    staged_company = (await session.get(MigrationRun, uuid.UUID(run_id))).company_id
    other_owner = await _member_token(session, staged_company, "owner", "other-owner@example.com")
    r = await client.get(pack, headers=auth(other_owner))
    assert r.status_code == 404 and refusal_text(r.json()["detail"]) == NOT_FOUND

    generated = "2026-04-01T10:00:00+00:00"
    rows = [
        {"check": "document_count", "key": "Location", "currency": None, "source": "3", "celerp": "3",
         "difference": "0", "rule": "exact", "result": "pass"},
        {"check": "ar_by_customer", "key": "=HYPERLINK(\"http://example.invalid\")", "currency": "USD",
         "label": "=Customer", "source": "10.00", "celerp": "10.00", "difference": "0.00", "rule": "exact", "result": "pass"},
    ]
    run = await session.get(MigrationRun, uuid.UUID(run_id))
    run.reconciliation = {"generated_at": generated, "rows": rows, "blockers": 0}
    run.status = "running"  # a verification re-run is in progress
    await session.commit()

    r = await client.get(pack, headers=auth(token))
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    assert r.headers["content-disposition"] == f'attachment; filename="reconciliation-{run_id}.csv"'
    lines = list(csv.reader(io.StringIO(r.text)))
    header = {line[0]: line[1] for line in lines[:8]}
    assert header == {"Run id": run_id, "Source": "Fake source", "Mode": "Full history", "Cutover date": "--",
                      "Lock date": "--", "Source hash": run.source_artifact_sha256, "Prepared by": "Example Accountant",
                      "Generated at": generated}
    table = lines[lines.index(["Check", "Key", "Name", "Currency", "Source", "Celerp", "Difference", "Rule",
                               "Result"]) + 1:]
    assert len(table) == len(rows)
    for line, row in zip(table, rows):
        assert line[0] == row["check"] and line[4:] == [row["source"], row["celerp"], row["difference"],
                                                        row["rule"], row["result"]]
    assert table[1][1].startswith("'=")
    assert table[1][2] == "'=Customer"

    def unreadable(run):
        raise ValueError("stored verification is corrupt")

    monkeypatch.setattr(migrations, "reconciliation_pack_csv", unreadable)
    r = await client.get(pack, headers=auth(token))
    assert r.status_code == 500
    assert refusal_text(r.json()["detail"]) == t("migration.err_pack_failed", "en")


@pytest.mark.asyncio
async def test_prepared_by_is_validated_and_persisted(client, session, migration_env):
    from celerp.models.migration import MigrationRun
    from celerp.accounting_roles import Refused
    from celerp.services.migrations import validate_prepared_by

    assert validate_prepared_by("  Example Accountant  ") == "Example Accountant"
    assert validate_prepared_by("   ") is None
    assert validate_prepared_by(None) is None
    for bad in ("x" * 201, "Example\x07Accountant", "Example\nAccountant"):
        with pytest.raises(Refused):
            validate_prepared_by(bad)

    r = await scan_upload(client, fake_bytes())
    scan_token = r.json()["scan_token"]
    r = await save_decisions(client, scan_token, prepared_by="x" * 201)
    assert r.status_code == 422 and "prepared_by" in fields_refused(r.json()["detail"])
    start = {"scan_token": scan_token, "company_name": "Moved Co", "timezone": "UTC", "name": "Owner",
             "email": "owner@example.com", "password": "ownerpw123"}
    r = await client.post("/migrations/bootstrap/start", json=start)
    assert r.status_code == 422, r.text
    assert (await session.execute(select(MigrationRun))).scalars().all() == []

    r = await save_decisions(client, scan_token, prepared_by="  Example Accountant ")
    assert r.status_code == 200 and r.json()["scan"]["decisions"]["prepared_by"] == "Example Accountant"
    r = await client.post("/migrations/bootstrap/start", json=start)
    assert r.status_code == 201, r.text
    owner_token = r.json()["access_token"]
    run = await session.get(MigrationRun, uuid.UUID(r.json()["run_id"]))
    assert run.prepared_by == "Example Accountant"
    assert (await client.get(f"/migrations/{run.id}", headers=auth(owner_token))).json()["prepared_by"] == \
        "Example Accountant"

    # The owner is on an inactive staged company; move another company from it with no preparer.
    second_run = await migrate_as_owner(client, owner_token, prepared_by="")
    assert (await session.get(MigrationRun, uuid.UUID(second_run))).prepared_by is None


@pytest.mark.asyncio
async def test_concurrent_bootstrap_start_starts_one_migration(real_client, real_engine, migration_env):
    """Two simultaneous first-run starts from one scan create one owner, one company and one run."""
    r = await scan_upload(real_client, fake_bytes())
    scan_token = r.json()["scan_token"]
    assert (await save_decisions(real_client, scan_token)).status_code == 200

    async def start():
        return await real_client.post("/migrations/bootstrap/start", json={
            "scan_token": scan_token, "company_name": "Moved Co", "timezone": "UTC", "name": "Owner",
            "email": "owner@example.com", "password": "ownerpw123"})

    results = await asyncio.gather(start(), start())
    assert sorted(r.status_code for r in results) == [201, 409], [r.text for r in results]
    assert await count(real_engine, "users") == 1
    assert await count(real_engine, "companies") == 1
    assert await count(real_engine, "migration_runs") == 1


@pytest.mark.asyncio
async def test_fallback_journal_keeps_its_representation_when_its_coverage_row_is_relabelled(
    real_engine, migration_env,
):
    """RED before the change: the only coverage row for the payment is its relabelled
    journal fallback row, so the journal written for it was recorded as native."""
    from celerp.models.migration import MigrationEntityMap
    from celerp.services import migrations

    spec = fake_spec(coverage=fake_spec()["coverage"][:2] + [
        {"source_type": "Payment (journal fallback)", "count": 1, "coverage_class": "mapped_with_loss",
         "target": "journal"}])
    run_id, _, _ = await staged_run(real_engine, spec=spec)
    await migrations.run_migration(run_id)
    async with maker(real_engine)() as s:
        (journal,) = (await s.execute(select(MigrationEntityMap).where(
            MigrationEntityMap.migration_run_id == run_id,
            MigrationEntityMap.source_external_id == "pay-1:journal"))).scalars().all()
    assert journal.meta["representation"] == "journal_fallback"


async def test_the_runner_is_work_of_its_own_not_the_starting_requests(monkeypatch):
    """The runner outlives the request that starts it: it carries none of that request's
    state (its module admissions and refusals, the write tracking of its retry) and keeps
    only the starter's language for the messages it records."""
    from celerp.middleware import _WRITES
    from celerp.modules.boundary import _IN_USE, _REFUSALS
    from celerp.services import migrations
    from ui.i18n import current_lang, set_lang
    seen = []

    async def runner(run_id):
        seen.append((_IN_USE.get(), _REFUSALS.get(), _WRITES.get(), current_lang()))

    monkeypatch.setattr(migrations, "run_migration", runner)

    async def request():
        set_lang("de")
        _IN_USE.set({"company": frozenset({"celerp-docs"})})
        _REFUSALS.set([])
        _WRITES.set(object())
        migrations.schedule_run(uuid.uuid4())

    await asyncio.create_task(request())
    await asyncio.gather(*migrations.running_tasks())
    assert seen == [({}, None, None, "de")]
