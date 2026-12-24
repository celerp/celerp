# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Migration session ownership and staged-company isolation.

Moving another company in never replaces the owner's working session: the run is
controlled by its creator from any of their sessions, a token scoped to the staged
company reaches only the migration surfaces, and the owner keeps operating their
active company while the other one is staged."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from migration_support import (
    RUN_ROUTES,
    run_route,
    OWNER_EMAIL,
    OWNER_PASSWORD,
    auth,
    fake_bytes,
    finalize_run,
    load_run,
    maker,
    migrate_as_owner,
    migration_env,  # noqa: F401 - fixture
    real_client,  # noqa: F401 - fixture
    real_engine,  # noqa: F401 - fixture
    save_decisions,
    scan_upload,
    staged_run,
)
from shipped_sources import REPO, app_sources, shipped_sources, ui_sources
from test_helpers import create_item, default_location_id, make_authed_token, register_admin
from ui.i18n import refusal_text, t

NOT_FOUND = t("migration.err_not_found", "en")
STAGED = t("auth.company_staged", "en")


async def _company(session_or_engine, company_id):
    from celerp.models.company import Company
    async with maker(session_or_engine)() as s:
        return await s.get(Company, uuid.UUID(str(company_id)))


async def _link(engine, user_id, company_id, role: str = "owner", link_id: uuid.UUID | None = None):
    from celerp.models.accounting import UserCompany
    async with maker(engine)() as s:
        s.add(UserCompany(id=link_id or uuid.uuid4(), user_id=user_id, company_id=company_id, role=role))
        await s.commit()


async def _token(engine, user_id, company_id, role: str = "owner") -> str:
    async with maker(engine)() as s:
        return await make_authed_token(s, str(user_id), str(company_id), role)


@pytest.mark.asyncio
async def test_staged_flag_is_server_controlled_and_cleared_by_finalize(real_client, real_engine, migration_env):
    from celerp.models.company import Company
    from celerp.services import migrations

    admin_token = await register_admin(real_client)
    async with maker(real_engine)() as s:
        normal = await s.scalar(select(Company).where(Company.name == "Perm Co"))
    assert normal.is_migration_staged is False

    run_id, company_id, user_id = await staged_run(real_engine)
    staged = await _company(real_engine, company_id)
    assert (staged.is_active, staged.is_migration_staged) == (False, True)

    # Not a company setting: a settings write cannot clear it.
    r = await real_client.patch("/companies/me", headers=auth(admin_token), json={"is_migration_staged": True})
    assert (await _company(real_engine, normal.id)).is_migration_staged is False, r.text

    await migrations.run_migration(run_id)
    async with maker(real_engine)() as s:
        await finalize_run(s, await migrations.get_owned_migration_run(s, run_id, user_id))
    done = await _company(real_engine, company_id)
    assert (done.is_active, done.is_migration_staged) == (True, False)


@pytest.mark.asyncio
async def test_staged_token_reaches_only_migration_routes(real_client, real_engine, migration_env):
    run_id, company_id, user_id = await staged_run(real_engine, start=False)
    token = await _token(real_engine, user_id, company_id)

    r = await real_client.post("/docs", json={"doc_type": "invoice"}, headers=auth(token))
    assert r.status_code == 403 and refusal_text(r.json()["detail"]) == STAGED, r.text
    r = await real_client.patch(f"/items/{uuid.uuid4()}", headers=auth(token),
                                json={"fields_changed": {"name": {"old": None, "new": "X"}}})
    assert r.status_code == 403 and refusal_text(r.json()["detail"]) == STAGED, r.text
    r = await real_client.get("/companies/me", headers=auth(token))
    assert r.status_code == 403 and refusal_text(r.json()["detail"]) == STAGED, r.text

    assert (await real_client.get(f"/migrations/{run_id}", headers=auth(token))).status_code == 200
    r = await real_client.post(f"/migrations/{run_id}/start", headers=auth(token))
    assert r.status_code == 202, r.text
    r = await real_client.post(f"/migrations/{run_id}/cancel", headers=auth(token))
    assert r.status_code == 202 and r.json()["status"] == "cancel_requested", r.text
    r = await real_client.get("/migrations/staged", headers=auth(token))
    assert r.status_code == 200 and r.json()["id"] == str(run_id), r.text


