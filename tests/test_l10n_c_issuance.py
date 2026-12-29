# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Governed issuance: the pre-issue guard, frozen legal facts, an issued document refusing
changes, the clearance branch through the scheduler (accepted, rejected, no answer, an outcome
recorded by an admin), the operations list and record chain, a governed void with and without
cancellation, a refusal reachable after clearance checked before it, and a gap-free series."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text

from l10n_b_support import patch_contact, ui, zz_company
from l10n_c_support import FROM, data_dir, first_location, governed, op_company  # noqa: F401 (fixture)
from l10n_compliance_support import MODULES, admit, zz_modules  # noqa: F401 (fixture)
from migration_support import maker, real_client, real_engine  # noqa: F401 (fixture)
from tax_money_support import code, codes, contact, doc, get, line, ok, patch_doc, pay, post, sale

ISSUED = "Issued under a tax authority obligation"
SENDING = "Sending to the tax authority; wait for its answer"
SENDING_PAGE = "Sending to the tax authority"
NOT_POSTED = "Accepted by the tax authority; not posted"
FINALIZE_AGAIN = "Fix it, then Finalize again"


@pytest.fixture(autouse=True)
def _authority():
    """The fixture authorities answer "accepted" unless a test scripts otherwise."""
    if str(MODULES) not in sys.path:
        sys.path.insert(0, str(MODULES))
    import celerp_l10n_zzes.compliance as zzes
    import celerp_l10n_zzph.compliance as zzph
    for module in (zzph, zzes):
        module.SCRIPT.clear()
        module.CALLS.clear()
    yield zzph
    for module in (zzph, zzes):
        module.SCRIPT.clear()


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _setup(client, session, country: str = "zzPH", **kwargs):
    auth = await zz_company(client, session, country)
    g = await governed(client, auth, country, **kwargs)
    return auth, g, await first_location(client, auth)


async def _draft(client, auth, loc: str, lines=None, doc_type: str = "invoice", **fields) -> str:
    if doc_type in ("bill", "debit_note"):
        return await doc(client, auth, doc_type, lines or [line(100.0)], from_location_id=loc, **fields)
    return await sale(client, auth, lines or [line(100.0)], doc_type, from_location_id=loc, **fields)


async def _issue(client, auth, doc_id: str) -> str:
    """Finalize a governed draft: the answer names the operation sending it."""
    r = await post(client, auth, f"/docs/{doc_id}/finalize")
    assert r.status_code == 200, r.text
    return r.json()["issuing"]


async def _run(minutes: float = 0, base: datetime | None = None) -> int:
    from celerp.compliance.scheduler import send_due
    return await send_due((base or _now()) + timedelta(minutes=minutes))


async def _issued(client, auth, loc: str, lines=None, **fields) -> str:
    """A governed invoice the authority accepted."""
    doc_id = await _draft(client, auth, loc, lines, **fields)
    await _issue(client, auth, doc_id)
    await _run()
    assert (await get(client, auth, doc_id))["status"] != "draft"
    return doc_id


async def _entries(session, auth, doc_id: str) -> int:
    from celerp.models.projections import Projection
    return await session.scalar(select(func.count()).select_from(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_id.like(f"je:auto:{doc_id}:%")))


async def _events(session, auth, entity_id: str, event_type: str | None = None) -> list:
    from celerp.models.ledger import LedgerEntry
    q = select(LedgerEntry).where(LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == entity_id)
    if event_type:
        q = q.where(LedgerEntry.event_type == event_type)
    return list((await session.execute(q.order_by(LedgerEntry.id))).scalars().all())


async def _op_state(session, op_id: str) -> str:
    from celerp.compliance import operations
    session.expire_all()
    return await operations.state(session, await op_company(session, op_id), op_id)


async def _ops(session, doc_id: str) -> list:
    from sqlalchemy import select

    from celerp.compliance import operations
    from celerp.models.projections import Projection
    session.expire_all()
    company_id = await session.scalar(select(Projection.company_id).where(Projection.entity_id == doc_id))
    return await operations.for_document(session, company_id, doc_id)


async def _lock(client, auth, day: str | None):
    r = await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": day})
    assert r.status_code == 200, r.text


def _refusal(r, reason: str) -> dict:
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["params"]["reason"] == reason, detail
    assert detail["params"]["next_step"], detail
    return detail


def _seq(number: str) -> int:
    return int(re.search(r"(\d+)\D*$", number).group(1))


def _successor(number: str) -> str:
    m = re.search(r"(\d+)(\D*)$", number)
    return number[:m.start(1)] + str(int(m.group(1)) + 1).zfill(len(m.group(1))) + m.group(2)


# -- The pre-issue guard ------------------------------------------------------------------------

async def _no_module(client, auth, session, monkeypatch, g, loc):
    from celerp.modules import loader
    monkeypatch.setattr(loader, "_loaded", [m for m in loader._loaded if m["name"] != g["module"]])


async def _permit_ended(client, auth, session, monkeypatch, g, loc):
    r = await client.patch(f"/compliance/branches/{g['branch_id']}", headers=auth["headers"], json={
        "permit": {"reference": "PTU-0001", "scope": "invoices", "from": FROM, "to": "2026-06-30"}})
    assert r.status_code == 200, r.text


async def _other_version(client, auth, session, monkeypatch, g, loc):
    from celerp.modules import loader
    manifest = next(m for m in loader._loaded if m["name"] == g["module"])
    monkeypatch.setitem(manifest, "version", "0.2.0")


async def _startup_mismatch(client, auth, session, monkeypatch, g, loc):
    from celerp.compliance import gate
    monkeypatch.setattr(gate, "STARTUP", ["invoice"])


async def _no_credential(client, auth, session, monkeypatch, g, loc):
    assert (await client.delete(f"/compliance/credentials/{g['handle']}", headers=auth["headers"])).status_code == 200


async def _locked(client, auth, session, monkeypatch, g, loc):
    await _lock(client, auth, "2026-10-31")


GUARD_CASES = {
    "obligation": _no_module,
    "permit": _permit_ended,
    "approved_version": _other_version,
    "startup_check": _startup_mismatch,
    "credential": _no_credential,
    "period_locked": _locked,
    # Set up in the test: a tax the draft holds on a line, its shipping or the document itself
    # moves to another rate.
    "snapshot": None,
    "snapshot_shipping": None,
    "snapshot_document": None,
    "authorization": None,
}
# Where each snapshot case holds the VAT code: on the line, the shipping or the document.
SNAPSHOT_HOLDERS = {"snapshot": "line", "snapshot_shipping": "shipping_taxes", "snapshot_document": "doc_taxes"}


@pytest.mark.parametrize("reason", list(GUARD_CASES))
async def test_pre_issue_guard_refusals(client, session, zz_modules, data_dir, monkeypatch, reason):
    """[S3] [V4] Each guard reason refuses 409 naming the reason and the next step; no number
    is claimed, no operation opens and no event is written. A period lock reachable after
    clearance is checked here, before it (BC6)."""
    auth, g, loc = await _setup(client, session, authorize=reason != "authorization")
    if holder := SNAPSHOT_HOLDERS.get(reason):
        c = await codes(client, auth, [code("VAT", 12.0, versions=[
            {"rate": 12.0, "valid_to": "2026-09-30"}, {"rate": 15.0, "valid_from": "2026-10-01"}])])
        doc_id = await _draft(client, auth, loc, [line(100.0, *([c["VAT"]["id"]] if holder == "line" else []))],
                              issue_date="2026-09-30", shipping=10.0, shipping_taxes=[])
        if holder != "line":
            assert (await patch_doc(client, auth, doc_id, holder, [{"code_id": c["VAT"]["id"]}])).status_code == 200
        assert (await patch_doc(client, auth, doc_id, "issue_date", "2026-10-01")).status_code == 200
    else:
        doc_id = await _draft(client, auth, loc)
        if GUARD_CASES[reason]:
            await GUARD_CASES[reason](client, auth, session, monkeypatch, g, loc)
    before = await get(client, auth, doc_id)
    events = len(await _events(session, auth, doc_id))

    r = await post(client, auth, f"/docs/{doc_id}/finalize")
    _refusal(r, "snapshot" if reason in SNAPSHOT_HOLDERS else reason)
    after = await get(client, auth, doc_id)
    assert after["status"] == "draft" and after["ref_id"] == before["ref_id"]
    assert not after.get("legal_facts")
    assert await _ops(session, doc_id) == []
    assert len(await _events(session, auth, doc_id)) == events


