# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""End to end on a demo company on the zzPH fixture country with its compliance module: Settings
> Tax compliance set up with an obligation, a branch with its permit, a credential and an
approved baseline until the checklist reads Ready; invoices accepted, rejected and left
unanswered until an admin records the outcome; an issued invoice refusing edits, voided through
the authority and a refused cancellation; a back-dated invoice drawing its own period's number
and a range past its end refused; the Modules page naming a newer release; and a viewer who
reads all of it and changes none of it."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from l10n_b_support import zz_company
from l10n_c_support import (  # noqa: F401 (fixture)
    data_dir, first_location, obliged, record, store_credential,
)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_money_support import doc, get, line, ok, post
from test_l10n_c_issuance import _authority, _entries  # noqa: F401 (fixture)
from test_migration_lifecycle import _member_token

from .test_from_items_tax_e2e import _seed_demo_items
from .test_l10n_b_journey import _run, _tab, _text

pytestmark = pytest.mark.browser

ISSUED = "Issued under a tax authority obligation"


async def _send_due(minutes: float = 0, base: datetime | None = None) -> int:
    from celerp.compliance.scheduler import send_due
    return await send_due((base or datetime.now(timezone.utc)) + timedelta(minutes=minutes))


def _badge_text(page, ui_server: str, token: str, path: str) -> str:
    """The page text in lower case: a status badge shows its text in capitals."""
    return _text(page, ui_server, token, path).casefold()