@pytest.mark.asyncio
async def test_staged_company_is_never_under_a_tax_authority_obligation(real_client, real_engine, migration_env):
    """A migration books each issued document from its source status. An obligation would hold
    those documents as drafts to be booked again once recorded, so the company a migration
    fills starts with none and its token reaches no route that writes one."""
    from celerp.compliance import obligation
    from celerp.models.company import Company

    _, company_id, user_id = await staged_run(real_engine, start=False)
    token = await _token(real_engine, user_id, company_id)
    stored = {"obligation": {"country": "zzPH", "module": "celerp-l10n-zzph", "from": "2026-01-01", "to": None},
              "branches": []}
    for method, path, body in (("PUT", "/compliance/obligation", {"tax_compliance": stored, "digest": ""}),
                               ("POST", "/compliance/branches", {"location_id": str(uuid.uuid4()), "pos": "POS-1"})):
        r = await real_client.request(method, path, headers=auth(token), json=body)
        assert r.status_code == 403 and refusal_text(r.json()["detail"]) == STAGED, (path, r.text)
    async with maker(real_engine)() as s:
        company = await s.get(Company, company_id)
        assert company.is_migration_staged and obligation.named(company.settings) is None


@pytest.mark.asyncio
async def test_start_from_scan_keeps_the_working_session_and_company(real_client, real_engine, migration_env):
    """The owner's Company A token starts, watches and controls the run, and keeps
    writing documents, payments and inventory in A while the other company is staged."""
    admin_token = await register_admin(real_client)
    headers = auth(admin_token)

    r = await scan_upload(real_client, fake_bytes(), token=admin_token)
    scan_token = r.json()["scan_token"]
    assert (await save_decisions(real_client, scan_token, token=admin_token)).status_code == 200
    r = await real_client.post("/migrations/start-from-scan", headers=headers,
                               json={"scan_token": scan_token, "company_name": "Moved Co", "timezone": "UTC"})
    assert r.status_code == 201, r.text
    assert set(r.json()) == {"run_id", "preparing"}
    run_id = r.json()["run_id"]

    r = await real_client.get(f"/migrations/{run_id}", headers=headers)
    assert r.status_code == 200 and r.json()["company_name"] == "Moved Co", r.text
    r = await real_client.post(f"/migrations/{run_id}/cancel", headers=headers)
    assert r.status_code == 202, r.text

    me = await real_client.get("/companies/me", headers=headers)
    assert me.status_code == 200 and me.json()["name"] == "Perm Co"
    location_id = await default_location_id(real_client, headers)
    item_id = await create_item(real_client, headers, location_id, sku="SKU-A-1")
    r = await real_client.patch(f"/items/{item_id}", headers=headers,
                                json={"fields_changed": {"name": {"old": "Perm Item", "new": "Renamed"}}})
    assert r.status_code == 200, r.text
    r = await real_client.post("/docs", headers=headers, json={
        "doc_type": "invoice", "total": 10.0,
        "line_items": [{"entity_id": item_id, "sku": "SKU-A-1", "name": "Renamed",
                        "quantity": 1, "unit_price": 10.0, "sell_by": "piece"}]})
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    assert (await real_client.post(f"/docs/{doc_id}/finalize", headers=headers)).status_code == 200
    r = await real_client.post(f"/docs/{doc_id}/payment", headers=headers, json={
        "amount": 10.0, "payment_date": "2026-07-01", "bank_account": "1111"})
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_only_the_creator_controls_a_run(real_client, real_engine, migration_env):
    """Another owner of the staged company, even on a token scoped to it, cannot see or act on the run."""
    from celerp.models.company import User

    admin_token = await register_admin(real_client)
    run_id = await migrate_as_owner(real_client, admin_token)
    run = await load_run(real_engine, uuid.UUID(run_id))
    async with maker(real_engine)() as s:
        other = User(email="other-owner@example.com", name="Other")
        s.add(other)
        await s.commit()
    await _link(real_engine, other.id, run.company_id)
    other_token = await _token(real_engine, other.id, run.company_id)

    for method, path in RUN_ROUTES:
        r = await run_route(real_client, method, f"/migrations/{run_id}{path}", auth(other_token))
        assert r.status_code == 404 and refusal_text(r.json()["detail"]) == NOT_FOUND, (path, r.text)
    # The same answer for a run that is gone and one that is someone else's, so it names
    # both and gives no advice another user cannot follow.
    assert "only the user who started it can open it" in NOT_FOUND and "Start a new one" not in NOT_FOUND
    assert (await load_run(real_engine, uuid.UUID(run_id))).status == "running"