@pytest.mark.parametrize("key", ["wrong", "missing"])
async def test_issue_needs_the_credential_the_scheduler_can_read(client, session, zz_modules, data_dir, key):
    """A stored credential that cannot be decrypted (another key in the key file, or no key
    file) refuses the issue like a missing one, before a number or an operation is claimed:
    the scheduler could never send it. With the key back the document is issued."""
    from celerp.compliance.credentials import key_path, readable_handle

    auth, g, loc = await _setup(client, session)
    doc_id = await _draft(client, auth, loc)
    before, events, kept = await get(client, auth, doc_id), len(await _events(session, auth, doc_id)), key_path().read_bytes()
    if key == "wrong":
        key_path().write_bytes(bytes(b ^ 0xFF for b in kept))
    else:
        key_path().unlink()
    assert await readable_handle(session, auth["company_id"], "celerp_l10n_zzph") is None

    _refusal(await post(client, auth, f"/docs/{doc_id}/finalize"), "credential")
    after = await get(client, auth, doc_id)
    assert after["status"] == "draft" and after["ref_id"] == before["ref_id"] and not after.get("legal_facts")
    assert await _ops(session, doc_id) == [] and len(await _events(session, auth, doc_id)) == events

    key_path().write_bytes(kept)
    key_path().chmod(0o600)
    op = await _issue(client, auth, doc_id)
    assert await _run() == 1 and await _op_state(session, op) == "accepted"


async def test_snapshot_digest_covers_every_tax_list(client, session, zz_modules, data_dir):
    """[S3] The snapshot digest a governed issue freezes covers every tax list the document
    holds: drafts with the same lines but a tax on their shipping, on the document itself or on
    neither freeze three different digests."""
    auth, g, loc = await _setup(client, session)
    c = await codes(client, auth, [code("VAT", 12.0), code("Zero", 0.0, category="zero")])
    digests = set()
    for holder, name in ((None, None), ("shipping_taxes", "VAT"), ("doc_taxes", "Zero")):
        doc_id = await _draft(client, auth, loc, shipping=10.0, shipping_taxes=[])
        if holder:
            r = await patch_doc(client, auth, doc_id, holder, [{"code_id": c[name]["id"]}])
            assert r.status_code == 200, r.text
        await _issue(client, auth, doc_id)
        digests.add((await get(client, auth, doc_id))["legal_facts"]["snapshot_digest"])
    assert len(digests) == 3, digests


async def test_startup_check_next_step_links_settings(client, session, zz_modules, data_dir, monkeypatch):
    """[S1] The start-up check refusal sends the user to Settings > Tax compliance."""
    from celerp.compliance import gate
    auth, g, loc = await _setup(client, session)
    monkeypatch.setattr(gate, "STARTUP", ["invoice"])
    detail = _refusal(await post(client, auth, f"/docs/{await _draft(client, auth, loc)}/finalize"), "startup_check")
    assert "/settings/tax-compliance" in detail["params"]["next_step"]


async def test_location_without_branch_refused(client, session, zz_modules, data_dir):
    """[BC7] With branch series set, a governed draft from a location holding no branch is
    refused at issue with a message naming the location."""
    auth, g, loc = await _setup(client, session)
    r = await client.patch("/docs/sequences/invoice", headers=auth["headers"],
                           json={"branch_series": {g["branch_id"]: "{PREFIX}-B1-{####}"}})
    assert r.status_code == 200, r.text
    other = ok(await client.post("/companies/me/locations", headers=auth["headers"],
                                 json={"name": "Harbour depot", "type": "warehouse"}))["id"]
    doc_id = await _draft(client, auth, other)
    detail = _refusal(await post(client, auth, f"/docs/{doc_id}/finalize"), "branch_missing")
    assert "Harbour depot" in detail["message"]
    assert await _ops(session, doc_id) == []


async def test_credit_note_currency_refused_before_clearance(client, session, zz_modules, data_dir, _authority):
    """[BC6] A governed credit note whose rate differs from its invoice's is refused by the
    guard before anything goes to the authority."""
    auth, g, loc = await _setup(client, session)
    inv = await _issued(client, auth, loc)
    cn = await _draft(client, auth, loc, doc_type="credit_note", original_doc_id=inv)
    for field, value in (("currency", "EUR"), ("conversion_rate", 1.5)):
        assert (await patch_doc(client, auth, cn, field, value)).status_code == 200
    calls = len(_authority.CALLS)
    _refusal(await post(client, auth, f"/docs/{cn}/finalize"), "credit_note_currency")
    assert await _ops(session, cn) == [] and len(_authority.CALLS) == calls


# -- Frozen legal facts ---------------------------------------------------------------------------

RULES = [{"version": "1", "schema_version": "1", "effective": "2026-01-01", "summary": "First rules"},
         {"version": "2", "schema_version": "2", "effective": "2026-09-15", "summary": "Second rules"}]


async def test_governed_issue_freezes_legal_facts(client, session, zz_modules, data_dir, monkeypatch):
    """[S3] legal_facts holds identities, addresses, subdivision, language, snapshot digest,
    fields, branch, permit, module and module version; of two rule entries, a document issued
    between them records the earlier pair and a filed return the pair in force at its period
    end; a later contact, company or module change leaves them as frozen."""
    from celerp.modules import loader
    auth, g, loc = await _setup(client, session)
    manifest = next(m for m in loader._loaded if m["name"] == g["module"])
    monkeypatch.setitem(manifest, "rule_changes", RULES)
    buyer = await contact(client, auth, "Buyer One", "customer", tax_ids=[{"scheme": "ph-tin", "number": "123456789"}])
    doc_id = await _draft(client, auth, loc, contact_id=buyer, issue_date="2026-09-10")
    op = await _issue(client, auth, doc_id)

    sending = await get(client, auth, doc_id)
    facts = sending["legal_facts"]
    assert sending["status"] == "draft" and facts["issuing"] == op
    for key in ("issuer", "buyer", "addresses", "subdivision", "language", "snapshot_digest", "fields",
                "branch", "permit", "module", "module_version", "rule_version", "number"):
        assert key in facts, key
    assert facts["buyer"]["name"] == "Buyer One" and facts["branch"]["branch_id"] == g["branch_id"]
    assert facts["permit"]["reference"] == "PTU-0001" and facts["module"] == g["module"]
    assert facts["rule_version"] == {"version": "1", "schema_version": "1"}

    await _run()
    issued = await get(client, auth, doc_id)
    assert issued["ref_id"] == facts["number"] and issued["legal_facts"]["authority"]["control_number"]
    frozen = {k: v for k, v in issued["legal_facts"].items() if k != "authority"}
    assert frozen == {k: v for k, v in facts.items() if k != "issuing"}

    per = "2026-Q3"
    prepared = ok(await post(client, auth, f"/tax-returns/2550Q/{per}/prepare"))
    ok(await post(client, auth, f"/tax-returns/2550Q/{per}/file", {"idempotency_key": uuid.uuid4().hex, "digest": prepared["digest"]}))
    from celerp.models.ledger import LedgerEntry
    filed = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.event_type == "tax_return.filed"))).scalars().one()
    assert filed.data["rule_version"] == {"version": "2", "schema_version": "2"}

    assert (await patch_contact(client, auth, buyer, {"name": {"new": "Buyer Renamed"}})).status_code == 200
    monkeypatch.setitem(manifest, "version", "0.1.1")
    later = await get(client, auth, doc_id)
    assert {k: v for k, v in later["legal_facts"].items() if k != "authority"} == frozen


# -- An issued document refuses changes -----------------------------------------------------------

async def test_issued_governed_document_refuses_changes(client, session, zz_modules, data_dir):
    """[S3] [V4] Patch, revert, renumber, reprice and tax rate on an issued governed document
    refuse 409 "Issued under a tax authority obligation"; payment, send and a note pass; an
    issued governed type in an import file is held as a draft under its own number and date."""
    auth, g, loc = await _setup(client, session)
    doc_id = await _issued(client, auth, loc)
    number = (await get(client, auth, doc_id))["ref_id"]
    key = lambda: uuid.uuid4().hex  # noqa: E731
    refused = [
        await patch_doc(client, auth, doc_id, "notes", "changed"),
        await post(client, auth, f"/docs/{doc_id}/revert-to-draft", {"idempotency_key": key()}),
        await post(client, auth, f"/docs/{doc_id}/renumber", {"ref_id": "OTHER-1"}),
        await post(client, auth, f"/docs/{doc_id}/reprice", {"price_list": "Retail", "expected_version": 1}),
        await post(client, auth, f"/docs/{doc_id}/tax-rate", {"tax_rate": 5, "dry_run": True}),
    ]
    for r in refused:
        assert r.status_code == 409 and ISSUED in r.text, r.text
    assert (await get(client, auth, doc_id))["ref_id"] == number

    assert (await pay(client, auth, doc_id, 10.0)).status_code == 200
    sent = await post(client, auth, f"/docs/{doc_id}/send", {"sent_via": "manual", "idempotency_key": key()})
    assert sent.status_code == 200, sent.text
    note = await post(client, auth, f"/docs/{doc_id}/notes", {"note": "Called the buyer", "idempotency_key": key()})
    assert note.status_code == 200, note.text

    held_id = f"doc:IMP-{key()[:8]}"
    imported = await client.post("/docs/import", headers=auth["headers"], json={
        "entity_id": held_id, "event_type": "doc.created", "source": "csv", "idempotency_key": key(),
        "data": {"doc_type": "invoice", "status": "final", "ref_id": "INV-IMP-1", "issue_date": "2026-10-01",
                 "line_items": [{"description": "S", "quantity": 1, "unit_price": 100.0}]}})
    assert imported.status_code == 200, imported.text
    held = await get(client, auth, held_id)
    assert (held["status"], held["ref_id"], held["issue_date"], held["issued_in"]) == (
        "draft", "INV-IMP-1", "2026-10-01", "import"), held
    assert not held.get("legal_facts")


