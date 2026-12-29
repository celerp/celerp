# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Who may use the localization part C routes: every route refuses each role below the one it
needs and lets that role through; a branch, credential or operation of another company is not
found."""
from __future__ import annotations

import uuid

import pytest

from celerp.compliance import operations
from celerp_docs import statutory
from l10n_b_support import ui, zz_company
from l10n_c_support import data_dir, governed, op_company  # noqa: F401 (fixture)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_money_support import get, post
from test_l10n_c_issuance import _authority, _draft, _issue, _issued, _lock, _run, _setup  # noqa: F401 (fixture)
from test_migration_lifecycle import _member_token

ROLES = ("viewer", "operator", "manager", "admin")


def _routes(module: str, branch: str, handle: str, op: str) -> list[tuple[str, str, str, dict]]:
    """(lowest role allowed, method, path, request keywords) for every route part C adds or
    changes; bodies that would change state are refused on their content, never applied."""
    permit = {"reference": "PTU-9", "scope": "invoices", "from": "2026-01-01", "to": None}
    return [
        ("manager", "GET", "/compliance/obligation", {}),
        ("manager", "GET", "/compliance/checklist", {}),
        ("admin", "PUT", "/compliance/obligation", {"json": {"tax_compliance": {}, "digest": "stale"}}),
        ("admin", "POST", "/compliance/branches", {"json": {"location_id": str(uuid.uuid4()), "permit": permit}}),
        ("admin", "PATCH", f"/compliance/branches/{branch}", {"json": {"permit": {**permit, "reference": ""}}}),
        ("admin", "GET", "/compliance/credentials", {}),
        ("admin", "POST", "/compliance/credentials", {"data": {"label": "", "module": module, "secret": "x"}}),
        ("admin", "POST", f"/compliance/credentials/{handle}/replace", {"data": {"secret": ""}}),
        ("admin", "DELETE", f"/compliance/credentials/{uuid.uuid4()}", {}),
        ("manager", "GET", "/compliance/operations", {}),
        ("admin", "POST", f"/compliance/operations/{op}/outcome", {"json": {"state": "accepted", "reference": ""}}),
        ("admin", "GET", "/compliance/records", {}),
        ("admin", "POST", "/compliance/records", {"json": {"kind": "promotion"}}),
        ("admin", "POST", f"/companies/me/modules/{module}/disable", {}),
        ("manager", "PATCH", "/docs/sequences/invoice", {"json": {"authority_range": {"invoice": {"from": 0}}}}),
        ("operator", "POST", f"/docs/{uuid.uuid4()}/finalize", {}),
        ("operator", "POST", f"/docs/{uuid.uuid4()}/void", {"json": {}}),
    ]


PAGES = (("manager", "/settings/tax-compliance"), ("manager", "/settings/tax-compliance/operations"),
         ("admin", "/settings/tax-compliance/credentials"), ("admin", "/settings/tax-compliance/approval"))


async def test_permissions_c_routes(client, session, zz_modules, data_dir):
    """[S1] [S2] [S3] [S4] [S5] [S6] [S9] [S10] [V3] [V9] Each route refuses the roles below the one
    P5 names and lets that role through; the pages show no tax compliance content below their
    role; a document page read logged out is a login redirect."""
    auth = await zz_company(client, session, "zzPH")
    g = await governed(client, auth, "zzPH")
    tokens = {role: await _member_token(session, auth["company_id"], role, f"{role}-{uuid.uuid4().hex[:6]}@t.test")
              for role in ROLES}

    for lowest, method, path, kwargs in _routes(g["module"], g["branch_id"], g["handle"], str(uuid.uuid4())):
        for role in ROLES:
            r = await client.request(method, path, headers={"Authorization": f"Bearer {tokens[role]}"}, **kwargs)
            if ROLES.index(role) < ROLES.index(lowest):
                assert r.status_code == 403, (role, method, path, r.status_code, r.text)
            else:
                assert r.status_code not in (401, 403), (role, method, path, r.status_code, r.text)

    for lowest, path in PAGES:
        for role in ROLES:
            page = await ui(auth, "GET", path, headers={"Authorization": f"Bearer {tokens[role]}"})
            if ROLES.index(role) < ROLES.index(lowest):
                assert "PTU-0001" not in page.text and g["handle"] not in page.text, (role, path)
            else:
                assert page.status_code == 200, (role, path, page.status_code)

    from httpx import ASGITransport, AsyncClient

    from ui.app import app as ui_app
    async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as anonymous:
        r = await anonymous.get(f"/docs/{uuid.uuid4()}", follow_redirects=False)
    assert r.status_code in (302, 303) and r.headers["location"].startswith("/login"), (r.status_code, r.headers)


async def test_permissions_c_path_ids_refused(client, session, zz_modules, data_dir):
    """[S1] [S2] [S5] [V3] [V9] A branch, credential or operation of another company is not
    found on every path that names it, and nothing of it changes."""

    auth = await zz_company(client, session, "zzPH")
    other = await zz_company(client, session, "zzPH")
    g = await governed(client, auth, "zzPH")
    op = await operations.open_operation(session, auth["company_id"], document_id=str(uuid.uuid4()), kind="invoice",
                                         series="invoice", number="INV-0001", module=g["module"],
                                         module_version="0.1.0", actor=None, submission={})
    await session.commit()
    oh = other["headers"]
    permit = {"reference": "PTU-9", "scope": "invoices", "from": "2026-01-01", "to": None}
    for method, path, kwargs in (
        ("PATCH", f"/compliance/branches/{g['branch_id']}", {"json": {"permit": permit}}),
        ("POST", f"/compliance/credentials/{g['handle']}/replace", {"data": {"secret": "other-secret"}}),
        ("DELETE", f"/compliance/credentials/{g['handle']}", {}),
        ("POST", f"/compliance/operations/{op}/outcome", {"json": {"state": "accepted", "reference": "R-1"}}),
    ):
        r = await client.request(method, path, headers=oh, **kwargs)
        assert r.status_code == 404, (method, path, r.status_code, r.text)
    listed = (await client.get("/compliance/credentials", headers=auth["headers"])).json()
    assert [c["handle"] for c in listed] == [g["handle"]]
    assert await operations.state(session, await op_company(session, op), op) == "pending"


async def test_statutory_operation_reached_only_from_its_company(client, session, zz_modules, data_dir, _authority):
    """A statutory operation is reachable only from its own company. A document whose legal
    facts name another company's operation is refused Finalize, Void and Send by e-invoice
    (409, no such operation), the other company's document is not posted, nothing is opened,
    and the lookups answer nothing for it."""
    auth, _, loc = await _setup(client, session)
    held = await _draft(client, auth, loc)
    op = await _issue(client, auth, held)
    await _lock(client, auth, (await get(client, auth, held))["issue_date"])
    await _run()
    await _lock(client, auth, None)
    theirs = (await get(client, auth, held))["legal_facts"]
    assert theirs["posting_refused"] and theirs["operation"] == op, theirs

    other, _, other_loc = await _setup(client, session)
    mine, draft = uuid.UUID(str(other["company_id"])), await _draft(client, other, other_loc)
    issued = await _issued(client, other, other_loc)
    own = (await get(client, other, issued))["legal_facts"]
    await statutory._record(session, mine, draft, theirs, None)
    await statutory._record(session, mine, issued, {**own, "operation": op}, None)
    await session.commit()
    opened = len(await operations.listing(session, mine))

    for path, body in ((f"/docs/{draft}/finalize", None), (f"/docs/{issued}/void", {"reason": "Wrong buyer"}),
                       (f"/docs/{issued}/send", {"sent_via": "einvoice", "idempotency_key": uuid.uuid4().hex})):
        r = await post(client, other, path, body)
        assert r.status_code == 409 and r.json()["detail"]["message_key"] == "compliance.err_operation_not_found", (
            path, r.status_code, r.text)
    session.expire_all()
    assert (await get(client, auth, held))["status"] == "draft"
    assert len(await operations.listing(session, mine)) == opened
    assert await operations.newest(session, mine, op) is None and await operations.state(session, mine, op) is None
    assert await operations.history(session, mine, op) == []
    owner = uuid.UUID(str(auth["company_id"]))
    recorded = len(await operations.history(session, owner, op))
    with pytest.raises(LookupError, match="No statutory operation"):
        await operations.append_state(session, mine, op, "sent")
    assert len(await operations.history(session, owner, op)) == recorded
    assert await operations.state(session, owner, op) == "accepted"
