# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Settings > Tax compliance and the pages around it: the obligation, branches and permits
stored whole against the digest last read, each setting refused naming its key; the checklist
reading Ready only when every item passes, pending rule changes and ending authority ranges;
the Modules page naming a newer catalogue release and its notes, and the catalogue's own
state; the compliance module refused a turn-off while an obligation names it; and the return
and delivery operations sent through the scheduler."""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from celerp.services.business_time import business_today

from l10n_b_support import ui, zz_company
from l10n_c_support import (  # noqa: F401 (fixture)
    COUNTRY_MODULE, FROM, data_dir, first_location, governed, obligation, obliged, put_obligation, record, store_credential,
)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_money_support import ok, post
from test_l10n_c_issuance import _authority, _draft, _issue, _issued, _op_state, _run  # noqa: F401

NO_OBLIGATION = "No tax authority obligation. Add one when your country's authority clears or approves invoices."
STALE = "Tax compliance settings changed since this page opened. Select Try again"


def _field(r, key: str) -> None:
    assert r.status_code == 422, (key, r.text)
    assert r.json()["detail"]["params"]["field"] == key, (key, r.text)


def _plain_module() -> str:
    """A loaded module with no tax compliance entries."""
    from celerp.modules import loader
    return next(m["name"] for m in loader._loaded if not (m.get("slots") or {}).get("tax_compliance"))


async def test_obligation_and_branch_permits(client, session, zz_modules, data_dir, _authority):
    """[S1] [V1] [V2] The obligation, branches and permits store whole with the digest read; a
    changed digest is refused with "Select Try again"; every V1 and V2 case gives its outcome; with no
    obligation the page says so and offers Add, with no branch the branch row reads --; removal
    after an operation is refused "End it on a date instead", a branch with issued documents
    "End its permit instead"."""
    auth = await zz_company(client, session, "zzPH")
    other = await zz_company(client, session, "zzPH")
    h = auth["headers"]

    empty = await ui(auth, "GET", "/settings/tax-compliance")
    assert empty.status_code == 200 and NO_OBLIGATION in empty.text
    first = await obligation(client, auth)
    assert not first["tax_compliance"] and first["digest"]

    module = await obliged(client, auth)
    stored = await obligation(client, auth)
    assert stored["tax_compliance"]["obligation"] == {"country": "zzPH", "module": module, "from": FROM, "to": None}
    assert stored["tax_compliance"]["branches"] == [] and stored["digest"] != first["digest"]
    page = await ui(auth, "GET", "/settings/tax-compliance")
    assert module in page.text and NO_OBLIGATION not in page.text and "--" in page.text

    # The digest read before the last write is refused, and nothing changes.
    stale = await put_obligation(client, auth, stored["tax_compliance"], digest=first["digest"])
    assert stale.status_code == 409 and STALE in stale.text, stale.text
    assert (await obligation(client, auth))["digest"] == stored["digest"]

    # V1: each obligation setting refused naming its key.
    good = {"country": "zzPH", "module": module, "from": FROM, "to": None}
    for value, key in (
        ({**good, "country": "zzES"}, "country"),
        ({**good, "module": "celerp_no_such_module"}, "module"),
        ({**good, "module": _plain_module()}, "module"),
        ({**good, "from": "2026-13-01"}, "from"),
        ({**good, "to": "2026-02-30"}, "to"),
        ({**good, "from": "2026-06-01", "to": "2026-05-31"}, "to"),
    ):
        _field(await put_obligation(client, auth, {"obligation": value, "branches": []}), key)

    # V2: each branch setting refused naming its key; another company's location or branch.
    location = await first_location(client, auth)
    permit = {"reference": "PTU-0001", "scope": "invoices", "from": FROM, "to": None}
    ok_branch = await client.post("/compliance/branches", headers=h,
                                  json={"location_id": location, "pos": "POS-1", "permit": permit})
    assert ok_branch.status_code == 200, ok_branch.text
    branch = ok_branch.json()["branch_id"]
    for body, key in (
        ({"location_id": await first_location(client, other)}, "location_id"),
        ({"location_id": str(uuid.uuid4())}, "location_id"),
        ({}, "location_id"),
        ({"pos": "P" * 65}, "pos"),
        ({"pos": "POS-2", "permit": {**permit, "reference": ""}}, "permit.reference"),
        ({"pos": "POS-2", "permit": {**permit, "reference": "R" * 101}}, "permit.reference"),
        ({"pos": "POS-2", "permit": {**permit, "scope": "S" * 201}}, "permit.scope"),
        ({"pos": "POS-2", "permit": {**permit, "from": "2026-02-30"}}, "permit.from"),
        ({"pos": "POS-2", "permit": {**permit, "to": "2025-12-31"}}, "permit.to"),
    ):
        _field(await client.post("/compliance/branches", headers=h,
                                 json={"location_id": location, "pos": "POS-1", "permit": permit, **body}), key)
    assert (await client.patch(f"/compliance/branches/{branch}", headers=other["headers"],
                               json={"permit": {**permit, "to": "2026-12-31"}})).status_code == 404
    ended = await client.patch(f"/compliance/branches/{branch}", headers=h, json={"permit": {**permit, "to": "2030-12-31"}})
    assert ended.status_code == 200, ended.text
    rows = (await obligation(client, auth))["tax_compliance"]["branches"]
    assert [(b["branch_id"], b["location_id"], b["pos"], b["permit"]["to"]) for b in rows] == [
        (branch, location, "POS-1", "2030-12-31")]
    # A permit edit changes only the fields it names: a second admin's edit of another field,
    # made on what they read before the first edit, keeps both.
    scoped = await client.patch(f"/compliance/branches/{branch}", headers=h, json={"permit": {"scope": "goods"}})
    assert scoped.status_code == 200, scoped.text
    [row] = (await obligation(client, auth))["tax_compliance"]["branches"]
    assert row["permit"] == {**permit, "scope": "goods", "to": "2030-12-31"}, row
    cleared = await client.patch(f"/compliance/branches/{branch}", headers=h, json={"permit": {"to": None}})
    assert cleared.status_code == 200, cleared.text
    [row] = (await obligation(client, auth))["tax_compliance"]["branches"]
    assert row["permit"] == {**permit, "scope": "goods", "to": None}, row
    _field(await client.patch(f"/compliance/branches/{branch}", headers=h, json={"permit": {"reference": ""}}),
           "permit.reference")
    reset = await client.patch(f"/compliance/branches/{branch}", headers=h, json={"permit": {**permit, "to": "2030-12-31"}})
    assert reset.status_code == 200, reset.text

    # A second branch with nothing issued under it can be removed by writing the key without it.
    spare = ok(await client.post("/compliance/branches", headers=h,
                                 json={"location_id": location, "pos": "POS-9", "permit": permit}))["branch_id"]
    current = (await obligation(client, auth))["tax_compliance"]
    removed = await put_obligation(client, auth, {**current, "branches": [b for b in current["branches"]
                                                                          if b["branch_id"] != spare]})
    assert removed.status_code == 200, removed.text

    # Once a document is issued: the branch and the obligation can only be ended on a date.
    loc_branch = (await governed(client, auth, "zzPH"))["branch_id"]
    await _issued(client, auth, location)
    current = (await obligation(client, auth))["tax_compliance"]
    without = await put_obligation(client, auth, {**current, "branches": [
        b for b in current["branches"] if b["branch_id"] != loc_branch]})
    assert without.status_code == 409 and "End its permit instead" in without.text, without.text
    gone = await put_obligation(client, auth, {**current, "obligation": None})
    assert gone.status_code == 409 and "End it on a date instead" in gone.text, gone.text
    dated = await put_obligation(client, auth, {**current, "obligation": {**current["obligation"], "to": "2030-12-31"}})
    assert dated.status_code == 200, dated.text


async def test_branch_permit_cell_sends_only_its_field(client, session, zz_modules, data_dir, monkeypatch):
    """Editing one permit cell sends that field alone, so an edit another admin made to a
    different field of the same permit since this page read it is kept."""
    auth = await zz_company(client, session, "zzPH")
    location = await first_location(client, auth)
    await ui(auth, "POST", "/settings/tax-compliance/branches", data={
        "location_id": location, "pos": "POS-1", "reference": "PTU-0001", "scope": "invoices", "from": FROM})
    [branch] = (await obligation(client, auth))["tax_compliance"]["branches"]
    sent = AsyncMock(return_value={})
    monkeypatch.setattr("ui.api_client.compliance_branch_update", sent)
    saved = await ui(auth, "PATCH", f"/settings/tax-compliance/branches/{branch['branch_id']}/to",
                     data={"value": "2031-06-30"})
    assert saved.status_code == 200, saved.text
    assert sent.await_args.args[1:] == (branch["branch_id"], {"permit": {"to": "2031-06-30"}}), sent.await_args


async def test_clearing_unused_obligation_stores_nothing(client, session, zz_modules, data_dir):
    """An obligation with nothing issued under it is removed by writing ``{}``: the key reads
    back empty, as for a company that never had one, not as an obligation of ``None``."""
    auth = await zz_company(client, session, "zzPH")
    await obliged(client, auth)
    cleared = await put_obligation(client, auth, {})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["tax_compliance"] == {}
    assert (await obligation(client, auth))["tax_compliance"] == {}


def _assert_date_inputs(page: str, form: str) -> None:
    """The Add form ``form`` asks for a required start date and an optional end date."""
    added = page[page.index(f'id="{form}"'):]
    assert '<input type="date" name="from" required class="form-input">' in added, added[:3000]
    assert '<input type="date" name="to" class="form-input">' in added, added[:3000]


async def test_obligation_and_branch_added_and_edited_on_the_page(client, session, zz_modules, data_dir):
    """The page's Add forms store the obligation for the company's country and a branch with its
    permit, and editing the obligation's end date and the branch's point of sale in place stores
    the typed value, each read back from the server."""
    auth = await zz_company(client, session, "zzPH")
    module = COUNTRY_MODULE["zzPH"]
    _assert_date_inputs((await ui(auth, "GET", "/settings/tax-compliance")).text, "obligation-add")
    added = await ui(auth, "POST", "/settings/tax-compliance/obligation", data={"module": module, "from": FROM})
    assert added.status_code == 200 and module in added.text, added.text
    stored = (await obligation(client, auth))["tax_compliance"]
    assert stored["obligation"] == {"country": "zzPH", "module": module, "from": FROM, "to": None}

    ended = await ui(auth, "PATCH", "/settings/tax-compliance/obligation/to", data={"value": "2030-12-31"})
    assert ended.status_code == 200 and "2030-12-31" in ended.text, ended.text
    stored = (await obligation(client, auth))["tax_compliance"]
    assert stored["obligation"] == {"country": "zzPH", "module": module, "from": FROM, "to": "2030-12-31"}

    location = await first_location(client, auth)
    branched = await ui(auth, "POST", "/settings/tax-compliance/branches", data={
        "location_id": location, "pos": "POS-1", "reference": "PTU-0001", "scope": "invoices", "from": FROM})
    assert branched.status_code == 200 and "PTU-0001" in branched.text, branched.text
    [branch] = (await obligation(client, auth))["tax_compliance"]["branches"]
    assert (branch["location_id"], branch["pos"], branch["permit"]["reference"]) == (location, "POS-1", "PTU-0001")

    moved = await ui(auth, "PATCH", f"/settings/tax-compliance/branches/{branch['branch_id']}/pos", data={"value": "POS-2"})
    assert moved.status_code == 200 and "POS-2" in moved.text, moved.text
    [branch] = (await obligation(client, auth))["tax_compliance"]["branches"]
    assert branch["pos"] == "POS-2"
    closed = await ui(auth, "PATCH", f"/settings/tax-compliance/branches/{branch['branch_id']}/to", data={"value": "2031-06-30"})
    assert closed.status_code == 200 and "2031-06-30" in closed.text, closed.text
    [branch] = (await obligation(client, auth))["tax_compliance"]["branches"]
    assert branch["permit"] == {"reference": "PTU-0001", "scope": "invoices", "from": FROM, "to": "2031-06-30"}

    base, row = "/settings/tax-compliance", f"/settings/tax-compliance/branches/{branch['branch_id']}"
    editors = {path: (await ui(auth, "GET", path + "/edit")).text
               for path in (base + "/obligation/module", base + "/obligation/to", row + "/pos")}
    module_editor, to_editor, pos_editor = editors.values()
    assert 'role="combobox"' in module_editor and f'data-value="{module}"' in module_editor, module_editor
    assert f'hx-patch="{base}/obligation/module"' in module_editor and 'aria-label="Module"' in module_editor
    assert 'type="date"' in to_editor and 'value="2030-12-31"' in to_editor, to_editor
    assert f'hx-patch="{base}/obligation/to"' in to_editor and 'aria-label="Valid to"' in to_editor
    assert 'type="text"' in pos_editor and 'value="POS-2"' in pos_editor, pos_editor
    assert f'hx-patch="{row}/pos"' in pos_editor and 'aria-label="Point of sale"' in pos_editor
    for path, shown in ((base + "/obligation/to/display", "2030-12-31"), (row + "/pos/display", "POS-2")):
        display = await ui(auth, "GET", path)
        assert display.status_code == 200 and shown in display.text and "cell--editing" not in display.text, display.text
    for path in (base + "/obligation/pos/edit", row + "/module/edit", base + "/obligation/pos/display",
                 row + "/module/display"):
        assert (await ui(auth, "GET", path)).status_code == 404, path
    for path in (base + "/obligation/pos", row + "/module"):
        assert (await ui(auth, "PATCH", path, data={"value": "X"})).status_code == 404, path
    _assert_date_inputs((await ui(auth, "GET", base)).text, "branch-add")


async def test_tax_compliance_checklist(client, session, zz_modules, data_dir, monkeypatch):
    """[S1] The checklist reads Ready only when module, credential, approval, fixtures and
    permits pass, else it names each open item with its link; pending rule changes are listed
    with their effective dates, soonest first; authority ranges with under 10% or 30 days left
    are listed."""
    from celerp.compliance import gate
    from celerp.modules import loader

    auth = await zz_company(client, session, "zzPH")
    module = await obliged(client, auth)
    open_items = ok(await client.get("/compliance/checklist", headers=auth["headers"]))
    assert open_items["ready"] is False
    states = {i["key"]: i for i in open_items["items"]}
    assert set(states) == {"module", "credential", "approval", "fixtures", "permits"}
    assert {k for k, i in states.items() if not i["ready"]} == {"credential", "approval", "permits"}
    for key in ("credential", "approval", "permits"):
        assert states[key]["message"] and states[key]["link"].startswith("/settings/tax-compliance"), states[key]
    page = await ui(auth, "GET", "/settings/tax-compliance")
    for key in ("credential", "approval", "permits"):
        assert states[key]["message"] in page.text and states[key]["link"] in page.text

    # A module that takes no credential has none to store: its credential item is ready.
    from celerp.compliance import entries
    with monkeypatch.context() as m:
        m.setattr(entries, "keys_of", lambda module, kind: [])
        no_kinds = ok(await client.get("/compliance/checklist", headers=auth["headers"]))
    assert next(i for i in no_kinds["items"] if i["key"] == "credential")["ready"] is True, no_kinds

    await governed(client, auth, "zzPH")
    ready = ok(await client.get("/compliance/checklist", headers=auth["headers"]))
    assert ready["ready"] is True and all(i["ready"] for i in ready["items"]), ready
    assert "Ready" in (await ui(auth, "GET", "/settings/tax-compliance")).text

    # A failing start-up fixture check and a module that is not loaded each reopen their item.
    monkeypatch.setattr(gate, "STARTUP", ["invoice-basic"])
    fixtures = ok(await client.get("/compliance/checklist", headers=auth["headers"]))
    assert fixtures["ready"] is False
    assert [i["key"] for i in fixtures["items"] if not i["ready"]] == ["fixtures"]
    monkeypatch.setattr(gate, "STARTUP", [])
    loaded = loader._loaded
    monkeypatch.setattr(loader, "_loaded", [m for m in loaded if m["name"] != module])
    missing = ok(await client.get("/compliance/checklist", headers=auth["headers"]))
    item = next(i for i in missing["items"] if i["key"] == "module")
    assert item["ready"] is False and item["link"] == "/modules", item
    monkeypatch.setattr(loader, "_loaded", loaded)

    # Pending rule changes, soonest first; a change already in force is not pending.
    manifest = next(m for m in loader._loaded if m["name"] == module)
    today = business_today(None)  # the company sets no timezone: its business day is UTC's
    later, sooner = (today + timedelta(days=90)).isoformat(), (today + timedelta(days=20)).isoformat()
    monkeypatch.setitem(manifest, "rule_changes", [
        {"version": "1", "schema_version": "1", "effective": "2026-01-01", "summary": "Rules in force"},
        {"version": "2", "schema_version": "2", "effective": sooner, "summary": "Sooner rules"},
        {"version": "3", "schema_version": "3", "effective": later, "summary": "Later rules"}])
    # Two authority ranges: one with 6 of 100 numbers left, one expiring in 20 days.
    far = (today + timedelta(days=400)).isoformat()
    ok(await client.patch("/docs/sequences/invoice", headers=auth["headers"], json={
        "authority_range": {"invoice": {"from": 1, "to": 100, "expires": far, "reference": "ATP-LOW"}}}))
    ok(await client.patch("/docs/sequences/invoice", headers=auth["headers"], json={"next": 95}))
    ok(await client.patch("/docs/sequences/credit_note", headers=auth["headers"], json={
        "authority_range": {"credit_note": {"from": 1, "to": 1000, "expires": sooner, "reference": "ATP-SOON"}}}))
    listed = ok(await client.get("/compliance/checklist", headers=auth["headers"]))
    assert [(c["version"], c["effective"]) for c in listed["rule_changes"]] == [("2", sooner), ("3", later)]
    assert {r["reference"] for r in listed["ranges"]} == {"ATP-LOW", "ATP-SOON"}
    page = await ui(auth, "GET", "/settings/tax-compliance")
    assert page.text.index("Sooner rules") < page.text.index("Later rules") and "Rules in force" not in page.text
    assert "ATP-LOW" in page.text and "ATP-SOON" in page.text

    # While Documents, which numbers from those ranges, is not running, none is listed.
    from celerp.compliance import checklist
    monkeypatch.setattr(checklist, "is_running", lambda name: name != "celerp-docs")
    assert ok(await client.get("/compliance/checklist", headers=auth["headers"]))["ranges"] == []


def _entry(module: dict, version: str, notes: str) -> dict:
    return {"id": module["name"], "name": module.get("label") or module["name"], "description": "Module",
            "author": "Celerp", "license": "MIT", "tier": "official", "version": version, "release_notes": notes}


INSTALLED = {"name": "zzph-compliance", "label": "zzPH compliance", "version": "1.2.0", "author": "A",
             "enabled": True, "running": True}


def _installed(monkeypatch) -> dict:
    """The installed table lists one module (the API's module list, as the Modules page reads it)."""
    monkeypatch.setattr("ui.api_client.get_modules", AsyncMock(return_value=[dict(INSTALLED)]))
    return INSTALLED


async def test_modules_update_available_and_notes(client, session, data_dir, monkeypatch):
    """[S7] A newer catalogue entry shows "Update available" with its release notes in the
    installed table; the same version shows no notice and the installed version stays."""
    auth = await zz_company(client, session, "zzPH")
    module = _installed(monkeypatch)
    newer = "1.3.0"
    monkeypatch.setattr("ui.marketplace_catalog.fetch_catalog", AsyncMock(return_value=(
        [_entry(module, newer, "Adds the 2027 withholding rates.")], False)))
    page = await ui(auth, "GET", "/modules")
    assert page.status_code == 200
    assert f"Update available {newer}" in page.text and "Adds the 2027 withholding rates." in page.text

    # The same version in the catalogue is no notice; nothing was installed by the page. (The
    # shell's system update card carries its own "Update available: v" text on every page,
    # so the check names this module's notice and its notes.)
    monkeypatch.setattr("ui.marketplace_catalog.fetch_catalog", AsyncMock(return_value=(
        [_entry(module, module["version"], "Same release.")], False)))
    same = await ui(auth, "GET", "/modules")
    assert f"Update available {module['version']}" not in same.text and "Same release." not in same.text
    assert f"v{module['version']}" in same.text


async def test_catalog_unreachable_notice(client, session, data_dir, monkeypatch):
    """[S7] [X2] From the cache the table reads "Last checked <date>"; with every source failing
    and no cache it reads "Could not check for updates", the installed list unchanged."""
    from ui import marketplace_catalog

    auth = await zz_company(client, session, "zzPH")
    module = _installed(monkeypatch)
    monkeypatch.setattr(marketplace_catalog, "CATALOG_SOURCES", ("http://127.0.0.1:9/catalog",))
    before = await ui(auth, "GET", "/modules")
    assert "Could not check for updates" in before.text and module["name"] in before.text

    checked = time.mktime((2026, 11, 30, 12, 0, 0, 0, 0, -1))
    marketplace_catalog._cache_path().write_text(json.dumps({
        "fetched_at": checked, "modules": [_entry(module, module["version"], "Cached.")]}), encoding="utf-8")
    cached = await ui(auth, "GET", "/modules")
    assert "Last checked" in cached.text and "Could not check for updates" not in cached.text
    assert "2026" in cached.text.split("Last checked", 1)[1][:40]
    assert module["name"] in cached.text


@pytest.mark.parametrize("start", ["in_force", "future"])
async def test_disable_refused_for_governed_company(client, session, zz_modules, data_dir, start):
    """[S10] [V8] Turning off the module an obligation names, in force or starting later, is
    refused 409 naming the obligation; an ended obligation and an ungoverned company turn it
    off as today."""
    auth = await zz_company(client, session, "zzPH")
    module = await obliged(client, auth)
    if start == "future":
        r = await put_obligation(client, auth, {"obligation": {
            "country": "zzPH", "module": module, "from": "2099-01-01", "to": None}, "branches": []})
        assert r.status_code == 200, r.text
    refused = await client.post(f"/companies/me/modules/{module}/disable", headers=auth["headers"])
    assert refused.status_code == 409, refused.text
    assert "obligation" in refused.text.lower() and "zzPH" in refused.text

    # Ended yesterday in the company's business day (no timezone set: UTC), not the machine's:
    # the turn-off is no longer refused for the obligation.
    yesterday = (business_today(None) - timedelta(days=1)).isoformat()
    r = await put_obligation(client, auth, {"obligation": {
        "country": "zzPH", "module": module, "from": "2020-01-01", "to": yesterday}, "branches": []})
    assert r.status_code == 200, r.text
    after = await client.post(f"/companies/me/modules/{module}/disable", headers=auth["headers"])
    assert "obligation" not in after.text.lower(), after.text

    plain = await zz_company(client, session, "zzPH")
    today = await client.post(f"/companies/me/modules/{module}/disable", headers=plain["headers"])
    assert "obligation" not in today.text.lower(), today.text


async def test_transports_return_and_delivery(client, session, zz_modules, data_dir, _authority):
    """[X3] A filed return under an obligation whose module has a `return` transport opens a
    return operation; Send of an issued invoice through the e-invoice network with a `delivery`
    transport opens a delivery operation; both are sent through the scheduler."""
    import celerp_l10n_zzes.compliance as zzes

    # The invoice is issued (and accepted through its own run) first, so the run below sends
    # only the return and the delivery.
    ph = await zz_company(client, session, "zzPH")
    await governed(client, ph, "zzPH")
    loc = await first_location(client, ph)
    doc_id = await _issued(client, ph, loc)

    es = await zz_company(client, session, "zzES")
    await governed(client, es, "zzES")
    per = "2026-3T"
    prepared = ok(await post(client, es, f"/tax-returns/303/{per}/prepare"))
    filed = ok(await post(client, es, f"/tax-returns/303/{per}/file", {"idempotency_key": uuid.uuid4().hex, "digest": prepared["digest"]}))
    returned = filed["operation_id"]
    assert await _op_state(session, returned) == "pending"

    emailed = ok(await post(client, ph, f"/docs/{doc_id}/send", {"sent_via": "email", "idempotency_key": uuid.uuid4().hex}))
    assert "delivery" not in emailed
    body = {"sent_via": "einvoice", "idempotency_key": uuid.uuid4().hex}
    r = await post(client, ph, f"/docs/{doc_id}/send", body)
    assert r.status_code == 200, r.text
    delivered = r.json()["delivery"]
    assert await _op_state(session, delivered) == "pending"
    # The same Send again answers the same delivery and opens no second one.
    assert ok(await post(client, ph, f"/docs/{doc_id}/send", body)) == r.json()

    assert await _run() == 2
    assert await _op_state(session, returned) == "accepted"
    assert await _op_state(session, delivered) == "accepted"
    assert ("send", delivered) in [c[:2] for c in _authority.CALLS], _authority.CALLS
    assert ("send", returned) in [c[:2] for c in zzes.CALLS], zzes.CALLS
    assert ok(await client.get(f"/tax-returns/303/{per}", headers=es["headers"]))["status"] == "filed"


async def test_credentials_and_approval_pages(client, session, zz_modules, data_dir, monkeypatch):
    """[S2] [S9] [BC7] The credentials page with none stored reads "No credentials stored" with
    Add; the approval page with no evidence reads "No module version has been checked yet"; a
    classification of a version an approval has already superseded is refused 409."""
    from celerp.modules import loader

    auth = await zz_company(client, session, "zzPH")
    module = await obliged(client, auth)
    creds = await ui(auth, "GET", "/settings/tax-compliance/credentials")
    assert creds.status_code == 200 and "No credentials stored" in creds.text
    approval = await ui(auth, "GET", "/settings/tax-compliance/approval")
    assert approval.status_code == 200 and "No module version has been checked yet" in approval.text
    from unittest.mock import patch

    from ui.api_client import APIError
    for status, shown in ((503, "Compliance store unavailable"), (403, "/dashboard")):
        with patch("ui.api_client.compliance_credentials",
                   new=AsyncMock(side_effect=APIError(status, "Compliance store unavailable"))):
            refused = await ui(auth, "GET", "/settings/tax-compliance/credentials")
        assert refused.status_code == 200 and "error-banner" in refused.text and shown in refused.text, refused.text
    ok(await store_credential(client, auth, module))
    assert "No credentials stored" not in (await ui(auth, "GET", "/settings/tax-compliance/credentials")).text

    ok(await record(client, auth, "approval", reference="AUTH-1"))
    trail = await ui(auth, "GET", "/settings/tax-compliance/approval")
    assert 'id="record-classification"' in trail.text and 'id="record-authorization"' in trail.text, trail.text
    with patch("ui.api_client.compliance_approval", new=AsyncMock(return_value={"module": module})):
        unversioned = await ui(auth, "GET", "/settings/tax-compliance/approval")
    assert unversioned.status_code == 200 and 'id="record-approval"' in unversioned.text, unversioned.text
    assert 'id="record-classification"' not in unversioned.text, unversioned.text
    rows = [{"created_at": "2026-10-03T09:00:00+00:00", "kind": kind, "module_version": "0.1.0", "body": body,
             "reference": reference} for kind, body, reference in (
        ("classification", {"classification": "reapproved"}, "AUTH-C"),
        ("submission", {"key": "permit-notice", "state": "filed"}, None),
        ("approval", {}, "AUTH-A"))]
    with patch("ui.api_client.compliance_records", new=AsyncMock(return_value=rows)):
        details = re.sub(r">\s+<", "><", (await ui(auth, "GET", "/settings/tax-compliance/approval")).text)
    assert "<td>Reapproved</td><td>AUTH-C</td>" in details, details
    assert "<td>permit-notice: Filed</td><td>--</td>" in details, details
    assert "<td>--</td><td>AUTH-A</td>" in details, details
    manifest = next(m for m in loader._loaded if m["name"] == module)
    monkeypatch.setitem(manifest, "version", "0.1.1")
    ok(await record(client, auth, "approval", reference="AUTH-2"))
    superseded = await record(client, auth, "classification", module_version="0.1.0", reference="AUTH-3",
                              body={"classification": "reapproved"})
    assert superseded.status_code == 409, superseded.text


async def test_tax_compliance_refusals_answer_in_place(client, session, zz_modules, data_dir):
    """Each tax compliance form answers a refusal with its reason and status for the page's error
    banner and stores nothing; a cell whose read or save is refused says why in the cell, keeping
    the typed value; a branch the list does not have opens an empty editor."""
    from unittest.mock import AsyncMock, patch

    from ui.api_client import APIError

    auth = await zz_company(client, session, "zzPH")
    base = "/settings/tax-compliance"
    replies = {
        "obligation": await ui(auth, "POST", base + "/obligation", data={"module": "no-such-module", "from": FROM}),
        "branch": await ui(auth, "POST", base + "/branches", data={"location_id": "", "reference": ""}),
        "credential": await ui(auth, "POST", base + "/credentials", data={"label": ""}),
        "record": await ui(auth, "POST", base + "/approval", data={"kind": "classification", "module_version": ""}),
        "outcome": await ui(auth, "POST", base + "/operations/op-none/outcome", data={"state": "accepted"}),
    }
    for name, r in replies.items():
        assert r.status_code in (400, 404, 409, 422), (name, r.status_code, r.text)
        assert r.headers["content-type"].startswith("text/plain") and r.text.strip(), (name, r.text)
    assert (await obligation(client, auth))["tax_compliance"].get("obligation") is None

    module = COUNTRY_MODULE["zzPH"]
    assert (await ui(auth, "POST", base + "/obligation", data={"module": module, "from": FROM})).status_code == 200
    with patch("ui.api_client.compliance_obligation", new=AsyncMock(side_effect=APIError(503, "Compliance store down"))):
        unread = await ui(auth, "GET", base + "/obligation/to/edit")
    assert 'class="cell-error"' in unread.text and "Compliance store down" in unread.text, unread.text
    refused = await ui(auth, "PATCH", base + "/obligation/from", data={"value": "not-a-date"})
    assert 'class="cell-error"' in refused.text and 'value="not-a-date"' in refused.text, refused.text
    assert (await obligation(client, auth))["tax_compliance"]["obligation"]["from"] == FROM
    stray = await ui(auth, "GET", base + "/branches/no-such-branch/pos/edit")
    assert stray.status_code == 200 and 'value=""' in stray.text and "cell-error" not in stray.text, stray.text


def test_tax_compliance_pages_without_a_session_go_to_sign_in():
    """Mounted where no sign-in guard runs first, each tax compliance page sends a signed-out
    request to sign in without reading the API, and a cell opened or saved says so in the cell."""
    from unittest.mock import patch

    from fasthtml.common import FastHTML
    from starlette.testclient import TestClient

    from celerp.compliance import APPROVAL_PATH, CREDENTIALS_PATH, OPERATIONS_PATH, SETTINGS_PATH
    from ui.routes.tax_compliance import setup_routes

    app = FastHTML()
    setup_routes(app)
    with patch("ui.api_client._local_client", side_effect=AssertionError("API called")), TestClient(app) as c:
        for path in (SETTINGS_PATH, CREDENTIALS_PATH, APPROVAL_PATH, OPERATIONS_PATH):
            r = c.get(path, follow_redirects=False)
            assert r.status_code == 302 and r.headers["location"] == "/login", (path, r.status_code, r.text)
        for method, path in (("GET", "/obligation/to/edit"), ("PATCH", "/obligation/to")):
            r = c.request(method, SETTINGS_PATH + path, data={"value": "2030-01-01"})
            assert "You were signed out" in r.text and "cell-error" in r.text, (path, r.text)