def test_check_issue_writers_closed(tmp_path):
    """(C) The callers of finalize_document are exactly the closed list of issue writers; a new
    caller fails the check."""
    import importlib.util
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("check_issue_writers_closed", root / "scripts" / "check_issue_writers_closed.py")
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)
    assert {path for path, _fn in check.callers(root)} == {
        "default_modules/celerp-docs/celerp_docs/routes.py",
        "default_modules/celerp-docs/celerp_docs/doc_service.py",
        "default_modules/celerp-subscriptions/celerp_subscriptions/billing.py",
        "celerp/services/peer_documents.py",
        "default_modules/celerp-fixed-assets/celerp_fixed_assets/demo.py",
    }
    assert set(check.callers(root)) == set(check.WRITERS)
    assert check.main([str(root)]) == 0

    planted = tmp_path / "default_modules" / "celerp-extra" / "celerp_extra"
    planted.mkdir(parents=True)
    (planted / "issue.py").write_text(
        "from celerp_docs.routes import finalize_document\n\n\nasync def issue(s, c, e, u):\n"
        "    return await finalize_document(s, c, e, u)\n")
    assert check.main([str(tmp_path)]) == 1


# -- The clearance branch ---------------------------------------------------------------------------

async def test_clearance_accepted_posts_once(client, session, zz_modules, data_dir, _authority):
    """[S3] [X3] zzPH: pending, sent, accepted; the authority ids stored; one journal entry; a
    repeated outcome posts nothing more."""
    from celerp.compliance import operations
    auth, g, loc = await _setup(client, session)
    doc_id = await _draft(client, auth, loc)
    op = await _issue(client, auth, doc_id)
    assert await _op_state(session, op) == "pending" and await _entries(session, auth, doc_id) == 0
    page = await ui(auth, "GET", f"/docs/{doc_id}")
    assert SENDING_PAGE in page.text

    await _run()
    assert [r.state for r in await operations.history(session, await op_company(session, op), op)] == ["pending", "sent", "accepted"]
    issued = await get(client, auth, doc_id)
    assert issued["legal_facts"]["authority"]["control_number"] == f"ZZ-{issued['ref_id']}"
    assert "issuing" not in issued["legal_facts"] and issued["status"] != "draft"
    assert await _entries(session, auth, doc_id) == 1
    page = await ui(auth, "GET", f"/docs/{doc_id}")
    assert f"ZZ-{issued['ref_id']}" in page.text

    calls = len(_authority.CALLS)
    from celerp_docs.statutory import apply_outcome
    await apply_outcome(op, await op_company(session, op))
    await _run(10)
    assert await _entries(session, auth, doc_id) == 1 and len(_authority.CALLS) == calls


async def test_module_off_while_pending_keeps_it_pending_then_sends(client, session, zz_modules, data_dir,
                                                                      _authority, caplog):
    """[F7] The company turns its compliance module off while an issue waits: a run records
    nothing as sent and calls nothing, and the operations list says why it waits; once the module
    is on again the next run sends it and the authority answers."""
    from celerp.compliance import operations
    from celerp.modules.registry import disable_for_company
    from celerp.services.company_lock import locked_company
    auth, g, loc = await _setup(client, session)
    doc_id = await _draft(client, auth, loc)
    op = await _issue(client, auth, doc_id)
    company = await locked_company(session, uuid.UUID(str(auth["company_id"])))
    before = dict(company.settings or {})
    company.settings = disable_for_company(before, g["module"])
    await session.commit()

    with caplog.at_level(logging.ERROR, logger="celerp.compliance.scheduler"):
        assert await _run() == 0
    assert [r.state for r in await operations.history(session, await op_company(session, op), op)] == ["pending"] and _authority.CALLS == []
    assert not [r for r in caplog.records if r.name == "celerp.compliance.scheduler"], caplog.text  # a wait, not a failure
    (row,) = ok(await client.get("/compliance/operations", headers=auth["headers"]))
    assert row["state"] == "pending" and row["waiting"] == "module_off"
    page = await ui(auth, "GET", "/settings/tax-compliance/operations")
    assert "is off" in page.text

    company = await locked_company(session, uuid.UUID(str(auth["company_id"])))
    company.settings = before
    await session.commit()
    assert await _run() == 1
    session.expire_all()
    assert [r.state for r in await operations.history(session, await op_company(session, op), op)] == ["pending", "sent", "accepted"]
    assert [c[0] for c in _authority.CALLS] == ["send"]
    (row,) = ok(await client.get("/compliance/operations", headers=auth["headers"]))
    assert row["waiting"] is None


async def test_clearance_rejected_back_to_draft(client, session, zz_modules, data_dir, _authority):
    """[X4] A rejection records the number void, clears legal_facts, shows the message on the
    draft and is never resubmitted; nothing is booked; while sending, payment, send, delete and
    bulk delete refuse 409."""
    auth, g, loc = await _setup(client, session)
    doc_id = await _draft(client, auth, loc)
    op = await _issue(client, auth, doc_id)
    number = (await get(client, auth, doc_id))["legal_facts"]["number"]
    key = uuid.uuid4().hex
    for r in (await pay(client, auth, doc_id, 10.0),
              await post(client, auth, f"/docs/{doc_id}/send", {"sent_via": "manual", "idempotency_key": key}),
              await client.delete(f"/docs/{doc_id}", headers=auth["headers"]),
              await client.delete("/docs/bulk-draft", headers=auth["headers"], params={"doc_ids": doc_id})):
        assert r.status_code == 409 and SENDING in r.text, r.text

    _authority.SCRIPT["send"] = "rejected"
    await _run()
    assert await _op_state(session, op) == "rejected"
    draft = await get(client, auth, doc_id)
    assert draft["status"] == "draft" and not draft.get("legal_facts")
    assert number in (draft.get("void_numbers") or [])
    page = await ui(auth, "GET", f"/docs/{doc_id}")
    assert "Buyer TIN not registered" in page.text
    assert await _entries(session, auth, doc_id) == 0
    calls = len(_authority.CALLS)
    for minutes in (2, 10, 60, 600):
        await _run(minutes)
    assert len(_authority.CALLS) == calls


async def test_an_operation_opened_before_a_module_update_is_answered_by_the_updated_handler(
        client, session, zz_modules, data_dir, _authority, monkeypatch):
    """An invoice sent under one module version whose answer comes after the module was updated:
    the updated transport is asked with the submission frozen when the operation opened and the
    version that opened it, its answer issues the invoice once, and every row of the operation
    keeps the version it was opened under."""
    import copy

    from celerp.compliance import operations
    from celerp.modules import loader

    auth, g, loc = await _setup(client, session)
    doc_id = await _draft(client, auth, loc)
    op = await _issue(client, auth, doc_id)
    asked: dict[str, dict] = {}

    def lost(operation, handle):
        asked["send"] = copy.deepcopy(operation)
        raise TimeoutError("the authority did not answer")

    monkeypatch.setattr(_authority.Clearance, "send", staticmethod(lost))
    t0 = _now()
    assert await _run(0, t0) == 1
    assert (await get(client, auth, doc_id))["status"] == "draft"

    def updated(operation, handle):
        asked["query"] = copy.deepcopy(operation)
        return {"state": "accepted", "authority_ids": {"control_number": "V2-" + operation["number"]}, "message": ""}

    manifest = next(m for m in loader._loaded if m["name"] == g["module"])
    monkeypatch.setitem(manifest, "version", "0.2.0")
    monkeypatch.setattr(_authority.Clearance, "query", staticmethod(updated))
    assert await _run(operations.RETRY_MINUTES[0], t0) == 1

    assert asked["query"] == asked["send"] and asked["query"]["module_version"] == "0.1.0"
    assert asked["query"]["document"]["contents"]["line_items"]
    issued = await get(client, auth, doc_id)
    assert issued["status"] != "draft"
    assert issued["legal_facts"]["authority"]["control_number"] == "V2-" + asked["send"]["number"]
    rows = await operations.history(session, auth["company_id"], op)
    assert [(row.state, row.module_version) for row in rows] == [
        ("pending", "0.1.0"), ("sent", "0.1.0"), ("sent", "0.1.0"), ("accepted", "0.1.0")]
    assert await _run(operations.RETRY_MINUTES[1], t0) == 0 and await _entries(session, auth, doc_id) == 1