@pytest.mark.asyncio
async def test_login_prefers_an_active_company_over_a_staged_one(real_client, real_engine, migration_env):
    from celerp.models.company import Company, User
    from celerp.services.auth import decode_access_token

    await real_client.post("/auth/register", json={
        "company_name": "Working Co", "email": OWNER_EMAIL, "name": "Owner", "password": OWNER_PASSWORD})
    async with maker(real_engine)() as s:
        user = await s.scalar(select(User).where(User.email == OWNER_EMAIL))
        working = await s.scalar(select(Company.id).where(Company.name == "Working Co"))
        staged = Company(name="Staged Co", slug=f"staged-{uuid.uuid4().hex[:8]}", settings={},
                         is_active=False, is_migration_staged=True)
        s.add(staged)
        await s.commit()
    # The staged link sorts first by id, so only an explicit preference picks the working company.
    await _link(real_engine, user.id, staged.id, link_id=uuid.UUID(int=0))
    r = await real_client.post("/auth/login", json={"email": OWNER_EMAIL, "password": OWNER_PASSWORD})
    assert r.status_code == 200, r.text
    assert decode_access_token(r.json()["access_token"])["company_id"] == str(working)


@pytest.mark.asyncio
@pytest.mark.parametrize("working_active", [True, False], ids=["active", "deactivated"])
async def test_login_passes_over_an_older_deactivated_company(real_client, real_engine, migration_env,
                                                              working_active):
    """A sign-in lands on an active company, else on one still being moved in, and only
    then on a deactivated company its owner can reactivate."""
    from celerp.models.company import Company, User
    from celerp.services.auth import decode_access_token

    await real_client.post("/auth/register", json={
        "company_name": "Working Co", "email": OWNER_EMAIL, "name": "Owner", "password": OWNER_PASSWORD})
    async with maker(real_engine)() as s:
        user = await s.scalar(select(User).where(User.email == OWNER_EMAIL))
        working = await s.scalar(select(Company).where(Company.name == "Working Co"))
        working.is_active = working_active
        closed = Company(name="Closed Co", slug=f"closed-{uuid.uuid4().hex[:8]}", settings={}, is_active=False)
        staged = Company(name="Staged Co", slug=f"staged-{uuid.uuid4().hex[:8]}", settings={},
                         is_active=False, is_migration_staged=True)
        s.add_all([closed, staged])
        await s.commit()
    await _link(real_engine, user.id, closed.id, link_id=uuid.UUID(int=0))
    await _link(real_engine, user.id, staged.id, link_id=uuid.UUID(int=1))
    r = await real_client.post("/auth/login", json={"email": OWNER_EMAIL, "password": OWNER_PASSWORD})
    assert r.status_code == 200, r.text
    landed = decode_access_token(r.json()["access_token"])["company_id"]
    assert landed == str(working.id if working_active else staged.id)