def test_l10n_c_journey(page, api_server, ui_server, zz_modules, data_dir, _authority, monkeypatch):  # noqa: F811
    from playwright.sync_api import expect

    zzph = _authority

    # 1. Settings > Tax compliance: obligation, branch with permit, credential, approved baseline.
    async def setup(client, session):
        auth = await zz_company(client, session, "zzPH")
        module = await obliged(client, auth)
        loc = await first_location(client, auth)
        branch = ok(await client.post("/compliance/branches", headers=auth["headers"], json={
            "location_id": loc, "pos": "POS-1",
            "permit": {"reference": "PTU-0001", "scope": "invoices", "from": "2026-01-01", "to": None}}))
        handle = ok(await store_credential(client, auth, module))["handle"]
        before = ok(await client.get("/compliance/checklist", headers=auth["headers"]))
        approval = ok(await record(client, auth, "approval", reference="AUTH-REF-1"))
        ok(await record(client, auth, "authorization", reference="AUTH-REF-1",
                        module_version=approval["module_version"]))
        after = ok(await client.get("/compliance/checklist", headers=auth["headers"]))
        return auth, module, loc, branch["branch_id"], handle, before, after

    auth, module, loc, branch, handle, before, after = _run(api_server, setup)
    token = auth["headers"]["Authorization"].removeprefix("Bearer ")
    with httpx.Client(base_url=api_server, headers=auth["headers"], timeout=30) as api:
        _seed_demo_items(api)
    assert before["ready"] is False and after["ready"] is True, (before, after)
    settings_text = _text(page, ui_server, token, "/settings/tax-compliance")
    assert "Ready" in settings_text and "PTU-0001" in settings_text and module in settings_text
    assert "Authority certificate" in _text(page, ui_server, token, "/settings/tax-compliance/credentials")
    assert "AUTH-REF-1" in _text(page, ui_server, token, "/settings/tax-compliance/approval")

    # 2. Issue: accepted with authority ids and one journal entry; rejected back to draft; a
    #    timeout queried, then recorded by an admin after a day.
    async def issue(client, session):
        async def draft(**fields):
            return await doc(client, auth, "invoice", [line(100.0)], from_location_id=loc, **fields)

        accepted = await draft()
        ok(await post(client, auth, f"/docs/{accepted}/finalize"))
        await _send_due()
        entries = await _entries(session, auth, accepted)

        rejected = await draft()
        zzph.SCRIPT.update({"send": "rejected"})
        ok(await post(client, auth, f"/docs/{rejected}/finalize"))
        await _send_due()

        unknown = await draft()
        zzph.SCRIPT.update({"send": "timeout", "query": "timeout"})
        op = ok(await post(client, auth, f"/docs/{unknown}/finalize"))["issuing"]
        t0 = datetime.now(timezone.utc)
        await _send_due(0, t0)
        await _send_due(24 * 60 + 1, t0)
        zzph.SCRIPT.clear()
        return accepted, await get(client, auth, accepted), entries, rejected, await get(client, auth, rejected), unknown, op

    accepted, issued, entries, rejected, back, unknown, op = _run(api_server, issue)
    control = issued["legal_facts"]["authority"]["control_number"]
    assert issued["status"] != "draft" and entries == 1
    assert control in _text(page, ui_server, token, f"/docs/{accepted}")
    assert back["status"] == "draft" and "buyer tin not registered" in _badge_text(page, ui_server, token, f"/docs/{rejected}")
    ctx, tab = _tab(page, ui_server, token, "/settings/tax-compliance/operations")
    try:
        expect(tab.get_by_role("cell", name="No answer", exact=True).first).to_be_visible()
        tab.get_by_text("Record authority outcome").first.click()
        tab.locator("details form [name=reference]").first.fill("BIR-REF-9")
        tab.locator("details form select[name=state]").first.select_option("accepted")
        tab.get_by_role("button", name="Record authority outcome").click()
        expect(tab.get_by_text("BIR-REF-9").first).to_be_visible()
    finally:
        ctx.close()
    assert _run(api_server, lambda client, session: get(client, auth, unknown))["status"] != "draft"

    # 3. The issued invoice refuses edits; a void with cancel; a refused cancel leaves it issued.
    async def void(client, session):
        edit = await client.patch(f"/docs/{accepted}", headers=auth["headers"], json={"notes_internal": "x"})
        cancel = ok(await post(client, auth, f"/docs/{accepted}/void", {"idempotency_key": uuid.uuid4().hex}))
        await _send_due()
        voided = await get(client, auth, accepted)
        zzph.SCRIPT.update({"cancel": "refused"})
        refused = ok(await post(client, auth, f"/docs/{unknown}/void", {"idempotency_key": uuid.uuid4().hex}))
        await _send_due()
        zzph.SCRIPT.clear()
        return edit, cancel, voided, refused, await get(client, auth, unknown)

    edit, cancel, voided, refused, kept = _run(api_server, void)
    assert edit.status_code == 409 and ISSUED in edit.text, edit.text
    assert "cancelling" in cancel and voided["status"] == "void"
    assert "cancelling" in refused and kept["status"] not in ("void", "draft")
    assert "the authority refused the cancellation" in _badge_text(page, ui_server, token, f"/docs/{unknown}")

    # 4. A back-dated invoice draws its own period's number; a range past its end is refused.
    async def numbering(client, session):
        ok(await client.patch("/docs/sequences/invoice", headers=auth["headers"],
                              json={"pattern": "{PREFIX}-{YYYY}{MM}-{####}"}))
        last_month = (datetime.now(timezone.utc).replace(day=1) - timedelta(days=1)).date()
        old = await doc(client, auth, "invoice", [line(50.0)], from_location_id=loc, issue_date=last_month.isoformat())
        ok(await post(client, auth, f"/docs/{old}/finalize"))
        await _send_due()
        numbered = await get(client, auth, old)
        ok(await client.patch("/docs/sequences/invoice", headers=auth["headers"], json={"authority_range": {
            "invoice": {"from": 1, "to": 1, "expires": "2099-12-31", "reference": "ATP-END"}}}))
        # The range counts from its own first number: it gives its one number, then refuses.
        last = await doc(client, auth, "invoice", [line(50.0)], from_location_id=loc)
        ok(await post(client, auth, f"/docs/{last}/finalize"))
        await _send_due()
        granted = await get(client, auth, last)
        past = await doc(client, auth, "invoice", [line(50.0)], from_location_id=loc)
        return old, last_month, numbered, granted, await post(client, auth, f"/docs/{past}/finalize")

    old, last_month, numbered, granted, past = _run(api_server, numbering)
    assert last_month.strftime("%Y%m") in numbered["ref_id"], numbered["ref_id"]
    assert granted["ref_id"].endswith("-0001") and granted["status"] != "draft", granted
    assert past.status_code == 409 and "ATP-END" in past.text, past.text

    # 5. Modules: a newer catalogue release is named with its notes.
    mod = {"name": "zzph-compliance", "label": "zzPH compliance", "version": "1.2.0", "author": "A",
           "enabled": True, "running": True}
    newer = "1.3.0"
    monkeypatch.setattr("ui.api_client.get_modules", AsyncMock(return_value=[mod]))
    monkeypatch.setattr("ui.marketplace_catalog.fetch_catalog", AsyncMock(return_value=([{
        "id": mod["name"], "name": mod["label"], "description": "Module", "author": "Celerp", "license": "MIT",
        "tier": "official", "version": newer, "release_notes": "Adds the 2027 withholding rates."}], False)))
    ctx, tab = _tab(page, ui_server, token, "/modules")
    try:
        expect(tab.get_by_text(f"Update available {newer}").first).to_be_visible()
        tab.get_by_text("Release notes").first.click()
        expect(tab.get_by_text("Adds the 2027 withholding rates.").first).to_be_visible()
    finally:
        ctx.close()

    # 6. A viewer reads and changes nothing.
    async def viewer(client, session):
        vtoken = await _member_token(session, auth["company_id"], "viewer", f"viewer-{uuid.uuid4().hex[:6]}@x.example")
        vh = {"Authorization": f"Bearer {vtoken}"}
        draft = await doc(client, auth, "invoice", [line(10.0)], from_location_id=loc)
        reads = [(await client.get(f"/docs/{old}", headers=vh)).status_code]
        edits = [
            (await client.put("/compliance/obligation", headers=vh, json={"tax_compliance": {}, "digest": "x"})).status_code,
            (await client.post("/compliance/branches", headers=vh, json={"location_id": loc})).status_code,
            (await client.post("/compliance/credentials", headers=vh, data={"label": "x", "module": module, "secret": "s"})).status_code,
            (await client.delete(f"/compliance/credentials/{handle}", headers=vh)).status_code,
            (await client.post(f"/compliance/operations/{op}/outcome", headers=vh,
                               json={"state": "accepted", "reference": "R"})).status_code,
            (await client.post("/compliance/records", headers=vh, json={"kind": "approval", "reference": "R"})).status_code,
            (await client.post(f"/docs/{draft}/finalize", headers=vh)).status_code,
            (await client.post(f"/docs/{accepted}/void", headers=vh, json={"idempotency_key": "v"})).status_code,
            (await client.patch(f"/compliance/branches/{branch}", headers=vh, json={"permit": {}})).status_code,
        ]
        return vtoken, reads, edits

    vtoken, reads, edits = _run(api_server, viewer)
    assert reads == [200] and edits == [403] * len(edits), (reads, edits)
    assert numbered["legal_facts"]["authority"]["control_number"] in _text(page, ui_server, vtoken, f"/docs/{old}")