async def test_clearance_unknown_queries_first(client, session, zz_modules, data_dir, _authority):
    """[X3] [X9] [V11] Every V11 case raises in its slot call; a timeout leaves the operation
    sent and it is queried, never resent, at 1, 5, 30, 120 and 360 minutes after the first send;
    24 hours on it is outcome_unknown; a sent row found after a restart is queried; two loops
    send one operation once."""
    from celerp.compliance import operations
    from celerp.compliance.answers import InvalidAnswer, validate_answer
    ids = {"control_number": "ZZ-1"}
    for value, method in (
        ({"state": "cancelled", "authority_ids": ids, "message": ""}, "send"),
        ({"state": "voided", "authority_ids": ids, "message": ""}, "send"),
        ({"state": "accepted", "authority_ids": ids, "message": ""}, "cancel"),
        ({"state": "accepted", "authority_ids": {}, "message": ""}, "send"),
        ({"state": "accepted", "authority_ids": {"x": "y" * 101}, "message": ""}, "send"),
        ({"state": "rejected", "authority_ids": {}, "message": 7}, "send"),
        ({"state": "rejected", "authority_ids": {}, "message": "m" * (64 * 1024 + 1)}, "send"),
        ("accepted", "send"),
    ):
        with pytest.raises(InvalidAnswer):
            validate_answer("authority_transport", value, method)

    auth, g, loc = await _setup(client, session)
    doc_id = await _draft(client, auth, loc)
    op = await _issue(client, auth, doc_id)
    _authority.SCRIPT.update({"send": "timeout", "query": "timeout"})
    t0 = _now()
    await _run(0, t0)
    assert [c[0] for c in _authority.CALLS] == ["send"] and await _op_state(session, op) == "sent"
    await _run(0.5, t0)
    assert len(_authority.CALLS) == 1
    for n, minutes in enumerate(operations.RETRY_MINUTES, start=2):
        await _run(minutes, t0)
        assert len(_authority.CALLS) == n and _authority.CALLS[-1][0] == "query"
        assert {c[2] for c in _authority.CALLS} == {_authority.CALLS[0][2]}
    await _run(24 * 60 + 1, t0)
    assert await _op_state(session, op) == "outcome_unknown"
    page = await ui(auth, "GET", f"/docs/{doc_id}")
    assert "No answer from the tax authority yet" in page.text
    page = await ui(auth, "GET", "/settings/tax-compliance/operations?state=outcome_unknown")
    assert page.status_code == 200 and "Record authority outcome" in page.text, page.text[-500:]

    # An answer the call does not allow raises in the slot call: the operation stays sent.
    second = await _draft(client, auth, loc)
    op2 = await _issue(client, auth, second)
    _authority.SCRIPT.update({"send": "cancelled", "query": "accepted"})
    await _run()
    assert await _op_state(session, op2) == "sent"
    await _run(2)
    assert await _op_state(session, op2) == "accepted" and _authority.CALLS[-1][:2] == ("query", op2)

    # A sent row found after a restart is queried, not sent again.
    third = await _draft(client, auth, loc)
    op3 = await _issue(client, auth, third)
    rows_before = len(await operations.history(session, await op_company(session, op3), op3))
    with pytest.raises(ValueError, match="Unknown statutory operation state"):
        await operations.append_state(session, await op_company(session, op3), op3, "sendt")
    assert len(await operations.history(session, await op_company(session, op3), op3)) == rows_before
    await operations.append_state(session, await op_company(session, op3), op3, "sent")
    await session.commit()
    _authority.CALLS.clear()
    await _run(2)
    assert [c[0] for c in _authority.CALLS] == ["query"] and await _op_state(session, op3) == "accepted"

    # Two loops at once send one operation once.
    fourth = await _draft(client, auth, loc)
    op4 = await _issue(client, auth, fourth)
    _authority.CALLS.clear()
    await asyncio.gather(_run(), _run())
    assert [c[:2] for c in _authority.CALLS] == [("send", op4)]


async def _unknown(client, auth, session, loc, zzph) -> tuple[str, str, datetime]:
    doc_id = await _draft(client, auth, loc)
    op = await _issue(client, auth, doc_id)
    zzph.SCRIPT.update({"send": "timeout", "query": "timeout"})
    t0 = _now()
    await _run(0, t0)
    return doc_id, op, t0


async def test_record_authority_outcome(client, session, zz_modules, data_dir, monkeypatch, _authority):
    """[S5] [V9] [X14] After 24 hours unknown an admin records accepted or rejected with a
    reference; each V9 case is refused; a failing statutory_outcome hook is refused as 503 and
    records nothing; a second outcome after a final state is 409 (BC4); queries stop."""
    auth, g, loc = await _setup(client, session)
    doc_id, op, t0 = await _unknown(client, auth, session, loc, _authority)
    path = f"/compliance/operations/{op}/outcome"
    early = await post(client, auth, path, {"state": "accepted", "reference": "BIR-REF-9"})
    assert early.status_code == 409, early.text
    await _run(24 * 60 + 1, t0)
    assert await _op_state(session, op) == "outcome_unknown"

    for body, field in (({"state": "voided", "reference": "R"}, "state"),
                        ({"state": "accepted", "reference": ""}, "reference"),
                        ({"state": "accepted", "reference": "​ ﻿ "}, "reference"),
                        ({"state": "accepted", "reference": "R" * 101}, "reference"),
                        ({"reference": "R"}, "state")):
        r = await post(client, auth, path, body)
        assert r.status_code == 422 and r.json()["detail"]["params"]["field"] == field, r.text
    other = await zz_company(client, session, "zzPH")
    assert (await post(client, other, path, {"state": "accepted", "reference": "R"})).status_code == 404

    import celerp_docs.statutory as statutory
    with monkeypatch.context() as m:
        m.setattr(statutory, "apply_outcome", _raises)
        failed = await post(client, auth, path, {"state": "accepted", "reference": "BIR-REF-9"})
    assert failed.status_code == 503 and failed.json()["detail"]["message_key"] == "compliance.outcome_failed", failed.text
    assert await _op_state(session, op) == "outcome_unknown"

    ok(await post(client, auth, path, {"state": "accepted", "reference": "BIR-REF-9"}))
    assert await _op_state(session, op) == "accepted"
    issued = await get(client, auth, doc_id)
    assert issued["status"] != "draft" and await _entries(session, auth, doc_id) == 1
    again = await post(client, auth, path, {"state": "rejected", "reference": "BIR-REF-10"})
    assert again.status_code == 409, again.text
    calls = len(_authority.CALLS)
    await _run(26 * 60, t0)
    assert len(_authority.CALLS) == calls and await _op_state(session, op) == "accepted"

    # A rejection recorded on the Operations page returns the second document to draft, its number void.
    doc2, op2, t2 = await _unknown(client, auth, session, loc, _authority)
    await _run(24 * 60 + 1, t2)
    assert await _op_state(session, op2) == "outcome_unknown"
    recorded = await ui(auth, "POST", f"/settings/tax-compliance/operations/{op2}/outcome",
                        data={"state": "rejected", "reference": "BIR-REF-11"})
    assert recorded.status_code == 204 and recorded.headers["HX-Trigger"] == "compliance-outcome-recorded", recorded.text
    assert await _op_state(session, op2) == "rejected"
    assert (await get(client, auth, doc2))["status"] == "draft" and await _entries(session, auth, doc2) == 0


async def test_operations_list_and_chain(client, session, zz_modules, data_dir, _authority):
    """[S5] [V9] Newest first; state, from and to filter in the URL; chain_breaks finds a planted
    broken link at its place in its series, none on an intact chain, and starts each series over."""
    from celerp.compliance import operations
    auth, g, loc = await _setup(client, session)
    empty = await ui(auth, "GET", "/settings/tax-compliance/operations")
    assert empty.status_code == 200 and "No statutory operations yet" in empty.text
    first = await _issued(client, auth, loc)
    _authority.SCRIPT["send"] = "rejected"
    second = await _draft(client, auth, loc)
    await _issue(client, auth, second)
    await _run()

    rows = ok(await client.get("/compliance/operations", headers=auth["headers"]))
    assert [r["document_id"] for r in rows] == [second, first]
    rejected = ok(await client.get("/compliance/operations", headers=auth["headers"], params={"state": "rejected"}))
    assert [r["document_id"] for r in rejected] == [second]
    today = _now().date().isoformat()
    assert ok(await client.get("/compliance/operations", headers=auth["headers"], params={"to": "2026-01-01"})) == []
    tomorrow = (_now().date() + timedelta(days=1)).isoformat()
    assert ok(await client.get("/compliance/operations", headers=auth["headers"], params={"from": tomorrow})) == []
    assert len(ok(await client.get("/compliance/operations", headers=auth["headers"],
                                   params={"from": today, "to": today}))) == 2
    for bad in ({"state": "nonsense"}, {"from": "not-a-date"}):
        r = await client.get("/compliance/operations", headers=auth["headers"], params=bad)
        assert r.status_code == 422, r.text
    page = await ui(auth, "GET", "/settings/tax-compliance/operations?state=rejected")
    assert "state=rejected" in page.text and "Buyer TIN not registered" in page.text

    planted = (await _ops(session, first))[0]
    await operations.open_operation(session, auth["company_id"], document_id="doc-other-series", kind="invoice",
                                    series=planted.series + "-B", number="B-0001", module=planted.module,
                                    module_version=planted.module_version, actor="test", submission={})
    await session.commit()
    assert await operations.chain_breaks(session, auth["company_id"]) == []
    await session.execute(text("UPDATE statutory_operations SET record_hash = :h WHERE operation_id = :o AND seq = 1"),
                          {"h": "0" * 64, "o": planted.operation_id})
    await session.commit()
    assert await operations.chain_breaks(session, auth["company_id"]) == [
        {"series": planted.series, "seq": 2, "operation_id": rows[0]["operation_id"]}]
    broken = await ui(auth, "GET", "/settings/tax-compliance/operations")
    assert f"The record chain is broken at {planted.series} #2." in broken.text, broken.text