@pytest.mark.asyncio
async def test_open_runs_lead_their_creator_back_to_a_move(real_client, real_engine, migration_env):
    """A move in progress is listed for the person who started it, from any company they are on,
    until it completes or its kept source is gone; another owner never sees it."""
    import shutil

    from celerp.services import migration_scan_store as store
    from celerp.models.company import User
    from celerp.models.migration import MigrationRun

    admin_token = await register_admin(real_client)
    run_id = await migrate_as_owner(real_client, admin_token, company_name="Moved Co")
    r = await real_client.get("/migrations/open", headers=auth(admin_token))
    assert r.status_code == 200, r.text
    assert r.json() == {"items": [{"id": run_id, "company_name": "Moved Co", "status": "running",
                                   "preparing": False}]}

    run = await load_run(real_engine, uuid.UUID(run_id))
    async with maker(real_engine)() as s:
        other = User(email="other-owner@example.com", name="Other")
        s.add(other)
        await s.commit()
    await _link(real_engine, other.id, run.company_id)
    other_token = await _token(real_engine, other.id, run.company_id)
    assert (await real_client.get("/migrations/open", headers=auth(other_token))).json() == {"items": []}

    async def _set_status(status: str) -> list:
        async with maker(real_engine)() as s:
            (await s.get(MigrationRun, uuid.UUID(run_id))).status = status
            await s.commit()
        return (await real_client.get("/migrations/open", headers=auth(admin_token))).json()["items"]

    assert [i["status"] for i in await _set_status("failed")] == ["failed"]
    assert await _set_status("completed") == []
    shutil.rmtree(store.run_dir(uuid.UUID(run_id)))
    assert await _set_status("failed") == [], "a stopped run whose source is gone cannot resume"


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke", ["membership", "role"])
async def test_open_runs_stop_leading_back_once_the_person_may_no_longer_manage_the_company(
        real_client, real_engine, migration_env, revoke):
    """The list of moves in progress follows the run page's access rule: once the creator's
    membership ends, or their role no longer manages the company, the move and its company's
    name leave the list as the run page closes to them; restoring the access brings both back."""
    from sqlalchemy import update

    from celerp.models.accounting import UserCompany
    from celerp.services.migrations import open_runs

    admin_token = await register_admin(real_client)
    run_id = await migrate_as_owner(real_client, admin_token, company_name="Moved Co")
    run = await load_run(real_engine, uuid.UUID(run_id))
    changed, restored = ({"is_active": False}, {"is_active": True}) if revoke == "membership" else (
        {"role": "manager"}, {"role": "owner"})

    async def _access(values: dict) -> tuple[list, list, int]:
        async with maker(real_engine)() as s:
            await s.execute(update(UserCompany).where(UserCompany.user_id == run.created_by_user_id,
                                                      UserCompany.company_id == run.company_id).values(**values))
            await s.commit()
            listed = [i["id"] for i in await open_runs(s, run.created_by_user_id)]
        served = (await real_client.get("/migrations/open", headers=auth(admin_token))).json()["items"]
        page = (await real_client.get(f"/migrations/{run_id}", headers=auth(admin_token))).status_code
        return listed, [i["id"] for i in served], page

    assert await _access(changed) == ([], [], 404)
    assert await _access(restored) == ([run_id], [run_id], 200)