# -- Governed void -------------------------------------------------------------------------------------

class NoCancel:
    """An invoice and void transport that declares no cancellation call."""

    @staticmethod
    def send(operation: dict, handle: str) -> dict:
        return {"state": "accepted", "authority_ids": {"control_number": f"ZZ-{operation['number']}"}, "message": ""}

    query = send


async def test_governed_void_with_cancel(client, session, zz_modules, data_dir, _authority):
    """[S4] [V4] [X15] With cancel: cancel_pending, issued until cancelled, then doc.voided with
    statutory_operation_id and the reversal, once, when the cancel call times out and the query
    answers cancelled; a void beside cancel_pending 409; unvoid refused;
    a refused cancel leaves it issued with the message shown; the number is kept."""
    auth, g, loc = await _setup(client, session)
    doc_id = await _issued(client, auth, loc)
    number = (await get(client, auth, doc_id))["ref_id"]
    _authority.SCRIPT["cancel"] = "timeout"
    r = await post(client, auth, f"/docs/{doc_id}/void", {"reason": "Wrong buyer", "idempotency_key": uuid.uuid4().hex})
    assert r.status_code == 200, r.text
    op = r.json()["cancelling"]
    assert await _op_state(session, op) == "cancel_pending"
    assert (await get(client, auth, doc_id))["status"] not in ("draft", "void")
    again = await post(client, auth, f"/docs/{doc_id}/void", {"idempotency_key": uuid.uuid4().hex})
    assert again.status_code == 409 and "Cancellation already sent" in again.text

    # The cancellation call gets no answer; the scheduler's later query learns it was cancelled.
    await _run()
    assert await _op_state(session, op) == "sent" and _authority.CALLS[-1][:2] == ("cancel", op)
    _authority.SCRIPT["query"] = "cancelled"
    await _run(2)
    assert await _op_state(session, op) == "cancelled" and _authority.CALLS[-1][:2] == ("query", op)
    calls = len(_authority.CALLS)
    assert await _run(10) == 0 and len(_authority.CALLS) == calls
    voided = await get(client, auth, doc_id)
    assert voided["status"] == "void" and voided["ref_id"] == number
    [event] = await _events(session, auth, doc_id, "doc.voided")
    assert event.data["statutory_operation_id"] == op
    from celerp.models.projections import Projection
    session.expire_all()
    entries = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_id.like(f"je:auto:{doc_id}:%")))).scalars().all()
    assert entries and {e.state.get("status") for e in entries} == {"void"}, [e.state for e in entries]
    unvoid = await post(client, auth, f"/docs/{doc_id}/unvoid", {"idempotency_key": uuid.uuid4().hex})
    assert unvoid.status_code == 409 and ISSUED in unvoid.text

    refused = await _issued(client, auth, loc)
    _authority.SCRIPT.update({"cancel": "refused", "query": "refused"})
    op2 = ok(await post(client, auth, f"/docs/{refused}/void", {"idempotency_key": uuid.uuid4().hex}))["cancelling"]
    await _run()
    assert await _op_state(session, op2) == "rejected"
    assert (await get(client, auth, refused))["status"] not in ("draft", "void")
    page = await ui(auth, "GET", f"/docs/{refused}")
    assert "The tax authority refused the cancellation" in page.text


async def test_governed_void_without_cancel(client, session, monkeypatch, data_dir):
    """[S4] A module with no cancellation call voids a governed document at once, keeping its number."""
    for _ in admit(monkeypatch, "celerp_l10n_zzph", handlers={
            ("authority_transport", "invoice"): "test_l10n_c_issuance:NoCancel",
            ("authority_transport", "void"): "test_l10n_c_issuance:NoCancel"}):
        auth, g, loc = await _setup(client, session)
        doc_id = await _issued(client, auth, loc)
        number = (await get(client, auth, doc_id))["ref_id"]
        ok(await post(client, auth, f"/docs/{doc_id}/void", {"idempotency_key": uuid.uuid4().hex}))
        [void_op] = [o for o in await _ops(session, doc_id) if o.kind == "void"][:1]
        assert await _op_state(session, void_op.operation_id) == "voided"
        voided = await get(client, auth, doc_id)
        assert voided["status"] == "void" and voided["ref_id"] == number


# -- Two country modules on one install ---------------------------------------------------------------

class EsClearance:
    """zzES's own invoice clearance: it keeps the operations it was sent and answers under its own name."""
    CALLS: list[str] = []

    @classmethod
    def send(cls, operation: dict, handle: str) -> dict:
        cls.CALLS.append(operation["operation_id"])
        return {"state": "accepted", "authority_ids": {"control_number": f"ES-{operation['number']}"}, "message": ""}

    query = send


def _two_invoice_transports(monkeypatch):
    """zzES and zzPH admitted, each with an ``invoice`` transport of its own; zzES's is registered first."""
    from celerp.modules import slots
    from celerp.modules.loader import _runtime_keys
    EsClearance.CALLS.clear()
    slots.register("tax_compliance", {"kind": "authority_transport", "key": "invoice",
                                      "handler": "test_l10n_c_issuance:EsClearance",
                                      **_runtime_keys("celerp_l10n_zzes", False)})
    return admit(monkeypatch, "celerp_l10n_zzes", "celerp_l10n_zzph")


async def test_two_country_modules_each_send_their_own_companys_invoice(client, session, monkeypatch, data_dir,
                                                                        _authority):
    """Two country modules that both clear invoices serve two companies on one install: each
    company's invoice waits for and is answered by its own module's authority, and a void is
    cancelled only where the company's own module has a cancellation call."""
    from celerp.compliance import operations
    for _ in _two_invoice_transports(monkeypatch):
        ph, _g, ph_loc = await _setup(client, session)
        es, _g, es_loc = await _setup(client, session, "zzES")
        ph_doc, es_doc = await _draft(client, ph, ph_loc), await _draft(client, es, es_loc)
        ph_op, es_op = await _issue(client, ph, ph_doc), await _issue(client, es, es_doc)
        assert await _entries(session, ph, ph_doc) == 0 and await _entries(session, es, es_doc) == 0
        for auth in (ph, es):
            (row,) = ok(await client.get("/compliance/operations", headers=auth["headers"]))
            assert row["state"] == "pending" and row["waiting"] is None

        assert await _run() == 2
        assert [c[:2] for c in _authority.CALLS] == [("send", ph_op)] and EsClearance.CALLS == [es_op]
        ph_issued, es_issued = await get(client, ph, ph_doc), await get(client, es, es_doc)
        assert ph_issued["legal_facts"]["authority"]["control_number"] == f"ZZ-{ph_issued['ref_id']}"
        assert es_issued["legal_facts"]["authority"]["control_number"] == f"ES-{es_issued['ref_id']}"

        # zzES has no void transport: its company's void is settled at once and zzPH's authority hears nothing.
        ok(await post(client, es, f"/docs/{es_doc}/void", {"idempotency_key": uuid.uuid4().hex}))
        session.expire_all()  # both companies number their first invoice alike, so read through the company
        issue_op, void_op = await operations.for_document(session, uuid.UUID(str(es["company_id"])), es_doc)
        assert (issue_op.operation_id, void_op.kind) == (es_op, "void")
        assert await _op_state(session, void_op.operation_id) == "voided"
        assert await _run(10) == 0 and [c[0] for c in _authority.CALLS] == ["send"]
        assert (await get(client, es, es_doc))["status"] == "void"


async def test_a_declared_transport_that_cannot_load_refuses_the_issue(client, session, monkeypatch, data_dir):
    """A module that declares an invoice transport whose handler cannot be loaded never issues
    locally: the issue is refused naming the module, with no operation and no number. A return
    whose module's return transport cannot be loaded is refused the same way and stays unfiled."""
    for _ in admit(monkeypatch, "celerp_l10n_zzph", handlers={
            ("authority_transport", "invoice"): "test_l10n_c_issuance:NoSuchTransport"}):
        auth, g, loc = await _setup(client, session)
        doc_id = await _draft(client, auth, loc)
        detail = _refusal(await post(client, auth, f"/docs/{doc_id}/finalize"), "transport")
        assert detail["message_key"] == "compliance.issue_transport" and "celerp_l10n_zzph" in detail["message"]
        assert await _ops(session, doc_id) == [] and (await get(client, auth, doc_id))["status"] == "draft"
    for _ in admit(monkeypatch, "celerp_l10n_zzes", handlers={
            ("authority_transport", "return"): "test_l10n_c_issuance:NoSuchTransport"}):
        auth, g, loc = await _setup(client, session, "zzES")
        prepared = ok(await post(client, auth, "/tax-returns/303/2026-3T/prepare"))
        r = await post(client, auth, "/tax-returns/303/2026-3T/file",
                       {"idempotency_key": uuid.uuid4().hex, "digest": prepared["digest"]})
        assert r.status_code == 409, r.text
        detail = r.json()["detail"]
        assert detail["message_key"] == "compliance.issue_transport" and "celerp_l10n_zzes" in detail["message"]
        assert ok(await client.get("/tax-returns/303/2026-3T", headers=auth["headers"]))["status"] != "filed"


# -- Record chain and checks a module answers ---------------------------------------------------------

class RaisingChain:
    @staticmethod
    def hash_input(record: dict) -> bytes:
        raise RuntimeError("cannot hash")

    @staticmethod
    def sign(record_hash: bytes, handle: str) -> bytes:
        return b"x"


class RaisingSign:
    @staticmethod
    def hash_input(record: dict) -> bytes:
        return b"record"

    @staticmethod
    def sign(record_hash: bytes, handle: str) -> bytes:
        raise RuntimeError("cannot sign")


class TextHash:
    @staticmethod
    def hash_input(record: dict) -> str:
        return "not bytes"

    @staticmethod
    def sign(record_hash: bytes, handle: str) -> bytes:
        return b"x"


async def test_record_chain_hash_and_sign(client, session, zz_modules, data_dir):
    """[X12] [X13] [V11] zzES: each record hashes the previous one and is signed through the
    handle; issue completes at once with no invoice transport."""
    auth, g, loc = await _setup(client, session, "zzES", secret=b"es-signing-key")
    first = await _draft(client, auth, loc)
    second = await _draft(client, auth, loc)
    for doc_id in (first, second):
        r = await post(client, auth, f"/docs/{doc_id}/finalize")
        assert r.status_code == 200 and "issuing" not in r.json(), r.text
        assert (await get(client, auth, doc_id))["status"] != "draft"
    chain = []
    for doc_id in (first, second):
        row = (await _ops(session, doc_id))[0]
        chain.append((row.prev_hash, row.record_hash, row.signature))
    (_, a_hash, _), (b_prev, b_hash, _) = chain
    assert b_prev == a_hash and a_hash != b_hash
    for _prev, record_hash, signature in chain:
        assert len(record_hash) == 64
        assert signature == hmac.new(b"es-signing-key", bytes.fromhex(record_hash), hashlib.sha256).hexdigest()


@pytest.mark.parametrize("handler", ["RaisingChain", "RaisingSign", "TextHash"])
async def test_record_chain_fault_refuses_issue(client, session, monkeypatch, data_dir, handler):
    """[X12] [X13] [V11] A raising hash_input or sign, or a hash input that is not bytes, refuses
    the issue naming the module with no chain row and no number."""
    for _ in admit(monkeypatch, "celerp_l10n_zzes",
                   handlers={("record_chain", "zzES"): f"test_l10n_c_issuance:{handler}"}):
        auth, g, loc = await _setup(client, session, "zzES")
        doc_id = await _draft(client, auth, loc)
        r = await post(client, auth, f"/docs/{doc_id}/finalize")
        assert r.status_code == 409 and "celerp_l10n_zzes" in r.text, r.text
        assert await _ops(session, doc_id) == [] and (await get(client, auth, doc_id))["status"] == "draft"


def _raises(*args, **kwargs):
    raise RuntimeError("the module failed")


@pytest.mark.parametrize("kind, key, reason", [("legal_fields", "zzPH", "legal_fields"),
                                               ("invoice_serializer", "zz-peppol", "serializer")])
async def test_not_checked_refuses_governed_issue(client, session, monkeypatch, data_dir, kind, key, reason):
    """[X7] [X10] A raising legal_fields or invoice_serializer refuses a governed issue naming
    the module; an ungoverned company keeps B's outcome."""
    for _ in admit(monkeypatch, "celerp_l10n_zzph", handlers={(kind, key): "test_l10n_c_issuance:_raises"}):
        auth, g, loc = await _setup(client, session)
        doc_id = await _draft(client, auth, loc)
        detail = _refusal(await post(client, auth, f"/docs/{doc_id}/finalize"), reason)
        assert "celerp_l10n_zzph" in detail["message"]

        plain = await zz_company(client, session, "zzPH")
        plain_doc = await doc(client, plain, "invoice", [line(100.0)])
        assert (await post(client, plain, f"/docs/{plain_doc}/finalize")).status_code == 200


_SERIALIZED: list[int] = []


def _raises_on_the_numbered_document(*args, **kwargs):
    """A serializer that fails the second time it is asked: the draft passes the check before
    issuing, the numbered document does not."""
    _SERIALIZED.append(1)
    if len(_SERIALIZED) == 2:
        raise RuntimeError("the module failed")
    return b"<file/>"


async def test_serializer_failing_on_the_numbered_document_refuses_the_issue(client, session, monkeypatch, data_dir):
    """The files are made again of the numbered document as the operation opens. A serializer
    failing there refuses the issue as it would before it: nothing is recorded, the draft keeps
    no number, and the same request issues once the module answers."""
    _SERIALIZED.clear()
    for _ in admit(monkeypatch, "celerp_l10n_zzph",
                   handlers={("invoice_serializer", "zz-peppol"): "test_l10n_c_issuance:_raises_on_the_numbered_document"}):
        auth, g, loc = await _setup(client, session)
        doc_id = await _draft(client, auth, loc)
        before = await get(client, auth, doc_id)
        detail = _refusal(await post(client, auth, f"/docs/{doc_id}/finalize"), "serializer")
        assert len(_SERIALIZED) == 2 and detail["message_key"] == "compliance.issue_serializer", (_SERIALIZED, detail)
        after = await get(client, auth, doc_id)
        assert (after["status"], after["ref_id"]) == ("draft", before["ref_id"]) and await _ops(session, doc_id) == []
        await _issue(client, auth, doc_id)
        assert len(await _ops(session, doc_id)) == 1


async def test_governed_issue_of_an_out_of_scope_group_beside_another_is_refused(client, session, monkeypatch, data_dir):
    """A governed issue whose module serializes an EN 16931 file is refused when the invoice states
    an out-of-scope (O) group beside another group, which EN 16931 does not allow (BR-O-11): the
    refusal names the way out and links the document, and the draft stays unnumbered."""
    for _ in admit(monkeypatch, "celerp_l10n_zzph"):
        auth, g, loc = await _setup(client, session)
        rows = await codes(client, auth, [code("V12", 12), code("O0", 0, category="out_of_scope")])
        doc_id = await _draft(client, auth, loc, [line(100.0, rows["V12"]["id"]), line(50.0, rows["O0"]["id"])])
        detail = _refusal(await post(client, auth, f"/docs/{doc_id}/finalize"), "out_of_scope_mixed")
        assert detail["message_key"] == "exchange.err_out_of_scope_mixed"
        assert detail["params"]["next_step"] == f"/docs/{doc_id}"
        assert await _ops(session, doc_id) == [] and (await get(client, auth, doc_id))["status"] == "draft"

        only_o = await _draft(client, auth, loc, [line(50.0, rows["O0"]["id"])])
        await _issue(client, auth, only_o)


_CHECKED: list[tuple[str, dict]] = []


def _capture_fields(entity: str, values: dict) -> dict:
    _CHECKED.append((entity, dict(values)))
    return {}


async def test_legal_fields_check_gets_the_documents_pack_fields(client, session, monkeypatch, data_dir):
    """[X7] The module's legal_fields check of a governed issue gets the document's filled pack
    fields only: an attribute the pack does not define, or a pack field left empty, is not sent."""
    _CHECKED.clear()
    for _ in admit(monkeypatch, "celerp_l10n_zzph",
                   handlers={("legal_fields", "zzPH"): "test_l10n_c_issuance:_capture_fields"}):
        auth, g, loc = await _setup(client, session)
        filled = await _draft(client, auth, loc, attributes={"ph_or_number": "OR-7", "internal_tag": "x"})
        await _issue(client, auth, filled)
        empty = await _draft(client, auth, loc, attributes={"ph_or_number": "", "internal_tag": "x"})
        await _issue(client, auth, empty)
    assert _CHECKED == [("document", {"ph_or_number": "OR-7"}), ("document", {})]


@pytest.mark.parametrize("to, day, governed_on_day", [
    (None, "2025-12-31", False),         # before the obligation starts
    (None, "2026-01-01", True),          # its first day
    ("2026-06-30", "2026-06-30", True),  # its last day
    ("2026-06-30", "2026-07-01", False)])  # after it ended
def test_obligation_governs_only_within_its_dates(to, day, governed_on_day):
    """The pre-issue guard's first step: an invoice is governed only on a tax point within the
    obligation's dates; a document type the obligation does not cover is never governed."""
    from datetime import date

    from celerp.compliance import obligation
    ob = {"country": "zzPH", "module": "celerp_l10n_zzph", "from": "2026-01-01", "to": to}
    settings = {obligation.KEY: {"obligation": ob, "branches": []}}
    on = date.fromisoformat(day)
    assert obligation.governs(settings, "invoice", on) == (ob if governed_on_day else None)
    assert obligation.governs(settings, "bill", on) is None


# -- Faults around the two transactions -----------------------------------------------------------------