@pytest.mark.asyncio
async def test_migration_runs_only_in_staged_company_without_funds(real_client, real_engine, migration_env):
    """A migration writes only into a staged company, whose token reaches no fund route, so no
    fund is ever asked during a run; the reconciled role map holds no restricted net assets
    account (only turning funds on maps it); migrated journal lines are marked ``migration`` and post as before."""
    from celerp.accounting_roles import SEEDED_TARGETS, AccountRole
    from celerp.models.accounting import UserCompany
    from celerp.models.company import Company, User
    from celerp.models.projections import Projection
    from celerp.services.account_roles import reconcile_company, role_map
    from celerp_accounting.import_service import AccImportRecord, import_journal_records

    await register_admin(real_client)  # the install's first user, before the run's owner
    run_id, company_id, user_id = await staged_run(real_engine, start=False)
    token = await _token(real_engine, user_id, company_id)
    async with maker(real_engine)() as s:
        assert (await s.get(Company, company_id)).is_migration_staged
    for method, path, body in (("put", "/accounting/funds/setting", {"enabled": True}),
                               ("get", "/accounting/funds", None),
                               ("put", "/accounting/funds/connection-defaults",
                                {"origin": "accounting_system", "source_key": "xero", "value": "unrestricted",
                                 "expected_version": 0, "request_key": "k"})):
        r = await real_client.request(method.upper(), path, headers=auth(token), **({"json": body} if body else {}))
        assert r.status_code == 403 and refusal_text(r.json()["detail"]) == STAGED, (path, r.text)

    assert AccountRole.RESTRICTED_NET_ASSETS not in SEEDED_TARGETS  # reconcile never maps it
    async with maker(real_engine)() as s:
        admin = await s.scalar(select(User).where(User.email == "admin@perm.example"))
        running = await s.scalar(select(UserCompany.company_id).where(UserCompany.user_id == admin.id))
        await reconcile_company(s, running)
        await s.commit()
        assert AccountRole.RESTRICTED_NET_ASSETS.value not in role_map((await s.get(Company, running)).settings)

        entity_id = f"je:{uuid.uuid4()}"
        outcome = await import_journal_records(s, running, admin.id, [AccImportRecord(
            entity_id=entity_id, event_type="acc.journal_entry.created", source="migration",
            idempotency_key=uuid.uuid4().hex, data={"status": "posted", "ts": "2026-01-16", "memo": "Migrated",
                                                     "entries": [{"account": "1111", "debit": 9.0, "credit": 0},
                                                                 {"account": "4100", "debit": 0, "credit": 9.0}]})],
            origin="migration")
        await s.commit()
        assert [r.status for r in outcome.records] == ["created"], outcome.records
        state = (await s.get(Projection, (running, entity_id))).state
    assert state["status"] == "posted" and state.get("origin") == "migration"
    assert [e.get("origin") for e in state["entries"]] == ["migration", "migration"]
    assert not any(e.get("fund_id") for e in state["entries"])


@pytest.mark.asyncio
async def test_an_import_fills_only_a_company_it_created_that_no_connector_has_synced(
        real_client, real_engine, migration_env, connector_modules_running):
    """An import never lands beside records a connector already synced, so no Xero invoice is
    written a second time by importing after a sync. A run is made in one place, for a company
    created there and then, staged and empty; and until the import is finished that company's
    token reaches no connector route, so nothing is connected to it or synced into it."""
    import ast

    run_id, company_id, user_id = await staged_run(real_engine, start=False)
    token = await _token(real_engine, user_id, company_id)
    for path, body in (("/connectors/xero/credentials", {"access_token": "x"}), ("/connectors/xero/sync", {}),
                       ("/connectors/xero/sync-plan", {}), ("/connectors/xero/first-sync", {})):
        r = await real_client.post(path, json=body, headers=auth(token))
        assert r.status_code == 403 and refusal_text(r.json()["detail"]) == STAGED, (path, r.text)

    made, runs = [], []
    for source in app_sources():
        for fn in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call)):
                name = getattr(call.func, "attr", None) or getattr(call.func, "id", None)
                if name == "MigrationRun":
                    runs.append((str(source.relative_to(REPO)), fn.name))
                elif name == "create_run":
                    company = next(k.value.id for k in call.keywords if k.arg == "company")
                    source_of = next(ast.unparse(n.value.value.func) for n in ast.walk(fn)
                                     if isinstance(n, ast.Assign) and isinstance(n.value, ast.Await)
                                     and any(isinstance(t_, ast.Name) and t_.id == company for t_ in n.targets))
                    made.append((str(source.relative_to(REPO)), fn.name, source_of))
    assert runs == [("celerp/services/migrations.py", "create_run")], runs
    assert made == [("celerp/routers/migrations.py", "_stage", "provision_migration_company")], made