async def test_issue_fault_injection(client, session, zz_modules, data_dir, monkeypatch, _authority):
    """[X6] A fault after the number claim leaves no number, operation or gap; a failing
    statutory_outcome or complete_finalize rolls T2 back and the next run queries; a
    period-locked tail records posting_refused, stops querying, shows a next step the user can
    act on (BC6), and finalize then posts."""
    import celerp_docs.routes as doc_routes
    import celerp_docs.statutory as statutory
    from celerp.compliance import operations
    auth, g, loc = await _setup(client, session)

    faulty = await _draft(client, auth, loc)
    with monkeypatch.context() as m:
        m.setattr(operations, "open_operation", _raises)
        try:
            r = await post(client, auth, f"/docs/{faulty}/finalize")
            assert r.status_code >= 500
        except RuntimeError:
            pass
    assert await _ops(session, faulty) == [] and not (await get(client, auth, faulty)).get("legal_facts")
    first = await _issued(client, auth, loc)
    assert _seq((await get(client, auth, first))["ref_id"]) == 1

    for target, name in ((statutory, "apply_outcome"), (doc_routes, "complete_finalize")):
        doc_id = await _draft(client, auth, loc)
        op = await _issue(client, auth, doc_id)
        with monkeypatch.context() as m:
            m.setattr(target, name, _raises)
            await _run()
        assert await _op_state(session, op) == "sent", name
        assert (await get(client, auth, doc_id))["status"] == "draft" and await _entries(session, auth, doc_id) == 0
        await _run(2)
        assert _authority.CALLS[-1][:2] == ("query", op) and await _op_state(session, op) == "accepted"
        assert await _entries(session, auth, doc_id) == 1

    tail = await _draft(client, auth, loc)
    op = await _issue(client, auth, tail)
    await _lock(client, auth, "2026-10-31")
    await _run()
    assert await _op_state(session, op) == "accepted"
    held = await get(client, auth, tail)
    assert held["status"] == "draft" and held["legal_facts"]["posting_refused"]
    page = await ui(auth, "GET", f"/docs/{tail}")
    assert NOT_POSTED in page.text and FINALIZE_AGAIN not in page.text
    calls = len(_authority.CALLS)
    await _run(10)
    assert len(_authority.CALLS) == calls
    await _lock(client, auth, None)
    r = await post(client, auth, f"/docs/{tail}/finalize")
    assert r.status_code == 200 and "issuing" not in r.json(), r.text
    assert (await get(client, auth, tail))["status"] != "draft" and await _entries(session, auth, tail) == 1
    assert {o.operation_id for o in await _ops(session, tail)} == {op}


async def test_one_failing_operation_never_stops_the_run(client, session, zz_modules, data_dir, monkeypatch, _authority):
    """An operation whose attempt fails is left as it was and the run still sends the others."""
    from celerp.compliance import scheduler
    auth, g, loc = await _setup(client, session)
    broken = await _issue(client, auth, await _draft(client, auth, loc))
    fine = await _issue(client, auth, await _draft(client, auth, loc))
    before = await _op_state(session, broken)
    attempt = scheduler._attempt

    async def _broken_first(operation_id, now):
        if operation_id == broken:
            raise RuntimeError("transport fault")
        return await attempt(operation_id, now)

    monkeypatch.setattr(scheduler, "_attempt", _broken_first)
    assert await _run() == 1
    assert await _op_state(session, broken) == before and await _op_state(session, fine) == "accepted"


async def test_operation_settled_before_its_attempt_is_left_alone(client, session, zz_modules, data_dir, _authority):
    """An operation another run settled after this run listed it as due is not sent, queried or
    marked unknown, however long ago it was sent."""
    from celerp.compliance import scheduler
    auth, g, loc = await _setup(client, session)
    op = await _issue(client, auth, await _draft(client, auth, loc))
    await _run()
    assert await _op_state(session, op) == "accepted"
    calls = len(_authority.CALLS)
    assert await scheduler._attempt(op, _now() + timedelta(days=2)) == 0
    assert await _op_state(session, op) == "accepted" and len(_authority.CALLS) == calls
    # One another process holds (or that is gone) is skipped the same way.
    assert await scheduler._attempt(f"op:{uuid.uuid4().hex}", _now()) == 0


async def test_transport_timeout_counts_as_a_call_and_stays_sent(client, session, zz_modules, data_dir, monkeypatch,
                                                                _authority):
    """A transport that does not return within the scheduler's limit is one call made; the
    operation waits as sent."""
    import time

    from celerp.compliance import scheduler
    auth, g, loc = await _setup(client, session)
    op = await _issue(client, auth, await _draft(client, auth, loc))
    answer = _authority._answer

    def _slow(method, operation, handle):
        time.sleep(0.5)
        return answer(method, operation, handle)

    monkeypatch.setattr(_authority, "_answer", _slow)
    monkeypatch.setattr(scheduler, "TRANSPORT_TIMEOUT", 0.05)
    assert await _run() == 1
    assert await _op_state(session, op) == "sent"


async def test_late_answer_to_a_settled_operation_is_dropped(client, session, zz_modules, data_dir, _authority):
    """An answer that arrives after the operation moved past the send it answers records nothing."""
    from celerp.compliance import operations, scheduler
    auth, g, loc = await _setup(client, session)
    op = await _issue(client, auth, await _draft(client, auth, loc))
    await _run()
    session.expire_all()
    rows = await operations.history(session, await op_company(session, op), op)
    sent = next(r for r in rows if r.state == "sent")
    await scheduler._settle(op, rows[0].company_id, sent.seq, "rejected", None, _now())
    session.expire_all()
    assert [r.state for r in await operations.history(session, await op_company(session, op), op)] == [r.state for r in rows]


async def test_document_operation_sends_the_frozen_legal_facts(client, session, zz_modules, data_dir, monkeypatch, _authority):
    """An issued document reaches the authority as its frozen legal facts with its type."""
    auth, g, loc = await _setup(client, session)
    doc_id = await _draft(client, auth, loc)
    await _issue(client, auth, doc_id)
    sent, answer = [], _authority._answer

    def _record(method, operation, handle):
        sent.append(operation["document"])
        return answer(method, operation, handle)

    monkeypatch.setattr(_authority, "_answer", _record)
    await _run()
    issued = await get(client, auth, doc_id)
    assert len(sent) == 1 and sent[0]["doc_type"] == "invoice"
    frozen = {k: v for k, v in issued["legal_facts"].items() if k not in ("authority", "operation")}
    assert frozen and {k: sent[0].get(k) for k in frozen} == frozen


async def test_authority_receives_the_frozen_complete_invoice(client, session, zz_modules, data_dir, monkeypatch,
                                                              _authority):
    """The authority receives the numbered invoice in full (number, issue date, currency, lines,
    totals) with each file the module serializes it to, frozen when the operation opened: the
    query after the company and the buyer were renamed carries the bytes of the send, the ones
    the operation's digest is of."""
    from celerp.compliance import operations
    from celerp.exchange import ubl
    auth, g, loc = await _setup(client, session)
    buyer = await contact(client, auth, "Buyer One", "customer", tax_ids=[{"scheme": "ph-tin", "number": "123456789"}])
    doc_id = await _draft(client, auth, loc, [line(100.0), line(40.0, quantity=2)], contact_id=buyer,
                          issue_date="2026-09-10")
    sent, answer = [], _authority._answer

    def _record(method, operation, handle):
        sent.append((method, operation["document"]))
        return answer(method, operation, handle)

    monkeypatch.setattr(_authority, "_answer", _record)
    _authority.SCRIPT["send"] = "timeout"
    base = _now()
    await _issue(client, auth, doc_id)
    assert await _run(base=base) == 1
    held = await get(client, auth, doc_id)
    number = held["legal_facts"]["number"]

    r = await client.patch("/companies/me", headers=auth["headers"], json={"name": "Seller Renamed"})
    assert r.status_code == 200, r.text
    assert (await patch_contact(client, auth, buyer, {"name": {"new": "Buyer Renamed"}})).status_code == 200
    assert await _run(1, base) == 1

    assert [method for method, _ in sent] == ["send", "query"]
    first, again = sent[0][1], sent[1][1]
    assert operations.default_hash_input(first) == operations.default_hash_input(again)
    invoice = ubl.read(first["invoice"].encode())
    assert (invoice.number, invoice.issue_date, invoice.currency) == (number, "2026-09-10", held["currency"])
    assert [(li.quantity, li.net) for li in invoice.lines] == [(Decimal(1), Decimal("100.00")),
                                                               (Decimal(2), Decimal("80.00"))]
    assert invoice.total == Decimal(str(held["total"])) == Decimal("180.00")
    assert first["buyer"]["name"] == "Buyer One"
    serialized = base64.b64decode(first["serialized"]["zz-peppol"])
    assert b"urn:zz:peppol:3.0" in serialized and number.encode() in serialized
    row = (await _ops(session, doc_id))[0]
    assert json.loads(row.request) == first
    assert row.request_digest == hashlib.sha256(row.request.encode()).hexdigest()


async def _no_single_vat_group(client, auth, loc: str) -> str:
    """A draft EN 16931 cannot state: its line holds a tax on the whole amount beside one on half."""
    found = await codes(client, auth, [code("VAT 12", 12), code("Half 7", 7, versions=[
        {"rate": 7, "base_fraction": 0.5}])])
    return await _draft(client, auth, loc, [line(100.0, found["VAT 12"]["id"], found["Half 7"]["id"])])


def _unreached():
    raise AssertionError("a number was claimed for a document the check before issuing refuses")


async def test_module_serializing_the_invoice_needs_the_en16931_file(client, session, zz_modules, data_dir, monkeypatch):
    """zzPH serializes the EN 16931 file for its authority, so a document that file cannot state
    is refused before a number is claimed, naming the line."""
    import celerp_docs.routes as doc_routes

    auth, g, loc = await _setup(client, session)
    doc_id = await _no_single_vat_group(client, auth, loc)
    claimed = []
    monkeypatch.setattr(doc_routes, "claim_number", lambda *a, **k: claimed.append(a) or _unreached())
    detail = _refusal(await post(client, auth, f"/docs/{doc_id}/finalize"), "line_taxes")
    assert detail["params"]["line"] == 1 and claimed == []
    assert (await get(client, auth, doc_id))["status"] == "draft" and not await _ops(session, doc_id)


async def test_module_with_no_serializer_is_not_held_to_en16931(client, session, zz_modules, data_dir):
    """zzES declares no invoice_serializer, so its authority format is not EN 16931: a document
    that file cannot state is issued, and the operation freezes the document's own dates,
    currency, lines, taxes and totals (``contents``) with no EN 16931 file. A document the file
    can state carries both."""
    auth, g, loc = await _setup(client, session, "zzES", secret=b"es-signing-key")
    doc_id = await _no_single_vat_group(client, auth, loc)
    plain = await _draft(client, auth, loc, [line(40.0, quantity=2)])
    for issued in (doc_id, plain):
        r = await post(client, auth, f"/docs/{issued}/finalize")
        assert r.status_code == 200, r.text
    held = await get(client, auth, doc_id)
    frozen = json.loads((await _ops(session, doc_id))[0].request)
    assert frozen["invoice"] is None and frozen["serialized"] == {}
    contents = frozen["contents"]
    assert (contents["currency"], contents["issue_date"][:10]) == (held["currency"], held["issue_date"][:10])
    assert Decimal(str(contents["total"])) == Decimal(str(held["total"])) == Decimal("115.50")
    assert Decimal(str(contents["tax"])) == Decimal("15.50")
    (only,) = contents["line_items"]
    assert (only["quantity"], Decimal(only["amount"])) == (1, Decimal("100.00"))
    assert sorted((tx["rate"], Decimal(str(tx["amount"]))) for tx in only["taxes"]) == [
        (7, Decimal("3.50")), (12, Decimal("12.00"))]
    stated = json.loads((await _ops(session, plain))[0].request)
    assert stated["invoice"] and Decimal(stated["contents"]["line_items"][0]["amount"]) == Decimal("80.00")


async def test_statutory_loop_survives_a_failed_run(monkeypatch, caplog):
    """The background loop logs a failed run and waits 30 seconds before the next one."""
    from celerp.compliance import scheduler
    waits = []

    async def _fails(now):
        raise RuntimeError("database away")

    async def _sleep(seconds):
        waits.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr(scheduler, "send_due", _fails)
    monkeypatch.setattr(scheduler.asyncio, "sleep", _sleep)
    with pytest.raises(asyncio.CancelledError):
        await scheduler.statutory_loop()
    assert waits == [30] and "database away" in caplog.text


async def _stock_item(client, auth, loc: str) -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"GV-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 1, "sell_by": "piece",
        "status": "available", "cost_total": 40.0, "location_id": loc})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def test_stock_rechecked_before_lots_are_booked(client, session, zz_modules, data_dir, _authority):
    """[BC5] Stock taken by another invoice between T1 and T2 is found again before lots are
    booked: the second invoice is not posted and shows a step the user can act on (BC6)."""
    auth, g, loc = await _setup(client, session)
    item = await _stock_item(client, auth, loc)
    lines = [{"item_id": item, "description": "Lot", "quantity": 1, "unit_price": 100.0}]
    a = await _issued(client, auth, loc, lines)
    assert await _entries(session, auth, a) == 1
    b = await _draft(client, auth, loc, [dict(lines[0])])
    op_b = await _issue(client, auth, b)
    _authority.SCRIPT["send"] = "timeout"
    await _run()
    assert await _op_state(session, op_b) == "sent"
    r = await client.post(f"/docs/{a}/fulfill-lines", headers=auth["headers"], json={"line_entity_ids": [item]})
    assert r.status_code == 200, r.text
    _authority.SCRIPT.clear()
    await _run(2)
    assert await _op_state(session, op_b) == "accepted"
    held = await get(client, auth, b)
    assert held["status"] == "draft" and held["legal_facts"]["posting_refused"]
    assert await _entries(session, auth, b) == 0
    page = await ui(auth, "GET", f"/docs/{b}")
    assert NOT_POSTED in page.text and FINALIZE_AGAIN not in page.text


# -- A gap-free series ---------------------------------------------------------------------------------

async def test_governed_issues_at_once_pg(real_client, real_engine, zz_modules, data_dir, _authority):
    """[S6] Two issues in one series at once, each request on its own connection, take
    consecutive numbers and open one operation each."""
    async with maker(real_engine)() as s:
        auth, g, loc = await _setup(real_client, s)
    x, y = await _draft(real_client, auth, loc), await _draft(real_client, auth, loc)
    ops = await asyncio.gather(_issue(real_client, auth, x), _issue(real_client, auth, y))
    numbers = [(await get(real_client, auth, d))["legal_facts"]["number"] for d in (x, y)]
    assert sorted(_seq(n) for n in numbers) == [1, 2] and len(set(ops)) == 2


async def test_governed_series_gap_free(client, session, zz_modules, data_dir, _authority):
    """[S6] Two issues take consecutive numbers (at once: test_governed_issues_at_once_pg); a
    second finalize while sending opens no operation; a number held by another document refuses naming it; a governed credit note
    draft holds a draft number and draws its own at issue, a deleted draft leaving no gap."""
    auth, g, loc = await _setup(client, session)
    x, y = await _draft(client, auth, loc), await _draft(client, auth, loc)
    ops = [await _issue(client, auth, x), await _issue(client, auth, y)]
    nx, ny = [(await get(client, auth, d))["legal_facts"]["number"] for d in (x, y)]
    assert sorted([_seq(nx), _seq(ny)]) == [1, 2]
    again = await post(client, auth, f"/docs/{x}/finalize")
    assert again.status_code == 200 and again.json()["issuing"] == ops[0]
    assert len(await _ops(session, x)) == 1
    await _run()

    holder = await _draft(client, auth, loc)
    held_number = _successor(max(nx, ny, key=_seq))
    assert (await patch_doc(client, auth, holder, "ref_id", held_number)).status_code == 200
    blocked = await _draft(client, auth, loc)
    r = await post(client, auth, f"/docs/{blocked}/finalize")
    assert r.status_code == 409 and held_number in r.text, r.text
    assert await _ops(session, blocked) == []

    inv = x
    cn1 = await _draft(client, auth, loc, doc_type="credit_note", original_doc_id=inv)
    draft_ref = (await get(client, auth, cn1))["ref_id"]
    await _issue(client, auth, cn1)
    n1 = (await get(client, auth, cn1))["legal_facts"]["number"]
    assert n1 != draft_ref
    cn2 = await _draft(client, auth, loc, doc_type="credit_note", original_doc_id=inv)
    assert (await client.delete(f"/docs/{cn2}", headers=auth["headers"])).status_code == 200
    cn3 = await _draft(client, auth, loc, doc_type="credit_note", original_doc_id=inv)
    await _issue(client, auth, cn3)
    assert _seq((await get(client, auth, cn3))["legal_facts"]["number"]) == _seq(n1) + 1


def test_number_pack_field_reads_finite_decimals_clean():
    from celerp.localization.pack_fields import _rule_message

    row = {"key": "weight", "label": "Weight", "type": "number"}
    for value in ("12.5", 3, "-0.25"):
        assert _rule_message(row, value) is None, value
    for value in ("abc", "NaN", "Infinity", ""):
        assert _rule_message(row, value), value


def test_pattern_pack_field_messages_a_value_that_does_not_match():
    from celerp.localization.pack_fields import _rule_message

    row = {"key": "code", "label": "Code", "pattern": r"[0-9]{4}"}
    assert _rule_message(row, "1234") is None
    assert "Code" in _rule_message(row, "12a4")


def test_country_module_is_not_asked_when_no_pack_field_is_set(monkeypatch):
    from celerp.compliance import entries
    from celerp.localization import pack_fields

    def asked(*args):
        raise AssertionError(f"legal_fields asked with {args}")

    monkeypatch.setattr(entries, "ask", asked)
    monkeypatch.setattr(pack_fields, "pack_fields", lambda settings, entity: [{"key": "code", "label": "Code"}])
    assert pack_fields.pack_field_messages("item", {"code": "", "other": "x"}, {}) == {}
