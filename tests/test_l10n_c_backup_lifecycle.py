# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A governed company's backups against what it sent to the tax authority. A backup never
carries statutory operations (they stay with the company that sent them), so a restored copy
is a company that has sent nothing: a document caught mid-send comes back as the authority
never saw it. A reset, and a replace (which ends in one), would delete the record of what was
sent, so either is refused while the company has sent anything."""
from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import re
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from celerp.compliance import operations
from celerp.compliance.returns import RECORD_REFUSED
from celerp.services.business_time import business_today
from company_backup_support import download, read, restore, settle
from l10n_b_support import ui
from l10n_c_support import COUNTRY_MODULE, data_dir, first_location, governed, store_credential  # noqa: F401 (fixture)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from migration_support import code_config, maker, real_client, real_engine  # noqa: F401 (fixture)
from tax_money_support import ISSUE, doc, get, line, post, sale
from test_l10n_c_issuance import _authority, _run  # noqa: F401 (autouse fixture)
from test_l10n_country_update import _apply_country
from test_money_stock_and_contact_invariants import _auth_company, make_authed_token
from test_ui import _authed, ui_client  # noqa: F401 (fixture)
from ui.components.operation_key import FIELD


async def _governed_company(real_engine, real_client, country: str = "zzPH") -> dict:
    async with maker(real_engine)() as s:
        auth = await _auth_company(s)
        await s.execute(text("UPDATE user_companies SET role='owner' WHERE company_id=:c"), {"c": auth["company_id"]})
        await s.commit()
        tok = await make_authed_token(s, str(auth["user_id"]), str(auth["company_id"]), "owner")
    auth.update(tok=tok, headers={"Authorization": f"Bearer {tok}"})
    await _apply_country(real_client, auth, country)
    auth["branch_id"] = (await governed(real_client, auth, country))["branch_id"]
    return auth


async def _sending(real_client, auth) -> str:
    """An invoice sent to the tax authority with no answer yet."""
    loc = await first_location(real_client, auth)
    doc_id = await sale(real_client, auth, [line(100.0)], from_location_id=loc)
    r = await post(real_client, auth, f"/docs/{doc_id}/finalize")
    assert r.status_code == 200 and r.json().get("issuing"), r.text
    return doc_id


async def _as(real_engine, auth, company_id) -> dict:
    async with maker(real_engine)() as s:
        tok = await make_authed_token(s, str(auth["user_id"]), str(company_id), "owner")
    return {**auth, "company_id": str(company_id), "tok": tok, "headers": {"Authorization": f"Bearer {tok}"}}


async def test_replace_and_reset_refused_once_anything_was_sent(real_engine, real_client, zz_modules, data_dir):
    auth = await _governed_company(real_engine, real_client)
    before = await download(real_client, auth["tok"])
    doc_id = await _sending(real_client, auth)
    await _run()
    number = (await get(real_client, auth, doc_id))["ref_id"]

    preview = await read(real_client, auth["tok"], before)
    assert preview.status_code == 200, preview.text
    body = preview.json()
    r = await real_client.post("/company-backups/replace", headers=auth["headers"], json={
        "upload_token": body["upload_token"], "mode": "settings", "plan_fingerprint": body["plan_fingerprint"],
        "company_name": "InvariantCo"})
    assert r.status_code == 409 and number in r.text and "new company" in r.text, r.text
    r = await real_client.post("/companies/me/reset", headers=auth["headers"], json={"company_name": "InvariantCo"})
    assert r.status_code == 409 and number in r.text, r.text
    async with real_engine.connect() as c:
        kept = (await c.execute(text("SELECT count(*) FROM statutory_operations WHERE document_id=:d"),
                                {"d": doc_id})).scalar_one()
    assert kept > 0


async def _issue(real_client, auth):
    loc = await first_location(real_client, auth)
    doc_id = await sale(real_client, auth, [line(100.0)], from_location_id=loc)
    return doc_id, await post(real_client, auth, f"/docs/{doc_id}/finalize")


async def _copy(real_engine, real_client, auth, backup) -> dict:
    """``backup`` restored as a new company, with its tax authority credential stored."""
    r = await restore(real_client, auth["tok"], backup, mode="new_company")
    assert r.status_code == 201, r.text
    copy = await _as(real_engine, auth, r.json()["company_id"])
    assert (await store_credential(real_client, copy, COUNTRY_MODULE["zzPH"])).status_code == 200
    return copy


def _unconfirmed(r) -> bool:
    return r.status_code == 409 and r.json()["detail"]["message_key"] == "documents.err_numbering_unconfirmed"


async def _dated(real_client, auth, day: dt.date) -> str:
    loc = await first_location(real_client, auth)
    return await sale(real_client, auth, [line(100.0)], from_location_id=loc, issue_date=day.isoformat())


def _refused(r, key: str) -> bool:
    return r.status_code == 409 and r.json()["detail"]["message_key"] == key


async def _ops(real_engine, company_id) -> list:
    async with real_engine.connect() as c:
        return (await c.execute(text(
            "SELECT operation_id, seq, state, series, prev_hash, record_hash, signature, request_digest "
            "FROM statutory_operations WHERE company_id=:c ORDER BY id"), {"c": company_id})).all()


async def _sent_by(real_engine, company_id) -> int:
    return len(await _ops(real_engine, company_id))


async def _frozen_issue(real_engine, company_id, doc_id) -> dict | None:
    async with real_engine.connect() as c:
        state = (await c.execute(text("SELECT state FROM projections WHERE company_id=:c AND entity_id=:d"),
                                 {"c": company_id, "d": doc_id})).scalar_one()
    return (state if isinstance(state, dict) else json.loads(state)).get("statutory_issue")


async def _in_flight(real_client, auth, kind: str) -> tuple[str, str]:
    """An invoice with an operation of ``kind`` sent to the tax authority and no answer yet:
    the document and the operation."""
    if kind == "invoice":
        doc_id = await _sending(real_client, auth)
        return doc_id, (await get(real_client, auth, doc_id))["legal_facts"]["issuing"]
    doc_id = await _sending(real_client, auth)
    await _run()
    if kind == "void":
        r = await post(real_client, auth, f"/docs/{doc_id}/void", {"reason": "Wrong buyer", "idempotency_key": uuid.uuid4().hex})
    else:
        r = await post(real_client, auth, f"/docs/{doc_id}/send", {"sent_via": "einvoice", "idempotency_key": uuid.uuid4().hex})
    assert r.status_code == 200, r.text
    return doc_id, r.json()["cancelling" if kind == "void" else "delivery"]


async def _again(real_client, copy, doc_id: str, kind: str):
    """The request that would open the operation of ``kind`` for the document a second time."""
    if kind == "invoice":
        return await post(real_client, copy, f"/docs/{doc_id}/finalize")
    if kind == "void":
        return await post(real_client, copy, f"/docs/{doc_id}/void", {"reason": "Again", "idempotency_key": uuid.uuid4().hex})
    return await post(real_client, copy, f"/docs/{doc_id}/send", {"sent_via": "einvoice", "idempotency_key": uuid.uuid4().hex})


def _carried(document: dict, kind: str) -> tuple[str, str | None]:
    """The operation of ``kind`` the document names and the source operation it was restored from."""
    facts = document["legal_facts"]
    if kind == "delivery":
        return facts["delivery"]["operation"], facts["delivery"].get("restored_from")
    return facts["issuing" if kind == "invoice" else "cancelling"], facts.get("restored_from")


# The document once the authority's answer to the carried operation is recorded (outcomes.py).
_ANSWERED = {
    ("invoice", "accepted"): lambda d, n: d["status"] != "draft" and d["ref_id"] == n and n not in (d.get("void_numbers") or []),
    ("invoice", "rejected"): lambda d, n: d["status"] == "draft" and not d.get("legal_facts") and n in d["void_numbers"],
    ("void", "accepted"): lambda d, n: d["status"] == "void",
    ("void", "rejected"): lambda d, n: d["status"] != "void" and "cancelling" not in d["legal_facts"]
    and d["legal_facts"].get("cancel_refused") is not None,
    ("delivery", "accepted"): lambda d, n: d["legal_facts"]["delivery"]["state"] == "accepted",
    ("delivery", "rejected"): lambda d, n: d["legal_facts"]["delivery"]["state"] == "rejected",
}


@pytest.mark.parametrize("answer", ["accepted", "rejected"])
@pytest.mark.parametrize("kind", ["invoice", "void", "delivery"])
async def test_restored_operation_the_backup_left_unanswered_is_not_sent_again(
        real_engine, real_client, zz_modules, data_dir, _authority, kind, answer):
    """An invoice whose issue, cancellation or e-invoice delivery was sent to the tax authority,
    in a backup taken before the answer came, restored as a new company with the taxpayer's
    credential and its series confirmed. The authority may hold what was sent, so the copy
    keeps the invoice's number and carries the operation as its own, awaiting the answer: it
    sends, numbers or cancels nothing again, and only the answer an admin records settles it,
    as any answer would. Accepted: the source company is still on the installation and gets
    its own answer under its own operation. Rejected: the source is gone (disaster recovery)."""
    auth = await _governed_company(real_engine, real_client)
    doc_id, source_op = await _in_flight(real_client, auth, kind)
    sent = await get(real_client, auth, doc_id)
    number, issue = sent["legal_facts"]["number"], await _frozen_issue(real_engine, auth["company_id"], doc_id)
    backup = await download(real_client, auth["tok"])
    if answer == "accepted":
        await _run()
    else:
        async with maker(real_engine)() as s:
            await s.execute(text("DELETE FROM statutory_operations WHERE company_id=:c"), {"c": auth["company_id"]})
            await s.commit()
    copy = await _copy(real_engine, real_client, auth, backup)
    r = await real_client.patch("/docs/sequences/invoice", headers=copy["headers"], json={"confirm": True, "day": ISSUE})
    assert r.status_code == 200, r.text
    calls = len(_authority.CALLS)

    restored = await get(real_client, copy, doc_id)
    op, restored_from = _carried(restored, kind)
    assert (restored_from, restored["legal_facts"]["number"], restored["status"]) == (source_op, number, sent["status"]), restored
    assert op != source_op and number not in (restored.get("void_numbers") or []), restored
    rows = await _ops(real_engine, copy["company_id"])
    assert [(o.operation_id, o.seq, o.state) for o in rows] == [(op, 1, "outcome_unknown")], rows
    assert (rows[0].prev_hash, rows[0].record_hash, rows[0].signature) == (None, None, None), rows
    # What was sent, as the backup holds it: the frozen issue of an invoice not yet posted, none once posted.
    assert (issue is not None) == (kind == "invoice"), issue
    assert rows[0].request_digest == (issue and hashlib.sha256(operations.default_hash_input(issue)).hexdigest()), rows

    again = await _again(real_client, copy, doc_id, kind)
    if kind == "invoice":
        assert again.status_code == 200 and again.json()["issuing"] == op, again.text
    else:
        assert again.status_code == 409, again.text
    await _run(24 * 60 + 1)
    assert len(_authority.CALLS) == calls, "the copy sends and queries nothing"
    assert [(o.operation_id, o.state) for o in await _ops(real_engine, copy["company_id"])] == [(op, "outcome_unknown")]
    async with maker(real_engine)() as s:
        assert await operations.chain_breaks(s, uuid.UUID(str(copy["company_id"]))) == []
        if answer == "accepted":
            newest = await operations.newest(s, uuid.UUID(str(auth["company_id"])), source_op)
            assert newest.state in ("accepted", "cancelled"), newest.state

    r = await post(real_client, copy, f"/compliance/operations/{op}/outcome", {"state": answer, "reference": "AUTH-1"})
    assert r.status_code == 200, r.text
    answered = await get(real_client, copy, doc_id)
    assert _ANSWERED[(kind, answer)](answered, number), answered
    assert "restored_from" not in (answered.get("legal_facts") or {}), answered
    # A later invoice of the copy starts the copy's own record chain.
    later, r = await _issue(real_client, copy)
    assert r.status_code == 200 and r.json().get("issuing"), r.text
    rows = await _ops(real_engine, copy["company_id"])
    assert rows[-1].prev_hash == operations.GENESIS, rows
    async with maker(real_engine)() as s:
        assert await operations.chain_breaks(s, uuid.UUID(str(copy["company_id"]))) == []
    # The source company's own record is untouched.
    assert (await get(real_client, auth, doc_id))["legal_facts"]["number"] == number


@pytest.mark.parametrize("kind", ["invoice", "void", "delivery"])
async def test_a_copy_of_a_copy_carries_what_neither_had_an_answer_for(
        real_engine, real_client, zz_modules, data_dir, _authority, kind):
    """A copy restored from a backup of another copy, taken while the operation the first copy
    carried still had no answer. The second copy carries it as its own, once, naming the source
    company's operation where the answer can be looked up; it sends nothing, only the answer an
    admin records settles it, once however often it is recorded, and neither earlier company
    changes. An invoice the authority had accepted stays as it was, with nothing carried for it.
    Whether the source's operation was pending or sent does not matter here: the copy reads only
    the document, and every carried operation is one with no answer."""
    auth = await _governed_company(real_engine, real_client)
    accepted = await _sending(real_client, auth)
    await _run()
    doc_id, source_op = await _in_flight(real_client, auth, kind)
    kept = await get(real_client, auth, accepted)
    number = (await get(real_client, auth, doc_id))["legal_facts"]["number"]
    backup = await download(real_client, auth["tok"])
    await _run()
    first = await _copy(real_engine, real_client, auth, backup)
    first_op, _ = _carried(await get(real_client, first, doc_id), kind)
    copy = await _copy(real_engine, real_client, first, await download(real_client, first["tok"]))
    before = {c: await _ops(real_engine, c) for c in (auth["company_id"], first["company_id"])}
    r = await real_client.patch("/docs/sequences/invoice", headers=copy["headers"], json={"confirm": True, "day": ISSUE})
    assert r.status_code == 200, r.text
    calls = len(_authority.CALLS)

    restored = await get(real_client, copy, doc_id)
    op, restored_from = _carried(restored, kind)
    assert (restored_from, restored["legal_facts"]["number"]) == (source_op, number), restored
    assert op not in (source_op, first_op), restored
    rows = await _ops(real_engine, copy["company_id"])
    assert [(o.operation_id, o.state, o.record_hash) for o in rows] == [(op, "outcome_unknown", None)], rows
    assert (await _again(real_client, copy, doc_id, kind)).status_code == (200 if kind == "invoice" else 409)
    await _run(24 * 60 + 1)
    assert len(_authority.CALLS) == calls, "the copy sends and queries nothing"

    other = await post(real_client, first, f"/compliance/operations/{op}/outcome", {"state": "accepted", "reference": "AUTH-1"})
    assert other.status_code == 404, other.text
    assert [(o.operation_id, o.state) for o in await _ops(real_engine, copy["company_id"])] == [(op, "outcome_unknown")]
    outcome = {"state": "accepted", "reference": "AUTH-1"}
    assert (await post(real_client, copy, f"/compliance/operations/{op}/outcome", outcome)).status_code == 200
    answered = await get(real_client, copy, doc_id)
    assert _ANSWERED[(kind, "accepted")](answered, number), answered
    entries = await _entries(real_engine, copy["company_id"])
    await post(real_client, copy, f"/compliance/operations/{op}/outcome", outcome)
    assert (await get(real_client, copy, doc_id), await _entries(real_engine, copy["company_id"])) == (answered, entries)
    restored = await get(real_client, copy, accepted)
    assert (restored["legal_facts"]["number"], restored["status"]) == (kept["legal_facts"]["number"], kept["status"])
    assert {c: await _ops(real_engine, c) for c in before} == before, "neither earlier company changes"


async def _entries(real_engine, company_id) -> int:
    async with real_engine.connect() as c:
        return (await c.execute(text("SELECT count(*) FROM ledger WHERE company_id=:c"), {"c": company_id})).scalar_one()


async def _journal(real_engine, company_id) -> int:
    """The company's journal entries (a filing or a record writes its own event, never one of these)."""
    async with real_engine.connect() as c:
        return (await c.execute(text(
            "SELECT count(*) FROM projections WHERE company_id=:c AND entity_type='journal_entry'"),
            {"c": company_id})).scalar_one()


async def test_restored_issued_invoice_stays_issued_and_names_what_to_do(real_engine, real_client, zz_modules,
                                                                         data_dir):
    """An invoice the authority accepted, in a backup restored as a new company: the copy holds
    no operation for it, so its legal facts name none. It stays issued. Void answers the reason
    an issued document always gets (correct it with a credit memo), Send through the e-invoice
    network says this copy cannot and what to do instead, Send by email works."""
    auth = await _governed_company(real_engine, real_client)
    doc_id, r = await _issue(real_client, auth)
    assert r.status_code == 200 and r.json().get("issuing"), r.text
    await _run()
    issued = await get(real_client, auth, doc_id)
    assert issued["legal_facts"]["operation"] and issued["legal_facts"]["authority"], issued
    copy = await _copy(real_engine, real_client, auth, await download(real_client, auth["tok"]))

    restored = await get(real_client, copy, doc_id)
    facts = restored["legal_facts"]
    assert "operation" not in facts and facts["number"] == issued["legal_facts"]["number"], facts
    assert facts["authority"] == issued["legal_facts"]["authority"] and restored["status"] == issued["status"]
    r = await post(real_client, copy, f"/docs/{doc_id}/void", {"reason": "restored"})
    assert _refused(r, "compliance.issue_issued"), r.text
    r = await post(real_client, copy, f"/docs/{doc_id}/send", {"sent_via": "einvoice", "idempotency_key": "e1"})
    assert _refused(r, "compliance.restored_not_sent"), r.text
    r = await post(real_client, copy, f"/docs/{doc_id}/send", {"sent_via": "email", "idempotency_key": "m1"})
    assert r.status_code == 200 and "delivery" not in r.json(), r.text
    after = await get(real_client, copy, doc_id)
    assert after["status"] != "void" and after["legal_facts"] == facts, after
    assert await _sent_by(real_engine, copy["company_id"]) == 0
    # The source company's own record is untouched.
    assert (await get(real_client, auth, doc_id))["legal_facts"] == issued["legal_facts"]


async def test_restored_invoice_accepted_but_never_posted_is_posted_under_its_accepted_number(
        real_engine, real_client, zz_modules, data_dir):
    """An invoice the authority accepted whose posting was refused (the books were locked), in a
    backup restored as a new company: the authority holds its number as accepted, so the copy
    keeps the number, the authority's ids and the frozen issue, and never voids the number.
    Finalize answers why it cannot post while the copy's books are locked, then posts the invoice
    under the accepted number. The copy sends nothing to the authority at any point."""
    auth = await _governed_company(real_engine, real_client)
    doc_id, r = await _issue(real_client, auth)
    assert r.status_code == 200 and r.json().get("issuing"), r.text
    day = (await get(real_client, auth, doc_id))["issue_date"]
    for lock in (day, None):
        r = await real_client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": lock})
        assert r.status_code == 200, r.text
        if lock:
            await _run()
            held = await get(real_client, auth, doc_id)
            assert held["status"] == "draft" and held["legal_facts"]["posting_refused"], held
            backup = await download(real_client, auth["tok"])
    accepted = held["legal_facts"]
    copy = await _copy(real_engine, real_client, auth, backup)

    restored = await get(real_client, copy, doc_id)
    facts = restored.get("legal_facts") or {}
    assert restored["status"] == "draft" and "operation" not in facts, restored
    assert (facts.get("number"), facts.get("authority")) == (accepted["number"], accepted["authority"]), restored
    assert accepted["number"] not in (restored.get("void_numbers") or []), restored
    r = await post(real_client, copy, f"/docs/{doc_id}/finalize")  # the backup carries the period lock
    assert r.json()["detail"]["message_key"] == "error.period_locked", r.text
    assert await get(real_client, copy, doc_id) == restored
    r = await real_client.post("/accounting/period-lock", headers=copy["headers"], json={"lock_date": None})
    assert r.status_code == 200, r.text
    r = await post(real_client, copy, f"/docs/{doc_id}/finalize")
    assert r.status_code == 200 and not r.json().get("issuing"), r.text
    posted = await get(real_client, copy, doc_id)
    assert posted["status"] != "draft" and posted["ref_id"] == accepted["number"], posted
    assert posted["legal_facts"] == {k: v for k, v in facts.items() if k != "posting_refused"}
    assert not posted.get("void_numbers") and await _sent_by(real_engine, copy["company_id"]) == 0
    assert (await post(real_client, copy, f"/docs/{doc_id}/finalize")).json().get("already_finalized")
    # The source company posts its own acceptance as before.
    r = await post(real_client, auth, f"/docs/{doc_id}/finalize")
    assert r.status_code == 200, r.text
    assert (await get(real_client, auth, doc_id))["status"] != "draft"


async def test_restored_copy_issues_no_governed_number_until_its_series_is_confirmed(
        real_engine, real_client, zz_modules, data_dir):
    """A backup taken before an invoice the authority accepted, restored as a new company: the
    copy holds the backup's counters, so its governed numbers are refused until a person confirms
    the series. Setting a next number is not the confirmation. A confirmation covers the period
    it names, never an older or a later one, which is confirmed with its own next number; a
    period after the latest one the person names as holding numbers at the authority is not
    refused. A copy of that copy has to confirm again."""
    auth = await _governed_company(real_engine, real_client)
    before = await download(real_client, auth["tok"])
    doc_id, r = await _issue(real_client, auth)
    assert r.status_code == 200 and r.json().get("issuing"), r.text
    await _run()
    accepted = (await get(real_client, auth, doc_id))["legal_facts"]["number"]

    copy = await _copy(real_engine, real_client, auth, before)
    draft, r = await _issue(real_client, copy)
    assert _unconfirmed(r), r.text
    async with real_engine.connect() as c:
        sent = (await c.execute(text("SELECT count(*) FROM statutory_operations WHERE company_id=:c"),
                                {"c": copy["company_id"]})).scalar_one()
    assert sent == 0
    assert not (await get(real_client, copy, draft)).get("legal_facts")

    today = business_today(None)  # the company sets no timezone: its business day is UTC's
    later = (today.replace(day=1) + dt.timedelta(days=32)).replace(day=1)
    r = await real_client.patch("/docs/sequences/invoice", headers=copy["headers"], json={"next": 1})
    assert r.status_code == 200, r.text
    assert _unconfirmed(await post(real_client, copy, f"/docs/{await _dated(real_client, copy, later)}/finalize"))

    # The draft is dated in the period the accepted number was given in, before today's.
    dated = (await get(real_client, copy, draft))["issue_date"]
    r = await real_client.patch("/docs/sequences/invoice", headers=copy["headers"], json={"confirm": True})
    assert r.status_code == 200, r.text
    assert _unconfirmed(await post(real_client, copy, f"/docs/{draft}/finalize"))
    assert _unconfirmed(await post(real_client, copy, f"/docs/{await _dated(real_client, copy, later)}/finalize"))
    r = await real_client.patch("/docs/sequences/invoice", headers=copy["headers"],
                                json={"confirm": True, "latest": today.isoformat()})
    assert r.status_code == 200, r.text
    r = await post(real_client, copy, f"/docs/{await _dated(real_client, copy, later)}/finalize")
    assert not _unconfirmed(r), r.text
    r = await real_client.patch("/docs/sequences/invoice", headers=copy["headers"],
                                json={"confirm": True, "next": 2, "day": dated})
    assert r.status_code == 200, r.text
    r = await post(real_client, copy, f"/docs/{draft}/finalize")
    assert r.status_code == 200 and r.json().get("issuing"), r.text
    issued = (await get(real_client, copy, draft))["legal_facts"]["number"]
    assert issued != accepted and issued.endswith("-0002"), issued

    again = await _copy(real_engine, real_client, copy, await download(real_client, copy["tok"]))
    _, r = await _issue(real_client, again)
    assert _unconfirmed(r), r.text
    # The company the backup was made from numbers on as it did.
    _, r = await _issue(real_client, auth)
    assert r.status_code == 200 and r.json().get("issuing"), r.text


async def test_company_replaced_from_its_backup_issues_no_governed_number_until_confirmed(
        real_engine, real_client, zz_modules, data_dir):
    """A company that has sent nothing, whose next governed invoice number a person set, replaced by
    its own backup: its series now comes from a copy, so it gives no governed number until a person
    confirms it; once confirmed it continues from the number the series carries."""
    auth = await _governed_company(real_engine, real_client)
    r = await real_client.patch("/docs/sequences/invoice", headers=auth["headers"], json={"next": 7, "day": ISSUE})
    assert r.status_code == 200, r.text
    preview = await read(real_client, auth["tok"], await download(real_client, auth["tok"]))
    assert preview.status_code == 200, preview.text
    body = preview.json()
    r = await real_client.post("/company-backups/replace", headers=auth["headers"], json={
        "upload_token": body["upload_token"], "mode": "settings", "plan_fingerprint": body["plan_fingerprint"],
        "company_name": "InvariantCo"})
    assert r.status_code == 200 and r.json()["outcome"] == "replaced", r.text
    replaced = await _as(real_engine, auth, r.json()["company_id"])
    assert (await store_credential(real_client, replaced, COUNTRY_MODULE["zzPH"])).status_code == 200

    draft, r = await _issue(real_client, replaced)
    assert _unconfirmed(r), r.text
    quote = await doc(real_client, replaced, "quotation", [line(100.0)])
    assert (await get(real_client, replaced, quote)).get("ref_id"), "a series no authority governs numbers on"
    dated = (await get(real_client, replaced, draft))["issue_date"]
    r = await real_client.patch("/docs/sequences/invoice", headers=replaced["headers"],
                                json={"confirm": True, "day": dated})
    assert r.status_code == 200, r.text
    r = await post(real_client, replaced, f"/docs/{draft}/finalize")
    assert r.status_code == 200 and r.json().get("issuing"), r.text
    assert (await get(real_client, replaced, draft))["legal_facts"]["number"].endswith("-0007")


# The confirmation grid. A restored copy does not know which numbers the source gave after its
# backup, in any period: a back-dated or a post-dated document included. A confirmation names
# one period, with the next number the authority's record shows, and the Numbering page states
# that it also covers every period after the latest of that period, today's and the latest
# period the series holds a counter for. Every other period stays held until its own
# confirmation, and a confirmation of another series never vouches for this one. The copy is
# confirmed on CONFIRM_DAY; the backup's counter is CARRIED, in the period of CARRIED_DAY.
# Series kinds: the type's own, a branch's own, and an authority range (one counter for every
# period, so one confirmation covers them all). Grains: no period, a year, a month.
CONFIRM_DAY = dt.date(2026, 12, 15)
CARRIED_DAY, CARRIED = dt.date(2026, 10, 3), 6
_PERIODS = {"carried": CARRIED_DAY, "older": dt.date(2026, 11, 3), "same": dt.date(2026, 12, 1),
            "later_1": dt.date(2027, 1, 2), "later_6": dt.date(2027, 6, 2), "later_13": dt.date(2028, 1, 4)}
_GRAINS = {"none": "{PREFIX}-{####}", "yearly": "{PREFIX}-{YYYY}-{####}", "monthly": "{PREFIX}-{YY}{MM}-{####}"}
_RANGE = {"invoice": {"from": 1, "to": 100, "expires": "2028-12-31", "reference": "ATP-1"}}


def _same_period(grain: str, a: dt.date, b: dt.date) -> bool:
    return {"none": True, "yearly": a.year == b.year, "monthly": (a.year, a.month) == (b.year, b.month)}[grain]


def _restored_company(kind: str = "branch", grain: str = "monthly", carried_day: dt.date = CARRIED_DAY):
    """A company whose data was just written from a copy: its series ``kind`` carries the
    backup's next number CARRIED in the period of ``carried_day``, and nothing is confirmed."""
    from celerp.models.company import Company
    from celerp_docs.sequences import update_sequence

    pattern = _GRAINS[grain]
    company = Company(id="c1", settings={"timezone": "UTC", "sequences": {"invoice": {
        "prefix": "INV", "pattern": pattern, "branch_series": {"b1": pattern.replace("{PREFIX}-", "{PREFIX}-B1-")}}}})
    if kind == "range":
        update_sequence(company, "invoice", authority_range=_RANGE, day=carried_day)
    update_sequence(company, "invoice", next_num=CARRIED, day=carried_day, branch="b1" if kind == "branch" else None)
    company.settings = {**company.settings, "numbering_confirmed": {}}
    return company


async def _claim(monkeypatch, company, day: dt.date | None, branch: str | None):
    """claim_number of an invoice dated ``day``: the number, or the refusal's message key."""
    from fastapi import HTTPException

    from celerp_docs import sequences

    monkeypatch.setattr(sequences, "governed", lambda settings, doc_type: True)
    monkeypatch.setattr(sequences, "business_today", lambda tz=None: CONFIRM_DAY)

    async def free(session, company_id, number, **check):
        return number
    monkeypatch.setattr(sequences, "require_number_free", free)
    try:
        return await sequences.claim_number(None, company, "invoice", day, branch)
    except HTTPException as e:
        return e.detail["message_key"]


async def _numbers(monkeypatch, company, day, branch, count: int = 2) -> list:
    got = [await _claim(monkeypatch, company, day, branch) for _ in range(count)]
    return [int(ref.rsplit("-", 1)[1]) if ref.startswith("INV") else ref for ref in got]


_REFUSED = "documents.err_numbering_unconfirmed"


@pytest.mark.parametrize("source_gave", [False, True])
@pytest.mark.parametrize("period", sorted(_PERIODS))
@pytest.mark.parametrize("grain", sorted(_GRAINS))
@pytest.mark.parametrize("kind", ["own", "branch", "range"])
async def test_a_restored_series_numbers_a_period_only_after_its_own_confirmation(
        monkeypatch, kind, grain, period, source_gave):
    from celerp_docs.sequences import update_sequence

    branch = "b1" if kind == "branch" else None
    company, day = _restored_company(kind, grain), _PERIODS[period]
    # The copy's next number in the period: the backup's counter where the series counts it on there.
    carried = CARRIED if kind == "range" or _same_period(grain, day, CARRIED_DAY) else 1
    assert await _claim(monkeypatch, company, day, branch) == _REFUSED, "the copy gave a number unconfirmed"
    update_sequence(company, "invoice", next_num=carried + 3, day=day, branch=branch)
    carried += 3
    assert await _claim(monkeypatch, company, day, branch) == _REFUSED, "a counter moved is not a confirmation"
    update_sequence(company, "invoice", confirm=True, day=day, branch=None if branch else "b1")
    assert await _claim(monkeypatch, company, day, branch) == _REFUSED, "another series' confirmation vouched"
    if source_gave:
        # After the backup the source gave the period's next number; the authority's record shows it,
        # so the period is confirmed with that next number.
        held = carried
        update_sequence(company, "invoice", confirm=True, next_num=held + 1, day=day, branch=branch)
        update_sequence(company, "invoice", confirm=True, branch=branch)
        assert await _numbers(monkeypatch, company, day, branch) == [held + 1, held + 2]
        return
    # Today's period confirmed, with no latest period named: only today's period, an authority
    # range and a one-period series are covered.
    update_sequence(company, "invoice", confirm=True, branch=branch)
    covered = kind == "range" or _same_period(grain, day, CONFIRM_DAY)
    got = await _numbers(monkeypatch, company, day, branch)
    if covered:
        assert got == [carried, carried + 1], f"{period} confirmed by today's confirmation gave {got}"
        return
    assert got == [_REFUSED, _REFUSED], f"{period} gave {got} on today's confirmation"
    # The period's own confirmation, with the next number the authority's record shows.
    update_sequence(company, "invoice", confirm=True, next_num=carried, day=day, branch=branch)
    assert await _numbers(monkeypatch, company, day, branch) == [carried, carried + 1]
    # A company whose data was never written from a copy confirms nothing.
    plain = _restored_company(kind, grain)
    plain.settings = {k: v for k, v in plain.settings.items() if k != "numbering_confirmed"}
    assert await _claim(monkeypatch, plain, day, branch) != _REFUSED


@pytest.mark.parametrize("carried_later", [False, True])
@pytest.mark.parametrize("grain", sorted(_GRAINS))
@pytest.mark.parametrize("kind", ["own", "branch", "range"])
async def test_later_periods_are_covered_only_after_the_latest_period_named(monkeypatch, kind, grain, carried_later):
    """A bare confirmation of today's period vouches for no later period: the copy cannot know a
    post-dated number the authority accepted after the backup. Naming the latest period the
    authority's record has numbers in covers every period after it, from 1 with no gap; that
    period and every one up to it stay held until each is confirmed. A latest period earlier than
    one the copy holds a counter for is refused. An authority range is one counter: one
    confirmation covers every period."""
    from celerp.accounting_roles import Refused
    from celerp_docs.sequences import _confirmations, update_sequence

    branch = "b1" if kind == "branch" else None
    carried_day = dt.date(2027, 3, 5) if carried_later else CARRIED_DAY
    company = _restored_company(kind, grain, carried_day)
    monkeypatch.setattr("celerp_docs.sequences.business_today", lambda tz=None: CONFIRM_DAY)
    monkeypatch.setattr("celerp_docs.sequences.governed", lambda settings, doc_type: True)
    shown = {row["branch"]: row for row in _confirmations(company.settings, "invoice", "invoice")}[branch]
    every = kind == "range" or grain == "none"
    assert shown["every_period"] == every
    if kind != "range":
        assert shown["latest_held"] == ("*" if grain == "none" else str(carried_day.year) if grain == "yearly"
                                        else f"{carried_day.year}/{carried_day.month:02d}")
    update_sequence(company, "invoice", confirm=True, branch=branch)
    later = ("later_1", "later_6", "later_13")
    for name in later:
        got = await _claim(monkeypatch, company, _PERIODS[name], branch)
        same = _same_period(grain, _PERIODS[name], CONFIRM_DAY)
        assert (got != _REFUSED) == (every or same), f"bare Confirm x {name} gave {got}"
    if every:
        return
    if carried_later and grain != "none":
        with pytest.raises(Refused) as refused:
            update_sequence(company, "invoice", confirm=True, branch=branch, latest=CONFIRM_DAY)
        assert refused.value.detail["message_key"] == "documents.err_numbering_latest_held"
    latest = max(carried_day, CONFIRM_DAY)
    update_sequence(company, "invoice", confirm=True, branch=branch, latest=latest)
    named = []
    for name in later:
        day = _PERIODS[name]
        got = await _claim(monkeypatch, company, day, branch)
        after = day.year > latest.year if grain == "yearly" else (day.year, day.month) > (latest.year, latest.month)
        if after:
            # A period no counter names starts at 1, and the next document of it continues.
            earlier = [_PERIODS[n] for n in later if _PERIODS[n] < day and _same_period(grain, _PERIODS[n], day)]
            assert int(got.rsplit("-", 1)[1]) == 1 + len(earlier), f"{name} after the latest period named gave {got}"
        elif _same_period(grain, day, CONFIRM_DAY) or any(_same_period(grain, d, day) for d in named):
            assert got != _REFUSED
        else:
            assert got == _REFUSED, f"{name}, up to the latest period named, gave {got}"
            named.append(day)
            update_sequence(company, "invoice", confirm=True, next_num=CARRIED if _same_period(grain, day, carried_day) else 1,
                            day=day, branch=branch)
            assert await _claim(monkeypatch, company, day, branch) != _REFUSED


@pytest.mark.parametrize("kind", ["own", "branch"])
async def test_the_latest_period_named_most_recently_is_the_one_in_force(monkeypatch, kind):
    """A later statement of the latest period the authority's record has numbers in replaces an
    earlier one, so a narrower statement holds the periods it no longer covers. A latest period is
    checked against the series once the call is saved: a period the same call confirms with a
    next number above 1 refuses an earlier one; with next number 1 it does not."""
    from celerp.accounting_roles import Refused
    from celerp_docs.sequences import update_sequence

    branch = "b1" if kind == "branch" else None
    company = _restored_company(kind, "monthly")
    jan, feb, mar = dt.date(2027, 1, 2), dt.date(2027, 2, 3), dt.date(2027, 3, 4)
    # One call names 2026/12 as the latest period and confirms 2027/02 with next number 5.
    with pytest.raises(Refused) as refused:
        update_sequence(company, "invoice", confirm=True, next_num=5, day=feb, branch=branch, latest=CONFIRM_DAY)
    assert refused.value.detail["message_key"] == "documents.err_numbering_latest_held"
    assert refused.value.detail["params"]["period"] == "2027/02"
    assert await _claim(monkeypatch, company, jan, branch) == _REFUSED, "a refused confirmation was saved"
    # Next number 1 in 2027/02 says the authority holds none there: 2026/12 stands as the latest.
    update_sequence(company, "invoice", confirm=True, next_num=1, day=feb, branch=branch, latest=CONFIRM_DAY)
    assert await _numbers(monkeypatch, company, jan, branch) == [1, 2]
    # The authority's record then shows a number in 2027/02: the narrower statement replaces 2026/12.
    company = _restored_company(kind, "monthly")
    update_sequence(company, "invoice", confirm=True, branch=branch, latest=CONFIRM_DAY)
    update_sequence(company, "invoice", confirm=True, next_num=3, day=feb, branch=branch, latest=feb)
    assert await _claim(monkeypatch, company, jan, branch) == _REFUSED, "2027/01 is no longer covered"
    assert await _numbers(monkeypatch, company, feb, branch) == [3, 4]
    assert await _numbers(monkeypatch, company, mar, branch) == [1, 2]
    update_sequence(company, "invoice", confirm=True, next_num=1, day=jan, branch=branch)
    assert await _numbers(monkeypatch, company, jan, branch) == [1, 2]


@pytest.mark.parametrize("grains", [("yearly", "monthly"), ("monthly", "yearly")])
async def test_a_latest_period_named_after_a_pattern_change_covers_the_periods_after_it(monkeypatch, grains):
    """The latest period named under the new pattern replaces the one named under the old, so
    the periods after it keep numbering."""
    from celerp_docs.sequences import update_sequence

    before, after = grains
    company = _restored_company("own", before)
    update_sequence(company, "invoice", confirm=True, latest=CONFIRM_DAY)
    update_sequence(company, "invoice", pattern=_GRAINS[after])
    update_sequence(company, "invoice", confirm=True, latest=CONFIRM_DAY)
    nxt = _PERIODS["later_1"] if after == "monthly" else _PERIODS["later_13"]
    assert await _numbers(monkeypatch, company, nxt, None) == [1, 2]


def test_a_branch_the_type_numbers_no_series_for_is_refused():
    from celerp.accounting_roles import Refused
    from celerp_docs.sequences import update_sequence

    with pytest.raises(Refused):
        update_sequence(_restored_company(), "invoice", confirm=True, branch="b2")


# The Numbering page confirms every series and period the refusal can name.
async def _page_confirm(real_client, ui_client, copy, form: dict):
    async def listing(_tok):
        return (await real_client.get("/docs/sequences", headers=copy["headers"])).json()

    async def save(_tok, doc_type, data):
        r = await real_client.patch(f"/docs/sequences/{doc_type}", headers=copy["headers"], json=data)
        if r.status_code >= 400:
            from ui.api_client import APIError
            raise APIError(r.status_code, r.json()["detail"])
        return r.json()

    ui_client.cookies.update(_authed(copy["tok"]))
    with patch("ui.api_client.get_company", new=AsyncMock(return_value={"current_role": "owner", "settings": {}})), \
         patch("ui.api_client.get_doc_sequences", new=AsyncMock(side_effect=listing)), \
         patch("ui.api_client.patch_doc_sequence", new=AsyncMock(side_effect=save)):
        page = await ui_client.post("/settings/numbering/invoice/confirm", data=form, headers={"HX-Request": "true"})
    assert page.status_code == 200 and "cell-error" not in page.text, page.text
    return page


@pytest.mark.parametrize("case", ["shown_number", "older_period", "branch_series"])
async def test_the_numbering_page_confirms_every_series_and_period_the_refusal_names(
        real_engine, real_client, ui_client, zz_modules, data_dir, case):
    """A current backup (taken after the last accepted number), restored as a new company. The shown
    next number is right, so the page confirms it unchanged; an older period the copy holds no counter
    for is confirmed with its date and next number; a branch's own series is confirmed by naming it."""
    auth = await _governed_company(real_engine, real_client)
    if case == "branch_series":
        r = await real_client.patch("/docs/sequences/invoice", headers=auth["headers"],
                                    json={"branch_series": {auth["branch_id"]: "{PREFIX}-B1-{YY}{MM}-{####}"}})
        assert r.status_code == 200, r.text
    today = business_today(None)  # the company sets no timezone: its business day is UTC's
    older = (today.replace(day=1) - dt.timedelta(days=1)).replace(day=3)
    _, r = await _issue(real_client, auth)
    assert r.status_code == 200, r.text
    await _run()
    copy = await _copy(real_engine, real_client, auth, await download(real_client, auth["tok"]))
    draft = await _dated(real_client, copy, older if case == "older_period" else today)
    assert _unconfirmed(await post(real_client, copy, f"/docs/{draft}/finalize"))

    page = await _page_confirm(real_client, ui_client, copy, {"branch": "", "day": "", "next": ""}
                               if case != "branch_series" else {"branch": auth["branch_id"], "day": "", "next": ""})
    if case == "older_period":
        assert _unconfirmed(await post(real_client, copy, f"/docs/{draft}/finalize"))
        await _page_confirm(real_client, ui_client, copy, {"branch": "", "day": older.isoformat(), "next": "1"})
    r = await post(real_client, copy, f"/docs/{draft}/finalize")
    assert r.status_code == 200 and r.json().get("issuing"), r.text
    assert "data-numbering-type" in page.text


RETURN = "/tax-returns/303/2026-3T"
# File or Amend of a period that ended before the restore is refused until the person confirms the
# restored records match the authority's; a confirmation given before the records changed is stale.
RECONCILE, STALE = "tax_return.err_reconcile", "tax_return.err_reconcile_stale"


async def _return_copy(real_engine, real_client, auth, backup: bytes | None = None, country: str = "zzES") -> dict:
    """The company's backup (``backup``, else one taken now) restored as a new company that uses
    the ``country`` module again."""
    backup = backup if backup is not None else await download(real_client, auth["tok"])
    r = await restore(real_client, auth["tok"], backup, mode="new_company")
    assert r.status_code == 201, r.text
    return await _using(real_engine, real_client, await _as(real_engine, auth, r.json()["company_id"]), country)


async def _using(real_engine, real_client, company: dict, country: str = "zzES") -> dict:
    """``company``, written from a copy, using the ``country`` module again with its credential stored."""
    assert (await store_credential(real_client, company, COUNTRY_MODULE[country])).status_code == 200
    async with maker(real_engine)() as s:
        await s.execute(text(
            "UPDATE companies SET settings = jsonb_set(settings::jsonb, '{enabled_modules}', "
            "(settings::jsonb -> 'enabled_modules') || CAST(:m AS jsonb))::json WHERE id=:c"),
            {"m": json.dumps([COUNTRY_MODULE[country]]), "c": company["company_id"]})
        await s.commit()
    return company


async def _prepared(real_client, auth) -> str:
    r = await post(real_client, auth, f"{RETURN}/prepare")
    assert r.status_code == 200, r.text
    return r.json()["digest"]


async def test_two_filings_of_one_period_at_once_send_one_original(real_engine, real_client, zz_modules, data_dir,
                                                                   _authority):
    """Two filings of one return period sent at the same moment under different request keys: the
    company row lock lets one through, the other is refused because the period is already filed,
    and the authority receives one original."""
    import asyncio

    import celerp_l10n_zzes.compliance as zzes

    auth = await _governed_company(real_engine, real_client, "zzES")
    digest = await _prepared(real_client, auth)
    zzes.CALLS.clear()
    responses = await asyncio.gather(*(post(real_client, auth, f"{RETURN}/file",
                                            {"idempotency_key": uuid.uuid4().hex, "digest": digest}) for _ in range(2)))
    await _run(24 * 60 + 1)
    filed = [r for r in responses if r.status_code == 200]
    refused = [r for r in responses if _refused(r, "tax_return.err_overlap")]
    assert (len(filed), len(refused)) == (1, 1), [(r.status_code, r.text[:200]) for r in responses]
    assert len([c for c in zzes.CALLS if c[0] == "send"]) == 1, zzes.CALLS


@pytest.mark.parametrize("answer", ["rejected", "none", "accepted", "amendment unanswered"])
async def test_restored_return_stands_only_as_the_authority_accepted_it(real_engine, real_client, zz_modules,
                                                                        data_dir, _authority, answer):
    """A tax return in a backup restored as a new company stands as the authority answered it. A
    filing the authority rejected comes back as never filed, with nothing to amend. A filing the
    authority accepted stays filed with the authority's ids. A filing or an amendment the authority
    never answered may be held by it all the same: the copy carries it as its own submission
    awaiting the answer, and nothing sends it, until an admin records the answer. The period ended
    before the restore, so the authority may also hold a submission made after the backup: the copy
    files and amends nothing, before or after the answer, until the person confirms the authority's
    records match the ones the return shows."""
    import celerp_l10n_zzes.compliance as zzes

    auth = await _governed_company(real_engine, real_client, "zzES")
    zzes.SCRIPT.update({"send": "rejected"} if answer == "rejected" else {})
    try:
        r = await post(real_client, auth, f"{RETURN}/file", {"idempotency_key": uuid.uuid4().hex, "digest": await _prepared(real_client, auth)})
        assert r.status_code == 200 and r.json()["operation_id"], r.text
        if answer != "none":
            assert await _run() == 1
    finally:
        zzes.SCRIPT.clear()
    amendment = {"reason": "A late invoice"}
    if answer == "amendment unanswered":
        r = await post(real_client, auth, f"{RETURN}/amend", {"idempotency_key": uuid.uuid4().hex, **amendment, "digest": await _prepared(real_client, auth)})
        assert r.status_code == 200 and r.json()["operation_id"], r.text
    unanswered = r.json()["operation_id"]
    source = (await real_client.get(RETURN, headers=auth["headers"])).json()
    copy = await _return_copy(real_engine, real_client, auth)

    restored = (await real_client.get(RETURN, headers=copy["headers"])).json()
    assert restored["recovery"]["fingerprint"], restored
    request = {"idempotency_key": uuid.uuid4().hex, **amendment, "digest": await _prepared(real_client, copy)}
    file_again = {"idempotency_key": uuid.uuid4().hex, "digest": request["digest"]}
    carried = []
    if answer == "rejected":
        assert (restored["status"], restored["submitted"], restored["filed"]) == ("prepared", False, None), restored
        r = await post(real_client, copy, f"{RETURN}/amend", request)
        assert _refused(r, "tax_return.err_nothing_filed"), r.text
        r = await post(real_client, copy, f"{RETURN}/file", file_again)
    elif answer == "accepted":
        ids = source["filed"]["authority"]["ids"]
        assert ids and source["filed"]["authority"]["state"] == "accepted", source
        assert (restored["status"], restored["submitted"], restored["amendments"]) == ("filed", True, []), restored
        assert restored["authority"]["state"] == "accepted" and restored["authority"]["ids"] == ids, restored
        assert _refused(await post(real_client, copy, f"{RETURN}/file", file_again), RECONCILE)
        assert await _sent_by(real_engine, copy["company_id"]) == 0
        r = await post(real_client, copy, f"{RETURN}/amend", request)
    else:
        status = "filed" if answer == "none" else "amended"
        newest = restored["filed"] if answer == "none" else restored["amendments"][-1]
        op = newest["operation_id"]
        assert (restored["status"], restored["submitted"], restored["restored_from"]) == (status, True, unanswered), restored
        assert op != unanswered and "authority" not in newest, restored
        rows = await _ops(real_engine, copy["company_id"])
        assert [(o.operation_id, o.state, o.record_hash) for o in rows] == [(op, "outcome_unknown", None)], rows
        assert _refused(await post(real_client, copy, f"{RETURN}/file", file_again), RECONCILE)
        assert _refused(await post(real_client, copy, f"{RETURN}/amend", request), RECONCILE)
        await _run(24 * 60 + 1)
        # The source's own submission is sent under its own id; the copy's is neither sent nor queried.
        assert [c for c in zzes.CALLS if c[1] == op] == [] and any(c[1] == unanswered for c in zzes.CALLS)
        assert [(o.operation_id, o.state) for o in await _ops(real_engine, copy["company_id"])] == [(op, "outcome_unknown")]
        state = "rejected" if answer == "none" else "accepted"
        r = await post(real_client, copy, f"/compliance/operations/{op}/outcome", {"state": state, "reference": "AUTH-1"})
        assert r.status_code == 200, r.text
        carried = [op]
        # The answer settles the carried submission, not what the authority received after the backup.
        r = await post(real_client, copy, f"{RETURN}/{'file' if answer == 'none' else 'amend'}",
                       file_again if answer == "none" else request)
    assert _refused(r, RECONCILE), r.text
    async with maker(real_engine)() as s:
        sent = await operations.for_document(s, uuid.UUID(copy["company_id"]), "tax_return:303:2026-3T")
    assert [o.operation_id for o in sent] == carried, "the copy sends nothing for a period that ended before its restore"


# The return view's conditions that each name a step to correct the figures before filing.
_REMEDIABLE = {"overlap": {"overlap": "2026-2T"}, "in_flight": {"in_flight": ["INV-1"]},
               "unclassified": {"unclassified": [{"doc_id": "d", "line_index": 0}]},
               "unreconciled": {"unreconciled": [{"account": "2120"}]}, "unboxed": {"unboxed": [{"code": "x"}]}}


def _hidden_in(page: str, name: str) -> str | None:
    """The value of the record form's hidden field ``name`` on a return page, None when absent."""
    import html
    import re

    form = re.search(r'<form[^>]*hx-post="[^"]*/record".*?</form>', page, re.S).group(0)
    found = re.search(rf'<input type="hidden" name="{name}" value="([^"]*)"', form)
    return html.unescape(found.group(1)) if found else None


def _submit_form(actions: str, path: str) -> bool:
    return f'hx-post="{path}/file"' in actions or f'hx-post="{path}/amend"' in actions


async def _filed_then_copied(real_engine, real_client, submitted: bool) -> tuple[dict, dict]:
    """A company whose return was sent (accepted when ``submitted``, else rejected), then its
    backup restored as a new company: the source and the copy."""
    import celerp_l10n_zzes.compliance as zzes

    auth = await _governed_company(real_engine, real_client, "zzES")
    zzes.SCRIPT.update({} if submitted else {"send": "rejected"})
    try:
        r = await post(real_client, auth, f"{RETURN}/file", {"idempotency_key": uuid.uuid4().hex,
                                                             "digest": await _prepared(real_client, auth)})
        assert r.status_code == 200 and await _run() == 1, r.text
    finally:
        zzes.SCRIPT.clear()
    return auth, await _return_copy(real_engine, real_client, auth)


_PAGE = f"/reports/tax-returns{RETURN.removeprefix('/tax-returns')}"


def _shows(text: str, html: str) -> bool:
    """``text`` appears in ``html``, its apostrophes written either way."""
    import html as markup

    return markup.escape(text, quote=False) in html or markup.escape(text) in html


@pytest.mark.parametrize("submitted", [False, True])
async def test_a_restored_return_asks_the_person_to_check_the_authority_then_files_from_the_page(
        real_engine, real_client, zz_modules, data_dir, _authority, submitted):
    """A restored company's return of a period that ended before the restore explains, on the
    return page, that the authority may hold a submission the copy does not and that the old
    installation must stop filing, beside whatever the return lists to correct. Mark filed or
    Amend stays on the page with a box the person ticks once the authority's records match;
    Prepare, Export and the record form for a submission made elsewhere stay too, and an
    unanswered submission links to its answer in Operations. Sending the form unticked is
    refused with nothing opened, sent, posted or locked; ticked, the same form goes through and
    sends one submission. The source company's page asks nothing of this."""
    import celerp_l10n_zzes.compliance as zzes
    from fasthtml.common import Div, to_xml

    from celerp.compliance import OPERATIONS_PATH
    from ui.i18n import t
    from ui.routes.tax_returns import _actions, _next_line, _recovery_panel, _return_section

    auth, copy = await _filed_then_copied(real_engine, real_client, submitted)
    view = (await real_client.get(RETURN, headers=copy["headers"])).json()
    recovery = view["recovery"]
    assert recovery and recovery["made"] and view["refusal"] is None, view
    explained = t("tax_return.recovery_made", day=recovery["made"])
    tick = f'name="reconciled" value="{recovery["fingerprint"]}"'

    section = to_xml(_return_section(view, "EUR", []))
    assert _shows(explained, section) and _shows(_next_line(view), section), section
    for name, condition in {"none": {}, **_REMEDIABLE}.items():
        shown = {**view, **condition}
        section = to_xml(Div(_recovery_panel(shown), _actions(shown)))
        assert _shows(explained, section) and _next_line(shown) != explained, name
        assert tick in section, name
        assert f"{_PAGE}/prepare" in section and f"{_PAGE}/export" in section, name
        assert f'hx-post="{_PAGE}/record"' in section, name
    waiting = {**view, "authority": {"state": "outcome_unknown", "operation": "op", "ids": {}, "message": None}}
    assert f"{OPERATIONS_PATH}?state=outcome_unknown" in to_xml(_return_section(waiting, "EUR", []))

    page = await ui(copy, "GET", _PAGE)
    assert page.status_code == 200 and _shows(explained, page.text) and tick in page.text, page.text[-3000:]
    assert _submit_form(page.text, _PAGE) and f'hx-post="{_PAGE}/record"' in page.text
    source = await ui(auth, "GET", _PAGE)
    assert source.status_code == 200 and _submit_form(source.text, _PAGE), source.text[-3000:]
    assert 'name="reconciled"' not in source.text and f"{_PAGE}/record" not in source.text

    zzes.CALLS.clear()
    cid = copy["company_id"]
    before = (await _ops(real_engine, cid), await _journal(real_engine, cid), await _lock(real_engine, cid))
    action = "amend" if submitted else "file"
    form = {"idempotency_key": uuid.uuid4().hex, "digest": await _prepared(real_client, copy),
            **({"reason": "Corrected"} if submitted else {})}
    refused = await ui(copy, "POST", f"{_PAGE}/{action}", data=form)
    assert refused.status_code == 409, refused.text
    await _run(24 * 60 + 1)
    assert (await _ops(real_engine, cid), await _journal(real_engine, cid), await _lock(real_engine, cid)) == before
    assert not [c for c in zzes.CALLS if c[0] == "send"], zzes.CALLS

    done = await ui(copy, "POST", f"{_PAGE}/{action}", data={**form, "reconciled": recovery["fingerprint"]})
    assert done.status_code == 200, done.text[-3000:]
    await _run(24 * 60 + 1)
    assert len([c for c in zzes.CALLS if c[0] == "send"]) == 1, zzes.CALLS
    after = (await real_client.get(RETURN, headers=copy["headers"])).json()
    assert after["submitted"] and len(after["amendments"]) == int(submitted), after


@pytest.mark.parametrize("submitted", [False, True])
async def test_a_restored_return_records_a_submission_made_elsewhere_from_the_page(
        real_engine, real_client, zz_modules, data_dir, _authority, submitted):
    """The record form on a restored company's return page records a filing (nothing stands)
    or an amendment of the newest submission (one stands) the person made with the authority
    elsewhere, with the box figures they submitted: nothing is sent and no journal entry is
    made, the figures are kept as typed, and the page that comes back offers Amend, never
    another Mark filed. A form with a row left without its box is refused first, writing nothing."""
    from decimal import Decimal

    import celerp_l10n_zzes.compliance as zzes
    from ui.i18n import english, t

    _, copy = await _filed_then_copied(real_engine, real_client, submitted)
    cid = copy["company_id"]
    view = (await real_client.get(RETURN, headers=copy["headers"])).json()
    page = await ui(copy, "GET", _PAGE)
    assert f'hx-post="{_PAGE}/record"' in page.text, page.text[-3000:]
    assert view["boxes"] and all(f'value="{b["box"]}"' in page.text for b in view["boxes"]), view["boxes"]
    typed = {"base": [str(b["base"]) for b in view["boxes"]], "tax": ["1.00", *[str(b["tax"]) for b in view["boxes"][1:]]]}

    zzes.CALLS.clear()
    entries = await _journal(real_engine, cid)
    shown = {name: _hidden_in(page.text, name) for name in ("kind", "reconciled", "amends")}
    assert shown == {"kind": "amended" if submitted else "filed", "reconciled": view["recovery"]["fingerprint"],
                     "amends": view["recovery"]["accepted"] if submitted else None}, shown
    form = {"idempotency_key": uuid.uuid4().hex, "submitted_on": business_today(None).isoformat(),
            "reference": "AEAT-PAGE", "outcome": "accepted",
            "box": [b["box"] for b in view["boxes"]], "label": [b["label"] for b in view["boxes"]], **typed,
            **{k: v for k, v in shown.items() if v is not None}}
    r = await ui(copy, "POST", f"{_PAGE}/record", data={**form, "box": ["", *form["box"][1:]]})
    with english():
        incomplete = t("tax_return.err_record_rows")
    assert r.status_code == 422 and r.text == incomplete, r.text
    assert await _ops(real_engine, cid) == [] and await _journal(real_engine, cid) == entries
    assert (await real_client.get(RETURN, headers=copy["headers"])).json()["submitted"] == submitted
    r = await ui(copy, "POST", f"{_PAGE}/record", data=form)
    assert r.status_code == 200, r.text
    if not submitted:
        # The rejected filing the copy holds has no identifier and other figures, so this may be
        # it: the page asks which submission is recorded, writing nothing; the person says another.
        assert 'name="target" value="new"' in r.text and f'hx-post="{_PAGE}/amend"' not in r.text, r.text[-3000:]
        assert await _ops(real_engine, cid) == [] and await _journal(real_engine, cid) == entries
        r = await ui(copy, "POST", f"{_PAGE}/record", data={**form, "target": "new"})
        assert r.status_code == 200, r.text
    assert f'hx-post="{_PAGE}/amend"' in r.text and f'hx-post="{_PAGE}/file"' not in r.text, r.text[-3000:]
    await _run(24 * 60 + 1)
    assert not [c for c in zzes.CALLS if c[0] == "send"] and await _journal(real_engine, cid) == entries
    after = (await real_client.get(RETURN, headers=copy["headers"])).json()
    recorded = (after["amendments"] or [after["filed"]])[-1]
    assert after["submitted"] and len(after["amendments"]) == int(submitted), after
    assert recorded["external"]["reference"] == "AEAT-PAGE", recorded
    kept = {b["box"]: Decimal(str(b["tax"])) for b in recorded["boxes"]}
    assert kept[view["boxes"][0]["box"]] == Decimal("1.00"), recorded["boxes"]


@pytest.mark.parametrize("answer", ["none", "amendment unanswered"])
async def test_a_return_copied_twice_carries_the_unanswered_submission_once(real_engine, real_client, zz_modules,
                                                                           data_dir, _authority, answer):
    """A filing or an amendment the authority never answered, in a backup of a copy restored as
    a new company: the second copy carries it once, naming the source company's submission where
    the answer can be looked up, files and amends nothing before the person confirms the records
    and sends nothing until an admin records the answer, and the companies before it keep their own records."""
    import celerp_l10n_zzes.compliance as zzes

    auth = await _governed_company(real_engine, real_client, "zzES")
    r = await post(real_client, auth, f"{RETURN}/file", {"idempotency_key": uuid.uuid4().hex, "digest": await _prepared(real_client, auth)})
    assert r.status_code == 200, r.text
    amendment = {"reason": "A late invoice"}
    if answer == "amendment unanswered":
        assert await _run() == 1
        r = await post(real_client, auth, f"{RETURN}/amend", {"idempotency_key": uuid.uuid4().hex, **amendment, "digest": await _prepared(real_client, auth)})
        assert r.status_code == 200, r.text
    unanswered = r.json()["operation_id"]
    first = await _return_copy(real_engine, real_client, auth)
    copy = await _return_copy(real_engine, real_client, first)
    before = {c: await _ops(real_engine, c) for c in (auth["company_id"], first["company_id"])}

    restored = (await real_client.get(RETURN, headers=copy["headers"])).json()
    newest = restored["filed"] if answer == "none" else restored["amendments"][-1]
    op = newest["operation_id"]
    assert (restored["submitted"], restored["restored_from"]) == (True, unanswered), restored
    assert op not in {o.operation_id for rows in before.values() for o in rows}, restored
    assert [(o.operation_id, o.state, o.record_hash) for o in await _ops(real_engine, copy["company_id"])] == [
        (op, "outcome_unknown", None)]
    request = {"idempotency_key": uuid.uuid4().hex, **amendment, "digest": await _prepared(real_client, copy)}
    assert _refused(await post(real_client, copy, f"{RETURN}/file", {"idempotency_key": uuid.uuid4().hex, "digest": request["digest"]}),
                    RECONCILE)
    assert _refused(await post(real_client, copy, f"{RETURN}/amend", request), RECONCILE)
    zzes.CALLS.clear()
    await _run(24 * 60 + 1)
    assert [c for c in zzes.CALLS if c[1] == op] == []
    r = await post(real_client, copy, f"/compliance/operations/{op}/outcome", {"state": "accepted", "reference": "AUTH-1"})
    assert r.status_code == 200, r.text
    assert (await real_client.get(RETURN, headers=copy["headers"])).json()["submitted"] is True
    assert {c: [o for o in await _ops(real_engine, c) if o.operation_id != unanswered] for c in before} == {
        c: [o for o in rows if o.operation_id != unanswered] for c, rows in before.items()}, "the copies before it keep their records"


async def _accepted_submission(real_client, auth, action: str) -> str:
    """A filing (``action`` "file") or an amendment ("amend") of RETURN the authority accepted."""
    body = {"idempotency_key": uuid.uuid4().hex, "digest": await _prepared(real_client, auth)}
    r = await post(real_client, auth, f"{RETURN}/{action}", {**body, **({"reason": "A late invoice"} if action == "amend" else {})})
    assert r.status_code == 200 and r.json()["operation_id"], r.text
    assert await _run() == 1
    return r.json()["operation_id"]


async def _lock(real_engine, company_id) -> str | None:
    async with real_engine.connect() as c:
        return (await c.execute(text("SELECT settings::jsonb ->> 'lock_date' FROM companies WHERE id=:c"),
                                {"c": company_id})).scalar_one()


@pytest.mark.parametrize("case", ["filing unanswered", "amendment unanswered", "copied twice", "accepted",
                                  "rejected", "system recovery"])
async def test_a_submission_sent_again_after_a_restore_answers_the_one_it_made_and_sends_nothing(
        tmp_path, monkeypatch, real_engine, real_client, zz_modules, data_dir, _authority, case):
    """The request of a filing or an amendment made before the backup, sent again unchanged to the
    restored company: it is that submission, answered with the restored company's own operation
    carrying it (none where the copy holds no operation for it: the authority answered it, or
    rejected it and the copy has nothing filed), and nothing is opened, recorded,
    locked or sent. The same key with another request is refused as a reused key, and a new
    request is refused until the person confirms the restored records match the authority's."""
    import celerp_l10n_zzes.compliance as zzes

    system = case == "system recovery"
    if system:
        from test_system_recovery_exact import _Recovery, _set_enabled
        _set_enabled(["celerp-inventory"])
        (tmp_path / "installation").mkdir()
        _Recovery(tmp_path / "installation", monkeypatch, real_database=True)
    auth = await _governed_company(real_engine, real_client, "zzES")
    action = "amend" if case == "amendment unanswered" else "file"
    if action == "amend":
        await _accepted_submission(real_client, auth, "file")
    body = {"idempotency_key": uuid.uuid4().hex, "digest": await _prepared(real_client, auth),
            **({"reason": "A late invoice"} if action == "amend" else {})}
    r = await post(real_client, auth, f"{RETURN}/{action}", body)
    assert r.status_code == 200 and r.json()["operation_id"], r.text
    if case in ("accepted", "rejected"):
        zzes.SCRIPT.update({"send": "rejected"} if case == "rejected" else {})
        try:
            assert await _run() == 1
        finally:
            zzes.SCRIPT.clear()
    if system:
        from test_system_recovery_exact import released_migration_history

        from celerp.services import backup_export, backup_import
        with released_migration_history():
            source = await backup_export.export_full()
            try:
                result = await backup_import.run_recovery(source)
                assert result.ok is True, result.error
            finally:
                source.unlink(missing_ok=True)
        company = await _as(real_engine, auth, auth["company_id"])
    else:
        company = await _return_copy(real_engine, real_client, auth)
        if case == "copied twice":
            company = await _return_copy(real_engine, real_client, company)
    cid = company["company_id"]
    # The source company's own submission is still sent under its own id.
    theirs = set() if system else {o.operation_id for o in await _ops(real_engine, auth["company_id"])}
    zzes.CALLS.clear()
    before = (await _ops(real_engine, cid), await _entries(real_engine, cid), await _lock(real_engine, cid))
    view = (await real_client.get(RETURN, headers=company["headers"])).json()
    shown = ((view.get("filed") or {}) if action == "file" else view["amendments"][-1]).get("operation_id")
    carried = shown if shown in {o.operation_id for o in before[0]} else None
    assert (carried is None) == (case in ("accepted", "rejected")), (view, before[0])

    replies = [await post(real_client, company, f"{RETURN}/{action}", body) for _ in range(2)]
    assert [x.status_code for x in replies] == [200, 200], [x.text[:300] for x in replies]
    assert replies[0].json() == replies[1].json() and replies[0].json()["operation_id"] == carried, (
        replies[0].json()["operation_id"], carried, [o.operation_id for o in before[0]])
    other = {**body, **({"reason": "Another reason"} if action == "amend" else {"digest": "0" * 64})}
    assert _refused(await post(real_client, company, f"{RETURN}/{action}", other), "request.key_reused")
    fresh = {**body, "idempotency_key": uuid.uuid4().hex, "digest": await _prepared(real_client, company)}
    assert _refused(await post(real_client, company, f"{RETURN}/{action}", fresh), RECONCILE)
    await _run(24 * 60 + 1)
    after = (await _ops(real_engine, cid), await _entries(real_engine, cid), await _lock(real_engine, cid))
    sent = [c for c in zzes.CALLS if c[0] == "send" and c[1] not in theirs]
    assert after[1:] == before[1:] and not sent, (before, after, zzes.CALLS)
    assert [o.operation_id for o in after[0]] == [o.operation_id for o in before[0]]


@pytest.mark.parametrize("restored", ["system recovery", "new company"])
@pytest.mark.parametrize("after_backup", ["original", "amendment"])
async def test_a_submission_accepted_after_the_backup_is_not_contradicted_from_the_restored_company(
        tmp_path, monkeypatch, code_config, real_engine, real_client, zz_modules, data_dir, _authority,
        restored, after_backup):
    """The same taxpayer recovered from a backup taken before the authority accepted the return's
    original filing (or its amendment): the restored company does not hold that submission, so
    it sends no original filing (or amendment citing the stale accepted submission) for the
    period until the person confirms the authority's records match the ones the return shows:
    nothing is opened, sent or locked, the refusal carries what to reconcile, and the return
    shows the action as available once confirmed."""
    import celerp_l10n_zzes.compliance as zzes
    from test_system_recovery_exact import _Recovery, _set_enabled, released_migration_history

    from celerp.services import backup_export, backup_import

    system = restored == "system recovery"
    if system:
        _set_enabled(["celerp-inventory"])
        (tmp_path / "installation").mkdir()
        _Recovery(tmp_path / "installation", monkeypatch, real_database=True)
    auth = await _governed_company(real_engine, real_client, "zzES")
    action = "amend" if after_backup == "amendment" else "file"
    if action == "amend":
        await _accepted_submission(real_client, auth, "file")
    with released_migration_history():
        source = await backup_export.export_full() if system else None
        backup = None if system else await download(real_client, auth["tok"])
        try:
            late = await _accepted_submission(real_client, auth, action)
            if system:
                result = await backup_import.run_recovery(source)
                assert result.ok is True, result.error
        finally:
            if system:
                source.unlink(missing_ok=True)
    company = (await _as(real_engine, auth, auth["company_id"]) if system
               else await _return_copy(real_engine, real_client, auth, backup))
    zzes.CALLS.clear()
    before = await _ops(real_engine, company["company_id"])
    lock = await _lock(real_engine, company["company_id"])

    view = (await real_client.get(RETURN, headers=company["headers"])).json()
    body = {"idempotency_key": uuid.uuid4().hex, "digest": await _prepared(real_client, company)}
    body = {**body, **({"reason": "Again"} if action == "amend" else {})}
    r = await post(real_client, company, f"{RETURN}/{action}", body)
    again = await post(real_client, company, f"{RETURN}/{action}", body)
    await _run(24 * 60 + 1)
    sent = [c for c in zzes.CALLS if c[0] == "send"]
    assert _refused(r, RECONCILE), (r.status_code, r.text[:300], view.get("authority"), late, len(sent))
    assert (again.status_code, again.json()) == (409, r.json())
    assert view["fileable" if action == "file" else "amendable"] is True and view["refusal"] is None, view
    assert r.json()["detail"]["recovery"] == view["recovery"], (r.json()["detail"], view["recovery"])
    assert await _ops(real_engine, company["company_id"]) == before and sent == [], sent
    assert await _lock(real_engine, company["company_id"]) == lock


# The tax numbers of return 303's held period 2026-3T (it ends 2026-09-30), the day after it
# and the restore day (None: the day the copy was restored).
NIF, NEXT_NIF, OTHER_NIF = "B76543210", "A58818501", "B12345674"
PERIOD_START, AFTER_PERIOD = "2026-07-01", "2026-10-01"
_NIF_CASES = {
    # case: (the list the backup holds, the list the copy saves after the restore, held)
    "restored again": ([(NIF, None)], None, True),
    "later period": ([(NIF, None)], None, False),
    "change before the backup": ([(NIF, None), (NEXT_NIF, AFTER_PERIOD)], None, True),
    "second number from the restore day": ([(NIF, None)], [(NIF, None), (NEXT_NIF, "restore day")], True),
    "label corrected": ([(NIF, None)], [(NIF, None, "Head office")], True),
    "another taxpayer": ([(NIF, None)], [(OTHER_NIF, None)], True),
    "another taxpayer for the period": ([(NIF, None)], [(NIF, None), (OTHER_NIF, PERIOD_START)], True),
    "number in lower case": ([(NIF, None)], [(NIF.lower(), None)], True),
    "number with a separator": ([(NIF, None)], [(NIF[0] + "-" + NIF[1:], None)], True),
    "number with a space": ([(NIF, None)], [(NIF[0] + " " + NIF[1:], None)], True),
    "number with the country prefix": ([(NIF, None)], [("ES" + NIF, None)], True),
    "corrected digit": ([(NIF, None)], [(NIF[:-1] + "1", None)], True),
    "module off": ([(NIF, None)], None, True),
    "first number entered after the restore": ([], [(NIF, None)], True),
    "another taxpayer from inside the period": ([(NIF, None)], [(NIF, None), (OTHER_NIF, "2026-08-15")], True),
    "number dated past the period": ([(NIF, None)], [(NIF, AFTER_PERIOD)], True),
}


def _nif_rows(rows, restore_day: str | None = None) -> list[dict]:
    return [{"scheme": "es-nif", "number": number, "label": (extra or [""])[0],
             "valid_from": restore_day if day == "restore day" else day} for number, day, *extra in rows]


@pytest.mark.parametrize("case", list(_NIF_CASES))
async def test_a_restore_holds_only_the_ended_periods_of_the_taxpayer_it_brought_back(
        real_engine, real_client, zz_modules, data_dir, _authority, case):
    """A company restored from a backup files no return period that ended before the restore
    until the person confirms the authority's records, whatever tax numbers it saves afterwards: the same number in another spelling, a corrected
    digit, a corrected label, another taxpayer (throughout the period, from inside it or from
    the restore day), a first number entered only after the restore or a number dated past the
    period all leave it needing that confirmation, as does a number changed before the backup,
    and a restore of a backup of that copy needs it again. With the return's module turned off the period is refused
    for that first and nothing is sent. A period ending on the restore day or later files as any
    company does: one original goes to the authority."""
    import celerp_l10n_zzes.compliance as zzes
    from l10n_b_support import company_tax_ids, settings

    backup_rows, saved, held = _NIF_CASES[case]
    auth = await _governed_company(real_engine, real_client, "zzES")
    assert (await company_tax_ids(real_client, auth, _nif_rows(backup_rows))).status_code == 200
    company = await _return_copy(real_engine, real_client, auth)
    if case == "restored again":
        company = await _return_copy(real_engine, real_client, company)
    elif case == "later period":
        async with maker(real_engine)() as s:
            await s.execute(text(
                "UPDATE companies SET settings = jsonb_set(settings::jsonb, '{returns_held,before}', "
                "'\"2026-09-30\"')::json WHERE id=:c"), {"c": company["company_id"]})
            await s.commit()
    elif saved is not None:
        restore_day = business_today((await settings(real_client, company)).get("timezone")).isoformat()
        assert (await company_tax_ids(real_client, company, _nif_rows(saved, restore_day))).status_code == 200
    digest = None
    if case == "module off":  # prepare, like every action, is refused once the module is off
        from celerp.modules import slots
        digest = await _prepared(real_client, company)
        slots.unregister_module(COUNTRY_MODULE["zzES"])
    zzes.CALLS.clear()
    view = (await real_client.get(RETURN, headers=company["headers"])).json()
    body = {"idempotency_key": uuid.uuid4().hex, "digest": digest or await _prepared(real_client, company)}
    r = await post(real_client, company, f"{RETURN}/file", body)
    await _run(24 * 60 + 1)
    sent = [c for c in zzes.CALLS if c[0] == "send"]
    assert r.status_code == (409 if held else 200), r.text[:300]
    assert not held or case == "module off" or _refused(r, RECONCILE), r.text[:300]  # module off: refused for that first
    assert bool(view["recovery"]) is held, view["recovery"]
    assert view["fileable"] is (case != "module off"), view["refusal"]
    assert len(sent) == (0 if held else 1), sent


@pytest.mark.parametrize("case", ["number in lower case", "another taxpayer"])
async def test_a_restore_holds_the_amendment_of_an_accepted_period_whatever_number_is_saved(
        real_engine, real_client, zz_modules, data_dir, _authority, case):
    """A period the authority accepted before the backup, in a company restored from it: whatever
    tax number is saved after the restore, the period is not amended from the copy until the person
    confirms the authority's records and nothing is sent; the return shows what to reconcile."""
    import celerp_l10n_zzes.compliance as zzes
    from l10n_b_support import company_tax_ids, settings

    auth = await _governed_company(real_engine, real_client, "zzES")
    assert (await company_tax_ids(real_client, auth, _nif_rows([(NIF, None)]))).status_code == 200
    await _accepted_submission(real_client, auth, "file")
    company = await _return_copy(real_engine, real_client, auth)
    restore_day = business_today((await settings(real_client, company)).get("timezone")).isoformat()
    saved = _NIF_CASES[case][1]
    assert (await company_tax_ids(real_client, company, _nif_rows(saved, restore_day))).status_code == 200
    zzes.CALLS.clear()
    view = (await real_client.get(RETURN, headers=company["headers"])).json()
    body = {"idempotency_key": uuid.uuid4().hex, "reason": "A late invoice", "digest": await _prepared(real_client, company)}
    r = await post(real_client, company, f"{RETURN}/amend", body)
    await _run(24 * 60 + 1)
    assert _refused(r, RECONCILE), r.text[:300]
    assert view["amendable"] is True and r.json()["detail"]["recovery"] == view["recovery"], view
    assert [c for c in zzes.CALLS if c[0] == "send"] == []


async def _held_stamp(real_engine, company_id) -> dict | None:
    async with real_engine.connect() as c:
        return (await c.execute(text("SELECT settings::jsonb -> 'returns_held' FROM companies WHERE id=:c"),
                                {"c": company_id})).scalar_one()


def _current_quarter(today: dt.date) -> str:
    return f"{today.year}-{(today.month - 1) // 3 + 1}T"


# case: (return filed, refusal); the period ended before the restore unless named otherwise.
_WRITTEN_CASES = {
    "replaced": (RETURN, RECONCILE),
    "books changed": (RETURN, RECONCILE),
    "timezone changed": (RETURN, RECONCILE),
    "manual return": ("/tax-returns/2550Q/2026-Q3", RECONCILE),
    "unfinished period": (None, "tax_return.err_not_ended"),
}


@pytest.mark.parametrize("case", list(_WRITTEN_CASES))
async def test_a_company_written_from_a_copy_files_no_ended_period_unconfirmed_whatever_route_wrote_it(
        real_engine, real_client, zz_modules, data_dir, _authority, case):
    """A company replaced by its own backup needs the person's confirmation of the authority's
    records to file its ended return periods, as a restored copy does; a books or timezone change
    saved afterwards removes that need from none of them and moves no restore day; a return filed
    by hand (no authority transport) needs it the same; a period still running on the restore is
    refused as not ended, not filed early. A refused filing leaves the
    company's operations, ledger, period lock and the authority untouched."""
    import celerp_l10n_zzes.compliance as zzes
    from l10n_b_support import company_tax_ids, settings

    path, refusal = _WRITTEN_CASES[case]
    auth_country = "zzPH" if case == "manual return" else "zzES"
    auth = await _governed_company(real_engine, real_client, auth_country)
    if auth_country == "zzES":
        assert (await company_tax_ids(real_client, auth, _nif_rows([(NIF, None)]))).status_code == 200
    if case == "replaced":
        preview = (await read(real_client, auth["tok"], await download(real_client, auth["tok"]))).json()
        r = await real_client.post("/company-backups/replace", headers=auth["headers"], json={
            "upload_token": preview["upload_token"], "mode": "settings",
            "plan_fingerprint": preview["plan_fingerprint"], "company_name": "InvariantCo"})
        assert r.status_code == 200 and r.json()["outcome"] == "replaced", r.text
        company = await _using(real_engine, real_client, await _as(real_engine, auth, r.json()["company_id"]))
    else:
        company = await _return_copy(real_engine, real_client, auth, country=auth_country)
    stamp = await _held_stamp(real_engine, company["company_id"])
    restore_day = business_today((await settings(real_client, company)).get("timezone"))
    assert stamp["before"] == restore_day.isoformat() and len(stamp["generation"]) == 32, stamp
    if case == "books changed":
        r = await real_client.patch("/companies/me/books", headers=company["headers"], json={"fiscal_year_start": "04-01"})
        assert r.status_code == 200, r.text
    elif case == "timezone changed":
        r = await real_client.patch("/companies/me", headers=company["headers"],
                                    json={"settings": {"timezone": "Pacific/Kiritimati"}})
        assert r.status_code == 200, r.text
    assert await _held_stamp(real_engine, company["company_id"]) == stamp
    path = path or f"/tax-returns/303/{_current_quarter(restore_day)}"
    prepared = await post(real_client, company, f"{path}/prepare")
    assert prepared.status_code == 200, prepared.text
    before = (await _ops(real_engine, company["company_id"]), await _entries(real_engine, company["company_id"]),
              await _lock(real_engine, company["company_id"]))
    zzes.CALLS.clear()
    view = (await real_client.get(path, headers=company["headers"])).json()
    r = await post(real_client, company, f"{path}/file",
                   {"idempotency_key": uuid.uuid4().hex, "digest": prepared.json()["digest"]})
    await _run(24 * 60 + 1)
    assert _refused(r, refusal), r.text[:300]
    held = refusal == RECONCILE
    assert view["fileable"] is held and bool(view["recovery"]) is held, (view["refusal"], view["recovery"])
    assert held or view["refusal"]["message_key"] == refusal, view["refusal"]
    assert [c for c in zzes.CALLS if c[0] == "send"] == []
    assert (await _ops(real_engine, company["company_id"]), await _entries(real_engine, company["company_id"]),
            await _lock(real_engine, company["company_id"])) == before


@pytest.mark.parametrize("kind", ["invoice", "void"])
async def test_installation_recovery_sends_nothing_the_backup_held_unsent(
        tmp_path, monkeypatch, code_config, real_engine, real_client, zz_modules, data_dir, _authority, kind):
    """System Recovery from a backup taken while an issue or a cancellation waited to be sent:
    the installation sent it after the backup and the authority answered, but the recovered
    database holds it unsent again. The authority may hold it, so the recovered installation
    neither sends it again nor numbers anything for it: it waits with no answer until an admin
    records the authority's answer, which settles it as any answer. An operation the backup
    holds as sent is still queried under its own identity."""
    from test_system_recovery_exact import _Recovery, _set_enabled, released_migration_history

    from celerp.services import backup_export, backup_import

    _set_enabled(["celerp-inventory"])
    (tmp_path / "installation").mkdir()
    _Recovery(tmp_path / "installation", monkeypatch, real_database=True)
    auth = await _governed_company(real_engine, real_client)
    _authority.SCRIPT.update({"send": "timeout", "query": "timeout"})
    asked = await _sending(real_client, auth)
    await _run()
    asked_op = (await get(real_client, auth, asked))["legal_facts"]["issuing"]
    _authority.SCRIPT.clear()
    if kind == "invoice":
        doc_id = await _sending(real_client, auth)
        op = (await get(real_client, auth, doc_id))["legal_facts"]["issuing"]
    else:
        doc_id, op = await _in_flight(real_client, auth, "void")
        _authority.SCRIPT["cancel"] = "cancelled"
    held = await get(real_client, auth, doc_id)
    with released_migration_history():
        source = await backup_export.export_full()
        try:
            await _run()
            assert [c[1] for c in _authority.CALLS if c[1] == op] == [op], "the source sent it after the backup"
            result = await backup_import.run_recovery(source)
        finally:
            source.unlink(missing_ok=True)
    assert result.ok is True, result.error
    calls = len(_authority.CALLS)

    await _run(operations.RETRY_MINUTES[0] + 1)
    assert [c[1] for c in _authority.CALLS[calls:]] == [asked_op], "only the operation the backup held as sent is queried"
    async with maker(real_engine)() as s:
        assert (await operations.newest(s, uuid.UUID(str(auth["company_id"])), op)).state == "outcome_unknown"
    owner = await _as(real_engine, auth, auth["company_id"])
    recovered = await get(real_client, owner, doc_id)
    assert (recovered["status"], recovered["legal_facts"]["number"]) == (held["status"], held["legal_facts"]["number"]), recovered
    assert recovered["legal_facts"].get("outcome_unknown") is True, recovered
    r = await post(real_client, owner, f"/compliance/operations/{op}/outcome", {"state": "accepted", "reference": "AUTH-1"})
    assert r.status_code == 200, r.text
    answered = await get(real_client, owner, doc_id)
    assert answered["status"] == ("void" if kind == "void" else answered["status"]) and answered["status"] != "draft", answered
    assert answered["legal_facts"].get("outcome_unknown") is None, answered


async def test_system_recovery_holds_governed_numbering_until_confirmed(
        tmp_path, monkeypatch, code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    """System Recovery from a backup taken before the newest governed invoice was accepted: the
    recovered installation holds the backup's counters, so like a restored copy it gives no
    governed number until a person confirms the series against the authority's record; once
    confirmed it continues from the confirmed number with no gap and no reuse. A series no
    authority governs numbers on as before. A confirmation the backup itself holds (the company was
    restored and confirmed before it was taken) vouched for that earlier state and is not carried.
    The recovered company is the installation's own, not one brought from elsewhere: its chart and
    its connectors' directions are read as before."""
    from test_system_recovery_exact import _Recovery, _set_enabled, released_migration_history

    from celerp.accounting_roles import chart_from_elsewhere
    from celerp.models.company import Company
    from celerp.services import backup_export, backup_import
    from celerp.services.company_settings import NUMBERING_CONFIRMED
    from celerp.services.company_lock import locked_company

    async def settings(company_id) -> dict:
        async with maker(real_engine)() as s:
            return dict((await s.get(Company, uuid.UUID(str(company_id)))).settings or {})

    _set_enabled(["celerp-inventory"])
    (tmp_path / "installation").mkdir()
    _Recovery(tmp_path / "installation", monkeypatch, real_database=True)
    auth = await _governed_company(real_engine, real_client)
    first = await _sending(real_client, auth)
    await _run()
    async with maker(real_engine)() as s:
        company = await locked_company(s, auth["company_id"])
        company.settings = {**company.settings, NUMBERING_CONFIRMED: {}}
        await s.commit()
    r = await real_client.patch("/docs/sequences/invoice", headers=auth["headers"], json={"confirm": True, "day": ISSUE})
    assert r.status_code == 200, r.text
    with released_migration_history():
        source = await backup_export.export_full()
        try:
            lost = await _sending(real_client, auth)
            await _run()
            accepted = (await get(real_client, auth, lost))["legal_facts"]["number"]
            result = await backup_import.run_recovery(source)
        finally:
            source.unlink(missing_ok=True)
    assert result.ok is True, result.error
    owner = await _as(real_engine, auth, auth["company_id"])
    assert (await get(real_client, owner, first))["legal_facts"]["number"] != accepted
    recovered = await settings(auth["company_id"])
    assert recovered[NUMBERING_CONFIRMED] == {} and not chart_from_elsewhere(recovered)
    assert "restored_backup" not in recovered, "connectors take the directions of the company's own"

    calls = len(_authority.CALLS)
    draft, r = await _issue(real_client, owner)
    assert _unconfirmed(r), r.text
    await _run()
    assert len(_authority.CALLS) == calls, "nothing is sent for a number the series has not confirmed"
    assert not (await get(real_client, owner, draft)).get("legal_facts")
    quote = await doc(real_client, owner, "quotation", [line(100.0)])
    assert (await get(real_client, owner, quote)).get("ref_id"), "a series no authority governs numbers on"

    prefix, _, digits = accepted.rpartition("-")
    r = await real_client.patch("/docs/sequences/invoice", headers=owner["headers"],
                                json={"confirm": True, "next": int(digits) + 1, "day": ISSUE})
    assert r.status_code == 200, r.text
    r = await post(real_client, owner, f"/docs/{draft}/finalize")
    assert r.status_code == 200 and r.json().get("issuing"), r.text
    await _run()
    issued = (await get(real_client, owner, draft))["legal_facts"]["number"]
    assert issued == f"{prefix}-{int(digits) + 1:0{len(digits)}d}", (accepted, issued)


async def test_nothing_is_sent_while_a_recovery_pauses_writes(real_engine, real_client, zz_modules, data_dir, _authority):
    """While System Recovery pauses writes the scheduler sends nothing: what the recovery
    restores waiting to be sent is held first (``hold_unsent``), never sent from the old
    database or the new one mid-replacement. Once writes resume it is sent as before."""
    from celerp.services.backup_state import writes_paused

    auth = await _governed_company(real_engine, real_client)
    await _sending(real_client, auth)
    calls = len(_authority.CALLS)
    with writes_paused():
        assert await _run() == 0
    assert len(_authority.CALLS) == calls, "nothing is sent while writes are paused"
    assert await _run() == 1


@pytest.mark.parametrize("latest", ["oct", "feb"])
async def test_a_financial_year_s_months_are_ordered_as_the_calendar_runs(monkeypatch, latest):
    """A financial-year pattern with a month and no year keys each month inside its financial
    year: in an April year, January 2027 comes after October 2026. Naming October as the latest
    period the authority's record has numbers in is refused while the copy holds a counter in
    January; naming February covers March and holds December until it is confirmed, and the
    Numbering page shows January as the latest period the copy has numbers in."""
    from celerp.accounting_roles import Refused
    from celerp.models.company import Company
    from celerp_docs.sequences import _confirmations, update_sequence

    oct_, nov, dec, jan, feb, mar = (dt.date(2026, 10, 5), dt.date(2026, 11, 5), dt.date(2026, 12, 5),
                                     dt.date(2027, 1, 5), dt.date(2027, 2, 5), dt.date(2027, 3, 5))
    company = Company(id="c1", settings={"timezone": "UTC", "fiscal_year_start": "04-01", "sequences": {
        "invoice": {"prefix": "INV", "pattern": "{PREFIX}-{FY}{MM}-{####}"}}})
    update_sequence(company, "invoice", next_num=20, day=oct_)
    update_sequence(company, "invoice", next_num=5, day=jan)
    company.settings = {**company.settings, "numbering_confirmed": {}}
    monkeypatch.setattr("celerp_docs.sequences.business_today", lambda tz=None: oct_)
    monkeypatch.setattr("celerp_docs.sequences.governed", lambda settings, doc_type: True)
    shown = _confirmations(company.settings, "invoice", "invoice")[0]
    assert shown["latest_held"].endswith("/01"), shown["latest_held"]
    if latest == "oct":
        with pytest.raises(Refused) as refused:
            update_sequence(company, "invoice", confirm=True, latest=oct_)
        assert refused.value.detail["params"]["period"].endswith("/01")
        assert await _claim(monkeypatch, company, nov, None) == _REFUSED
        return
    update_sequence(company, "invoice", confirm=True, latest=feb)
    assert await _claim(monkeypatch, company, mar, None) != _REFUSED
    assert await _claim(monkeypatch, company, dec, None) == _REFUSED


@pytest.mark.parametrize("change", ["set", "moved"])
async def test_an_authority_range_set_or_moved_after_a_restore_numbers_only_after_its_own_confirmation(
        monkeypatch, change):
    """An authority range counts one counter in every period, so the confirmation that covers
    it is one made with that range in force, naming the next number the authority's record
    shows in it. A range set on a series confirmed period by period, or one moved to start
    elsewhere after its confirmation, gives no number until it is confirmed; the Numbering page
    shows it unconfirmed until then."""
    from celerp_docs.sequences import _confirmations, update_sequence

    company = _restored_company("range" if change == "moved" else "own")
    update_sequence(company, "invoice", confirm=True)
    if change == "moved":
        assert await _claim(monkeypatch, company, CONFIRM_DAY, None) != _REFUSED, "the confirmed range"
    moved = {"invoice": {**_RANGE["invoice"], "from": 50, "to": 90}}
    update_sequence(company, "invoice", authority_range=moved)
    assert await _claim(monkeypatch, company, CONFIRM_DAY, None) == _REFUSED, "the new range gave a number unconfirmed"
    assert _confirmations(company.settings, "invoice", "invoice")[0]["periods"] is None
    update_sequence(company, "invoice", confirm=True, next_num=53)
    assert await _numbers(monkeypatch, company, CONFIRM_DAY, None) == [53, 54]


@pytest.mark.parametrize("between", ["removed", "removed and confirmed without it", "moved elsewhere"])
async def test_an_authority_range_set_again_after_a_restore_gives_no_number_it_may_have_given(monkeypatch, between):
    """The authority's record holds 2026-100 to 2026-119, which the copy never saw, so the person
    confirmed 120 as next. The range is taken off in January and set again: its count ended with
    it, so a number dated in December waits for a new confirmation instead of starting at 100."""
    from celerp_docs.sequences import _confirmations, update_sequence

    december, january = dt.date(2026, 12, 31), dt.date(2027, 1, 1)
    rng = {"invoice": {"from": 100, "to": 199, "expires": "2099-12-31", "reference": "R"}}
    company = _restored_company("own")
    update_sequence(company, "invoice", pattern="{YYYY}-{###}", authority_range=rng, day=dt.date(2026, 1, 1),
                    next_num=120, confirm=True)
    if between == "moved elsewhere":
        update_sequence(company, "invoice", day=january,
                        authority_range={"invoice": {**rng["invoice"], "from": 300, "to": 399}})
    else:
        update_sequence(company, "invoice", authority_range={}, day=january, confirm="confirmed" in between)
    update_sequence(company, "invoice", authority_range=rng, day=january)
    assert await _claim(monkeypatch, company, december, None) == _REFUSED
    assert _confirmations(company.settings, "invoice", "invoice")[0]["periods"] is None
    update_sequence(company, "invoice", next_num=120, confirm=True, day=january)
    assert await _numbers(monkeypatch, company, december, None) == ["2026-120", "2026-121"]


async def test_a_latest_period_named_while_a_range_is_set_is_checked_against_the_periods_held(monkeypatch):
    """Naming the latest period the authority's record has numbers in, while the series holds an
    authority range, is refused when the series holds a counter in a later period, as without a
    range, so removing the range later leaves that period held until its own confirmation."""
    from celerp.accounting_roles import Refused
    from celerp_docs.sequences import update_sequence

    later = _PERIODS["later_1"]
    company = _restored_company("own", carried_day=later)
    update_sequence(company, "invoice", authority_range=_RANGE)
    with pytest.raises(Refused) as refused:
        update_sequence(company, "invoice", confirm=True, latest=_PERIODS["older"])
    assert refused.value.detail["message_key"] == "documents.err_numbering_latest_held"
    update_sequence(company, "invoice", authority_range={})
    assert await _claim(monkeypatch, company, later, None) == _REFUSED


# A latest period named attests the authority's record in the numbering frame it was named in:
# what the period key reads (sequences._frame): the pattern's period tokens and, for a
# financial-year pattern, the financial year's start month and the country pack's calendar. Each
# change of frame (pattern kind at the same depth and back, year depth, the financial year's start
# moved, a country whose pack names another calendar) with a counter held in the period: before,
# at and after the latest period, every period of the new frame is held until a confirmation in it
# names its own latest, whose later periods it then covers.
_FRAMES = {
    "calendar month to financial-year month": ("{PREFIX}-{YY}{MM}-{####}", "{PREFIX}-{FY}{MM}-{####}", {}),
    "financial-year month to calendar month": ("{PREFIX}-{FY}{MM}-{####}", "{PREFIX}-{YY}{MM}-{####}", {}),
    "calendar year to financial year": ("{PREFIX}-{YY}-{####}", "{PREFIX}-{FY}-{####}", {}),
    "financial year to calendar year": ("{PREFIX}-{FYYY}-{####}", "{PREFIX}-{YYYY}-{####}", {}),
    "calendar day to financial-year day": ("{PREFIX}-{YY}{MM}{DD}-{####}", "{PREFIX}-{FY}{MM}{DD}-{####}", {}),
    "financial year start moved": ("{PREFIX}-{FY}{MM}-{####}", "{PREFIX}-{FY}{MM}-{####}",
                                   {"fiscal_year_start": "07-01"}),
    "country pack calendar changed": ("{PREFIX}-{FY}{MM}-{####}", "{PREFIX}-{FY}{MM}-{####}",
                                      {"localization": {"country": "zzET"}}),
}
_LATEST = dt.date(2026, 10, 15)
_AROUND = {"before": dt.date(2026, 8, 10), "at": dt.date(2026, 10, 20), "after": dt.date(2027, 1, 10)}
_PACKS = {"zzGR": {"calendar": "gregorian"}, "zzET": {"calendar": "ethiopian"}}


def _framed(monkeypatch, pattern: str):
    """A restored copy numbering invoices with ``pattern``, on a Gregorian country pack."""
    from types import SimpleNamespace

    import celerp.localization as localization
    from celerp.services.company_settings import NUMBERING_CONFIRMED

    monkeypatch.setattr(localization, "packs", lambda: _PACKS)
    return SimpleNamespace(id=None, settings={
        "fiscal_year_start": "04-01", "timezone": "UTC", "localization": {"country": "zzGR"},
        NUMBERING_CONFIRMED: {}, "sequences": {"invoice": {"pattern": pattern}}})


def _change_frame(company, change: str) -> None:
    from celerp_docs.sequences import update_sequence

    old, new, settings = _FRAMES[change]
    company.settings.update(settings)
    if new != old:
        update_sequence(company, "invoice", pattern=new)


def _held(company, day: dt.date) -> bool:
    from celerp_docs import sequences as s

    series, _on, period, _n = s._counter(company.settings, "invoice", day, None)
    return s._unconfirmed(company.settings, series, period)


def test_the_frame_grid_changes_every_input_the_period_key_reads(monkeypatch):
    """Every input of the frame the primitive reads is changed by a cell of the grid."""
    from celerp_docs import sequences as s

    used = {t for old, new, _ in _FRAMES.values() for p in (old, new) for t in s._PATTERN_TOKENS - {"PREFIX"} if f"{{{t}}}" in p}
    assert used == s._PATTERN_TOKENS - {"PREFIX"} and {t.strip("{}") for t in s._FY_TOKENS} <= used, used
    inputs, changed = set(), set()
    for change, (old, new, _) in _FRAMES.items():
        company = _framed(monkeypatch, old)
        before = s._frame(company.settings, old)
        _change_frame(company, change)
        after = s._frame(company.settings, new)
        inputs |= {*before, *after}
        changed |= {k for k in before.keys() & after.keys() if before[k] != after[k]}
    assert changed == inputs, f"frame inputs no cell changes: {inputs - changed}"


@pytest.mark.parametrize("when", list(_AROUND))
@pytest.mark.parametrize("change", list(_FRAMES))
def test_a_latest_period_covers_only_periods_of_its_own_numbering_frame(monkeypatch, change, when):
    from celerp_docs import sequences as s

    monkeypatch.setattr(s, "governed", lambda settings, doc_type: True)
    company = _framed(monkeypatch, _FRAMES[change][0])
    s.update_sequence(company, "invoice", next_num=5, day=_LATEST)  # the copy holds a counter there
    s.update_sequence(company, "invoice", confirm=True, day=_LATEST, latest=_LATEST)
    assert not _held(company, dt.date(2027, 6, 1)), "the same frame covers its later periods"
    _change_frame(company, change)
    day = _AROUND[when]
    s.update_sequence(company, "invoice", next_num=5, day=day)  # and one in the period, in the new frame
    assert _held(company, day), f"{change}: {day} covered by a latest named in another frame"
    assert _held(company, dt.date(2027, 6, 1)), f"{change}: a later period covered across frames"
    row = s._confirmations(company.settings, "invoice", "invoice")[0]
    assert row["after"] is None, f"{change}: the page shows a latest of another frame in force"
    assert row["latest_held"] == s._counter(company.settings, "invoice", day, None)[2], row
    # A confirmation in the new frame that names no latest keeps the earlier latest in its own
    # frame: the period it confirms is covered, the later ones stay held.
    s.update_sequence(company, "invoice", confirm=True, day=dt.date(2027, 6, 1))
    assert not _held(company, dt.date(2027, 6, 1)) and _held(company, dt.date(2028, 6, 1)), change
    # A confirmation in the new frame names its own latest: its later periods are covered, the
    # period it names and the ones before it stay held.
    s.update_sequence(company, "invoice", confirm=True, day=dt.date(2027, 6, 1), next_num=5,
                      latest=dt.date(2027, 6, 1))
    named = s._counter(company.settings, "invoice", dt.date(2027, 6, 1), None)[2]
    assert not _held(company, dt.date(2028, 6, 1))
    assert _held(company, day) == (row["latest_held"] != named), f"{change}: {day} beside the period named"


def test_a_latest_period_stored_without_its_frame_covers_nothing(monkeypatch):
    from celerp.services.company_settings import NUMBERING_CONFIRMED

    company = _framed(monkeypatch, "{PREFIX}-{YY}{MM}-{####}")
    company.settings[NUMBERING_CONFIRMED] = {"invoice": {"periods": ["2026/10"], "after": "2026/10", "range": None}}
    assert not _held(company, dt.date(2026, 10, 20))
    assert _held(company, dt.date(2027, 6, 1)), "a latest period with no frame covered a later period"


@pytest.mark.parametrize("change", list(_FRAMES))
def test_a_counter_of_another_frame_does_not_refuse_a_latest_named_in_this_one(monkeypatch, change):
    """The copy's counter in a later period of the old frame names no period of the new one, so a
    latest named in the new frame before it is accepted; a number of the new frame that reads as
    one the copy gave in the old frame is refused where it is claimed
    (test_a_number_of_the_new_frame_that_reads_as_one_the_copy_holds_is_refused)."""
    from celerp_docs import sequences as s

    company = _framed(monkeypatch, _FRAMES[change][0])
    s.update_sequence(company, "invoice", next_num=5, day=dt.date(2027, 3, 10))
    _change_frame(company, change)
    s.update_sequence(company, "invoice", confirm=True, day=dt.date(2026, 12, 1), latest=dt.date(2026, 12, 1))
    assert not _held(company, dt.date(2028, 6, 1)), change


async def test_a_number_of_the_new_frame_that_reads_as_one_the_copy_holds_is_refused(monkeypatch, session):
    """Calendar 2601 (January 2026) and financial-year 26 month 01 (January 2027 in an April year)
    read the same: once the copy names a latest period in the new frame, the number it would give in
    January 2027 is the one its January 2026 invoice holds, and claiming it is refused naming that
    number, with nothing stored under it twice."""
    import uuid as _uuid

    from fastapi import HTTPException
    from sqlalchemy import func, select

    from celerp.models.company import Company
    from celerp.models.projections import Projection
    from celerp_docs import sequences as s

    company_id = _uuid.uuid4()
    session.add(Company(id=company_id, name="FrameCo", slug=f"frame-{company_id.hex[:8]}", settings={}))
    await session.flush()
    session.add(Projection(entity_id=f"doc:{_uuid.uuid4()}", company_id=company_id, entity_type="doc", version=1,
                           state={"doc_type": "invoice", "doc_number": "INV-2601-0001", "ref_id": "INV-2601-0001"},
                           updated_at=dt.datetime.now(dt.timezone.utc)))
    await session.commit()
    company = _framed(monkeypatch, "{PREFIX}-{YY}{MM}-{####}")
    company.id = company_id
    monkeypatch.setattr(s, "governed", lambda settings, doc_type: True)
    s.update_sequence(company, "invoice", next_num=2, day=dt.date(2026, 1, 10))
    _change_frame(company, "calendar month to financial-year month")
    s.update_sequence(company, "invoice", confirm=True, day=dt.date(2026, 12, 1), latest=dt.date(2026, 12, 1))
    assert not _held(company, dt.date(2027, 1, 10))
    with pytest.raises(HTTPException) as refused:
        await s.claim_number(session, company, "invoice", dt.date(2027, 1, 10))
    assert refused.value.detail["message_key"] == "documents.err_doc_number_taken", refused.value.detail
    assert refused.value.detail["params"]["number"] == "INV-2601-0001", refused.value.detail
    await session.rollback()
    held = (await session.execute(select(func.count()).select_from(Projection).where(
        Projection.company_id == company_id, Projection.state["doc_number"].as_string() == "INV-2601-0001"))).scalar_one()
    assert held == 1


# -- Recovery: a restored company confirms its records inside File and Amend, and records a
# submission it made elsewhere -----------------------------------------------------------------

MANUAL_RETURN = "/tax-returns/2550Q/2026-Q3"


async def _prepared_at(real_client, auth, path: str) -> str:
    r = await post(real_client, auth, f"{path}/prepare")
    assert r.status_code == 200, r.text
    return r.json()["digest"]


async def _recovery(real_client, company, path: str = RETURN) -> dict:
    """What the return page shows a restored company to reconcile: the backup or restore day and
    the fingerprint a confirmation names."""
    view = (await real_client.get(path, headers=company["headers"])).json()
    assert view.get("recovery") and view["recovery"].get("fingerprint"), sorted(view)
    return view["recovery"]


async def _submission(real_client, company, action: str, path: str = RETURN, **extra):
    body = {"idempotency_key": uuid.uuid4().hex, "digest": await _prepared_at(real_client, company, path), **extra}
    return body, await post(real_client, company, f"{path}/{action}",
                            {**body, **({"reason": "A late invoice"} if action == "amend" else {})})


def _answered(r) -> tuple:
    """The submission a filing, amendment or record answers: what the return stores and the operation."""
    body = r.json()
    return body["filed"], body["amendments"], body["operation_id"]


async def _cites(real_engine, company_id) -> dict | None:
    """What the company's newest return operation sent says it amends (``accepted``)."""
    async with real_engine.connect() as c:
        row = (await c.execute(text(
            "SELECT request FROM statutory_operations WHERE company_id=:c AND series LIKE 'return:%' "
            "AND request IS NOT NULL ORDER BY id DESC LIMIT 1"), {"c": company_id})).scalar_one()
    return json.loads(row)["accepted"]


@pytest.mark.parametrize("country,path", [("zzES", RETURN), ("zzPH", MANUAL_RETURN)], ids=["electronic", "manual"])
async def test_a_restored_company_files_an_unfiled_period_once_its_records_are_confirmed(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country, path):
    """A routine move to another installation: the backup holds no filing of an ended period. The
    return names what to reconcile and stays fileable; a filing without the confirmation is
    refused with nothing written, and with the fingerprint shown it files as any company does,
    once, the confirmation kept on the filing itself. A retry under the same key answers the same
    filing; a reused key with another confirmation is no second filing."""
    import celerp_l10n_zzes.compliance as zzes

    auth = await _governed_company(real_engine, real_client, country)
    company = await _return_copy(real_engine, real_client, auth, country=country)
    recovery = await _recovery(real_client, company, path)
    view = (await real_client.get(path, headers=company["headers"])).json()
    assert view["fileable"] is True and view["refusal"] is None, view["refusal"]
    zzes.CALLS.clear()
    before, entries = await _ops(real_engine, company["company_id"]), await _journal(real_engine, company["company_id"])

    _, r = await _submission(real_client, company, "file", path)
    assert _refused(r, RECONCILE), r.text[:300]
    assert await _ops(real_engine, company["company_id"]) == before
    assert await _lock(real_engine, company["company_id"]) is None

    body, r = await _submission(real_client, company, "file", path, reconciled=recovery["fingerprint"])
    assert r.status_code == 200, r.text[:300]
    again = await post(real_client, company, f"{path}/file", body)
    other = await post(real_client, company, f"{path}/file", {**body, "reconciled": "0" * 64})
    await _run(24 * 60 + 1)
    assert (again.status_code, _answered(again)) == (200, _answered(r))
    assert other.status_code != 200 or _answered(other) == _answered(r), other.text[:300]
    filed = (await real_client.get(path, headers=company["headers"])).json()["filed"]
    assert filed["reconciled"]["fingerprint"] == recovery["fingerprint"], filed
    sent = [c for c in zzes.CALLS if c[0] == "send"]
    assert len(sent) == (1 if country == "zzES" else 0), sent
    operations = {o.operation_id for o in await _ops(real_engine, company["company_id"])}
    assert len(operations) == len({o.operation_id for o in before}) + (1 if country == "zzES" else 0), operations
    assert await _lock(real_engine, company["company_id"]) == "2026-09-30"
    assert await _journal(real_engine, company["company_id"]) == entries


async def test_a_restored_accepted_filing_is_amended_once_confirmed_citing_it(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    """The backup holds the authority's acceptance of the filing: the amendment needs the
    confirmation, then goes to the authority citing that accepted filing."""
    auth = await _governed_company(real_engine, real_client, "zzES")
    accepted = await _accepted_submission(real_client, auth, "file")
    company = await _return_copy(real_engine, real_client, auth)
    recovery = await _recovery(real_client, company)
    before = await _ops(real_engine, company["company_id"])

    _, r = await _submission(real_client, company, "amend")
    assert _refused(r, RECONCILE), r.text[:300]
    assert await _ops(real_engine, company["company_id"]) == before
    _, r = await _submission(real_client, company, "amend", reconciled=recovery["fingerprint"])
    assert r.status_code == 200 and r.json()["operation_id"], r.text[:300]
    assert await _run(24 * 60 + 1) == 1
    assert (await _cites(real_engine, company["company_id"]))["operation_id"] == accepted


@pytest.mark.parametrize("restored", ["system recovery", "new company"])
@pytest.mark.parametrize("after_backup", ["original", "amendment"])
async def test_a_submission_made_after_the_backup_is_recorded_and_the_next_amendment_cites_it(
        tmp_path, monkeypatch, code_config, real_engine, real_client, zz_modules, data_dir, _authority,
        restored, after_backup):
    """The authority accepted a filing (or an amendment) after the backup was taken. The
    restored company records it as made elsewhere: nothing is sent, no journal entry is made, an
    original locks the books as a filing does, an amendment leaves the original standing, and a
    retry of the record answers the same. The next amendment goes out citing the recorded one."""
    import celerp_l10n_zzes.compliance as zzes
    from test_system_recovery_exact import _Recovery, _set_enabled, released_migration_history

    from celerp.services import backup_export, backup_import

    system = restored == "system recovery"
    if system:
        _set_enabled(["celerp-inventory"])
        (tmp_path / "installation").mkdir()
        _Recovery(tmp_path / "installation", monkeypatch, real_database=True)
    auth = await _governed_company(real_engine, real_client, "zzES")
    original = await _accepted_submission(real_client, auth, "file") if after_backup == "amendment" else None
    with released_migration_history():
        source = await backup_export.export_full() if system else None
        backup = None if system else await download(real_client, auth["tok"])
        try:
            await _accepted_submission(real_client, auth, "amend" if original else "file")
            lock = await _lock(real_engine, auth["company_id"])
            if system:
                result = await backup_import.run_recovery(source)
                assert result.ok is True, result.error
        finally:
            if system:
                source.unlink(missing_ok=True)
    company = (await _as(real_engine, auth, auth["company_id"]) if system
               else await _return_copy(real_engine, real_client, auth, backup))
    cid = company["company_id"]
    await _recovery(real_client, company)
    zzes.CALLS.clear()
    entries = await _journal(real_engine, cid)

    body = _recording(await _shown(real_client, company, RETURN), "AEAT-LATE-1")
    assert body["kind"] == ("amended" if original else "filed"), body
    r = await post(real_client, company, f"{RETURN}/record", body)
    assert r.status_code == 200, r.text[:300]
    again = await post(real_client, company, f"{RETURN}/record", body)
    assert (again.status_code, _answered(again)) == (200, _answered(r))
    await _run(24 * 60 + 1)
    assert [c for c in zzes.CALLS if c[0] == "send"] == []
    assert await _journal(real_engine, cid) == entries
    assert await _lock(real_engine, cid) == lock
    view = (await real_client.get(RETURN, headers=company["headers"])).json()
    recorded = view["amendments"][-1] if original else view["filed"]
    assert recorded["external"]["reference"] == "AEAT-LATE-1", recorded
    assert recorded["external"]["outcome"] == "accepted", recorded
    if original:
        assert view["filed"]["operation_id"] == original, view["filed"]

    _, r = await _submission(real_client, company, "amend", reconciled=(await _recovery(real_client, company))["fingerprint"])
    assert r.status_code == 200, r.text[:300]
    assert await _run(24 * 60 + 1) == 1
    assert (await _cites(real_engine, cid))["authority_ids"]["reference"] == "AEAT-LATE-1"


async def test_figures_submitted_elsewhere_are_kept_beside_the_calculated_ones(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    """A submission made elsewhere with figures that differ from the ones calculated now: the
    return keeps the figures as submitted and the calculated ones beside them, claims no digest
    of the current figures, and no journal entry changes."""
    auth = await _governed_company(real_engine, real_client, "zzES")
    company = await _return_copy(real_engine, real_client, auth)
    await _recovery(real_client, company)
    await _prepared(real_client, company)
    calculated = (await real_client.get(RETURN, headers=company["headers"])).json()["boxes"]
    assert calculated, "the return has boxes to differ from"
    submitted = [{"box": b["box"], "label": b["label"], "base": str(D_(b["base"]) + 10), "tax": str(D_(b["tax"]) + 1)}
                 for b in calculated]
    entries = await _journal(real_engine, company["company_id"])
    body = _recording(await _shown(real_client, company, RETURN), "AEAT-ELSEWHERE", boxes=submitted)
    r = await post(real_client, company, f"{RETURN}/record", body)
    assert r.status_code == 200, r.text[:300]
    filed = (await real_client.get(RETURN, headers=company["headers"])).json()["filed"]
    assert [(b["box"], D_(b["base"]), D_(b["tax"])) for b in filed["boxes"]] == \
        [(b["box"], D_(b["base"]), D_(b["tax"])) for b in submitted], filed
    assert [(b["box"], D_(b["base"]), D_(b["tax"])) for b in filed["calculated"]] == \
        [(b["box"], D_(b["base"]), D_(b["tax"])) for b in calculated], filed
    assert not filed.get("digest"), filed
    assert await _journal(real_engine, company["company_id"]) == entries


def D_(value) -> "Decimal":
    from decimal import Decimal

    return Decimal(str(value))


async def test_a_confirmation_never_answers_a_submission_still_waiting_for_the_authority(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    """The backup carries a filing the authority has not answered: confirming the records does
    not let a second filing through; the answer is recorded first, as for any company."""
    import celerp_l10n_zzes.compliance as zzes

    auth = await _governed_company(real_engine, real_client, "zzES")
    _, r = await _submission(real_client, auth, "file")
    assert r.status_code == 200, r.text
    company = await _return_copy(real_engine, real_client, auth)
    recovery = await _recovery(real_client, company)
    zzes.CALLS.clear()
    before = await _ops(real_engine, company["company_id"])
    for action in ("file", "amend"):
        _, r = await _submission(real_client, company, action, reconciled=recovery["fingerprint"])
        assert r.status_code == 409, r.text[:300]
        assert r.json()["detail"]["message_key"] not in (RECONCILE, STALE), r.text[:300]
    await _run(24 * 60 + 1)
    assert await _ops(real_engine, company["company_id"]) == before
    own = {o.operation_id for o in before}
    assert [c for c in zzes.CALLS if c[0] == "send" and c[1] in own] == []


@pytest.mark.parametrize("change", ["another submission", "taxpayer change", "restored again"])
async def test_a_confirmation_given_before_the_records_changed_is_refused_without_effect(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, change):
    """The person confirmed what the page showed, then the records changed: a submission recorded,
    the taxpayer's number changed, or the company restored again. The confirmation no longer
    names what stands, so the filing or amendment is refused and nothing is opened, sent or locked."""
    import celerp_l10n_zzes.compliance as zzes
    from l10n_b_support import company_tax_ids

    auth = await _governed_company(real_engine, real_client, "zzES")
    assert (await company_tax_ids(real_client, auth, _nif_rows([(NIF, None)]))).status_code == 200
    company = await _return_copy(real_engine, real_client, auth)
    seen = (await _recovery(real_client, company))["fingerprint"]
    action = "file"
    if change == "another submission":
        r = await post(real_client, company, f"{RETURN}/record",
                       _recording(await _shown(real_client, company, RETURN), "AEAT-1"))
        assert r.status_code == 200, r.text[:300]
        action = "amend"
    elif change == "taxpayer change":
        assert (await company_tax_ids(real_client, company, _nif_rows([(OTHER_NIF, None)]))).status_code == 200
    else:
        company = await _return_copy(real_engine, real_client, company)
    zzes.CALLS.clear()
    before, lock = await _ops(real_engine, company["company_id"]), await _lock(real_engine, company["company_id"])
    _, r = await _submission(real_client, company, action, reconciled=seen)
    await _run(24 * 60 + 1)
    assert _refused(r, STALE), r.text[:300]
    assert await _ops(real_engine, company["company_id"]) == before
    assert await _lock(real_engine, company["company_id"]) == lock
    assert [c for c in zzes.CALLS if c[0] == "send"] == []


async def test_a_record_is_refused_for_the_wrong_person_company_period_or_submission(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    """A record of a submission made elsewhere is refused, with nothing written, from a company
    that was not restored, by a person who may not manage the accounts, for a return period that
    does not exist, and as an amendment of a submission the return does not hold."""
    auth = await _governed_company(real_engine, real_client, "zzES")
    company = await _return_copy(real_engine, real_client, auth)
    shown = await _shown(real_client, company, RETURN)

    r = await post(real_client, auth, f"{RETURN}/record", _recording(shown, "AEAT-X"))
    assert _refused(r, "tax_return.err_record_unaffected"), r.text[:300]
    r = await post(real_client, company, "/tax-returns/303/2026-9T/record", _recording(shown, "AEAT-X"))
    assert r.status_code in (404, 422), r.text[:300]
    r = await post(real_client, company, f"{RETURN}/record",
                   _recording(shown, "AEAT-X", kind="amended", amends=SUBMISSION + uuid.uuid4().hex))
    assert r.status_code in (409, 422), r.text[:300]
    role = {"c": company["company_id"]}
    async with maker(real_engine)() as s:
        role["r"] = (await s.execute(text("SELECT role FROM user_companies WHERE company_id=:c"), role)).scalar_one()
        await s.execute(text("UPDATE user_companies SET role='viewer' WHERE company_id=:c"), role)
        await s.commit()
        tok = await make_authed_token(s, str(auth["user_id"]), str(company["company_id"]), "viewer")
    viewer = {**company, "tok": tok, "headers": {"Authorization": f"Bearer {tok}"}}
    r = await post(real_client, viewer, f"{RETURN}/record", _recording(shown, "AEAT-X"))
    assert r.status_code == 403, r.text[:300]
    async with maker(real_engine)() as s:
        await s.execute(text("UPDATE user_companies SET role=:r WHERE company_id=:c"), role)
        await s.commit()
    view = (await real_client.get(RETURN, headers=company["headers"])).json()
    assert view["filed"] is None and view["amendments"] == [], view
    assert await _ops(real_engine, company["company_id"]) == []


async def test_a_record_is_refused_without_its_figures_day_or_the_newest_submission(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    """A record of a submission made elsewhere names what to give: the box figures or the
    confirmation that they were the ones shown, a day from the newest submission to today, and,
    for an amendment, the newest submission it amends; each box once. A refused record writes nothing."""
    auth = await _governed_company(real_engine, real_client, "zzES")
    company = await _return_copy(real_engine, real_client, auth)
    await _recovery(real_client, company)
    await _prepared(real_client, company)

    def refused(r, status: int, key: str) -> bool:
        return r.status_code == status and r.json()["detail"]["message_key"] == key

    shown = await _shown(real_client, company, RETURN)
    body = _recording(shown, "AEAT-X")
    body.pop("figures_confirmed")
    r = await post(real_client, company, f"{RETURN}/record", body)
    assert refused(r, 422, "tax_return.err_record_figures"), r.text[:300]
    tomorrow = (business_today(None) + dt.timedelta(days=1)).isoformat()
    r = await post(real_client, company, f"{RETURN}/record", _recording(shown, "AEAT-X", submitted_on=tomorrow))
    assert refused(r, 422, "tax_return.err_record_day"), r.text[:300]
    stated = _stated(shown)
    r = await post(real_client, company, f"{RETURN}/record", _recording(shown, "AEAT-X", boxes=[*stated, stated[0]]))
    assert refused(r, 422, "tax_return.err_record_box_twice"), r.text[:300]
    assert r.json()["detail"]["params"]["box"] == stated[0]["box"], r.text[:300]
    view = (await real_client.get(RETURN, headers=company["headers"])).json()
    assert view["filed"] is None and view["amendments"] == [], view
    assert await _ops(real_engine, company["company_id"]) == []

    r = await post(real_client, company, f"{RETURN}/record", _recording(shown, "AEAT-1"))
    assert r.status_code == 200, r.text[:300]
    filed = r.json()["filed"]
    r = await post(real_client, company, f"{RETURN}/record",
                   _recording(await _shown(real_client, company, RETURN), "AEAT-2",
                              amends=SUBMISSION + uuid.uuid4().hex))
    assert refused(r, 409, "tax_return.err_record_amends"), r.text[:300]
    view = (await real_client.get(RETURN, headers=company["headers"])).json()
    assert view["filed"] == filed and view["amendments"] == [], view


async def test_a_restored_company_prepares_classifies_and_exports_before_any_confirmation(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    """Reconciling is only asked at File and Amend: the return is prepared, read and exported first."""
    auth = await _governed_company(real_engine, real_client, "zzES")
    company = await _return_copy(real_engine, real_client, auth)
    await _recovery(real_client, company)
    await _prepared(real_client, company)
    assert (await real_client.get(f"{RETURN}/export", headers=company["headers"])).status_code == 200


def test_the_assistant_can_never_give_the_records_confirmation():
    """The assistant files with the person's own access, so the server cannot tell its request
    apart: the confirmation is left out of what the assistant can send to File and Amend."""
    from test_helpers import real_agent_app

    from celerp.ai import tools as ai_tools
    from celerp.routers.tax_returns import Amend, Submission

    assert all("reconciled" in m.model_fields for m in (Submission, Amend)), "File and Amend take a confirmation"
    caps = ai_tools.compile_agent_capabilities(real_agent_app(), {}, "owner", caller_gates=frozenset())
    submit = [c for c in caps.values() if c["path"].endswith(("/file", "/amend")) and "/tax-returns/" in c["path"]]
    assert len(submit) == 2, [c["path"] for c in caps.values() if "/tax-returns/" in c["path"]]
    for cap in submit:
        body = cap["tool"]["function"]["parameters"]["properties"]["body"]
        assert "reconciled" not in body.get("properties", {}), cap["path"]


# Where a recorded submission stands with the authority, whichever way the answer was written:
# zzES 303 has a return transport (the record opens an operation at the stated answer), zzPH 2550Q
# is filed by hand (the answer is kept only on the submission). A recorded filing stands iff the
# authority accepted it; a rejected one is filed again, never amended; a rejected amendment leaves
# the accepted filing standing. The page shows the stated answer, read through ``_authority``.
_ANSWER_GRID = [(country, path, "filed", outcome, again)
                for country, path in (("zzES", RETURN), ("zzPH", MANUAL_RETURN))
                for outcome in ("accepted", "rejected") for again in (False, True)] + [
               ("zzPH", MANUAL_RETURN, "amended", outcome, again)
               for outcome in ("accepted", "rejected") for again in (False, True)]


async def _recorded_company(real_engine, real_client, country: str) -> dict:
    auth = await _governed_company(real_engine, real_client, country)
    if country == "zzES":
        from l10n_b_support import company_tax_ids
        assert (await company_tax_ids(real_client, auth, _nif_rows([(NIF, None)]))).status_code == 200
    return await _return_copy(real_engine, real_client, auth, country=country)


@pytest.mark.parametrize("country,path,kind,outcome,again", _ANSWER_GRID,
                         ids=[f"{c}-{k}-{o}{'-restored' if a else ''}" for c, _, k, o, a in _ANSWER_GRID])
async def test_a_recorded_submission_stands_as_the_authority_answered_it(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country, path, kind, outcome, again):
    """Recorded, then (``again``) the company restored from its own backup: the view, File, Amend
    and Record all read the answer the person stated, and only an accepted filing moves the lock."""
    company = await _recorded_company(real_engine, real_client, country)
    cid = company["company_id"]
    await _prepared_at(real_client, company, path)
    if kind == "amended":
        await _recorded(real_client, company, path, "REF-0")
    lock = await _lock(real_engine, cid)
    r = await post(real_client, company, f"{path}/record",
                   _recording(await _shown(real_client, company, path), "REF-1", kind=kind, outcome=outcome))
    assert r.status_code == 200, r.text[:300]
    moved = kind == "filed" and outcome == "accepted"
    assert (await _lock(real_engine, cid) != lock) is moved, (lock, await _lock(real_engine, cid))
    if again:
        company = await _return_copy(real_engine, real_client, company, country=country)

    stands = kind == "amended" or outcome == "accepted"
    # A restore keeps a recorded filing with the answer stated, rejected or not, so it can still be
    # corrected (``dropped_at_restore``).
    view = (await real_client.get(path, headers=company["headers"])).json()
    assert ((view["authority"] or {}).get("state"), view["submitted"], view["amendable"], view["fileable"]) == (
        outcome, stands, stands, not stands), (view["status"], view["authority"], view["refusal"])
    fingerprint = (await _recovery(real_client, company, path))["fingerprint"]
    if stands:
        _, r = await _submission(real_client, company, "file", path, reconciled=fingerprint)
        assert _refused(r, "tax_return.err_overlap"), r.text[:300]
        r = await post(real_client, company, f"{path}/record",
                       _recording(await _shown(real_client, company, path), "REF-2", kind="filed"))
        assert _refused(r, "tax_return.err_overlap"), r.text[:300]
        _, r = await _submission(real_client, company, "amend", path, reconciled=fingerprint)
    else:
        _, r = await _submission(real_client, company, "amend", path, reconciled=fingerprint)
        assert _refused(r, "tax_return.err_nothing_filed"), r.text[:300]
        r = await post(real_client, company, f"{path}/record",
                       _recording(await _shown(real_client, company, path), "REF-2", kind="amended"))
        assert _refused(r, "tax_return.err_nothing_filed"), r.text[:300]
        _, r = await _submission(real_client, company, "file", path, reconciled=fingerprint)
    assert r.status_code == 200, r.text[:300]


async def test_an_amendment_sent_after_a_filing_recorded_by_hand_cites_that_filing(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, monkeypatch):
    """A filing recorded while the module filed the return by hand (no operation), then amended
    once the module sends returns: the amendment cites the recorded filing, by its reference, as
    the one the authority accepted and as the newest submission."""
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, RETURN)
    with monkeypatch.context() as m:
        m.setattr(operations, "awaits_transport", lambda module, kind: False)
        r = await post(real_client, company, f"{RETURN}/record",
                       _recording(await _shown(real_client, company, RETURN), "AEAT-HAND"))
    assert r.status_code == 200, r.text[:300]
    assert r.json()["filed"]["operation_id"] is None, r.json()["filed"]
    _, r = await _submission(real_client, company, "amend", reconciled=(await _recovery(real_client, company))["fingerprint"])
    assert r.status_code == 200, r.text[:300]
    cited = {"operation_id": None, "state": "accepted", "authority_ids": {"reference": "AEAT-HAND"}}
    async with real_engine.connect() as c:
        sent = json.loads((await c.execute(text(
            "SELECT request FROM statutory_operations WHERE company_id=:c AND series LIKE 'return:%' "
            "AND request IS NOT NULL ORDER BY id DESC LIMIT 1"), {"c": company["company_id"]})).scalar_one())
    assert (sent["amendment"], sent["accepted"], sent["previous"]) == (True, cited, cited), sent


# Two writers of where a submission stands on one return, in each order: a record while the
# module sends returns (an operation at the stated answer) and a record while it files by hand
# (the answer kept only on the submission). Each case: the two records (kind, outcome, writer),
# then the view's answer, and what a later transport amendment cites as accepted and as previous
# (the record's index). The newest submission in statutory order is the one that counts.
_WRITER_SEQUENCE = {
    "transport rejected filing, hand accepted filing": (
        [("filed", "rejected", "transport"), ("filed", "accepted", "hand")], "accepted", 1, 1),
    "transport accepted filing, hand rejected amendment": (
        [("filed", "accepted", "transport"), ("amended", "rejected", "hand")], "rejected", 0, 1),
    "hand accepted filing, transport rejected amendment": (
        [("filed", "accepted", "hand"), ("amended", "rejected", "transport")], "rejected", 0, 1),
    "hand rejected filing, transport accepted filing": (
        [("filed", "rejected", "hand"), ("filed", "accepted", "transport")], "accepted", 1, 1),
}


@pytest.mark.parametrize("case", list(_WRITER_SEQUENCE))
async def test_the_newest_recorded_submission_counts_whichever_writer_recorded_each(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, monkeypatch, case):
    """The view, File, Record and a later amendment read both records in their order, so a filing
    accepted after a rejected one stands, and a rejected amendment leaves the accepted filing."""
    records, state, accepted, previous = _WRITER_SEQUENCE[case]
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, RETURN)
    cites = []
    for i, (kind, outcome, writer) in enumerate(records):
        body = _recording(await _shown(real_client, company, RETURN), f"REF-{i}", kind=kind, outcome=outcome)
        with monkeypatch.context() as m:
            if writer == "hand":
                m.setattr(operations, "awaits_transport", lambda module, kind: False)
            r = await post(real_client, company, f"{RETURN}/record", body)
        assert r.status_code == 200, r.text[:300]
        submission = r.json()["amendments"][-1] if kind == "amended" else r.json()["filed"]
        assert (submission["operation_id"] is None) is (writer == "hand"), submission
        cites.append({"operation_id": submission["operation_id"], "state": outcome,
                      "authority_ids": {"reference": f"REF-{i}"}})

    view = (await real_client.get(RETURN, headers=company["headers"])).json()
    assert ((view["authority"] or {}).get("state"), view["submitted"], view["amendable"], view["fileable"]) == (
        state, True, True, False), (view["status"], view["authority"], view["refusal"])
    fingerprint = (await _recovery(real_client, company))["fingerprint"]
    _, r = await _submission(real_client, company, "file", reconciled=fingerprint)
    assert _refused(r, "tax_return.err_overlap"), r.text[:300]
    r = await post(real_client, company, f"{RETURN}/record",
                   _recording(await _shown(real_client, company, RETURN), "REF-X", kind="filed"))
    assert _refused(r, "tax_return.err_overlap"), r.text[:300]
    _, r = await _submission(real_client, company, "amend", reconciled=fingerprint)
    assert r.status_code == 200, r.text[:300]
    async with real_engine.connect() as c:
        sent = json.loads((await c.execute(text(
            "SELECT request FROM statutory_operations WHERE company_id=:c AND series LIKE 'return:%' "
            "AND request IS NOT NULL ORDER BY id DESC LIMIT 1"), {"c": company["company_id"]})).scalar_one())
    assert (sent["amendment"], sent["accepted"], sent["previous"]) == (True, cites[accepted], cites[previous]), sent


# Every stored submission of a return holds one place in statutory order, whatever wrote it, so
# where the return stands with the authority is the answer to the NEWEST submission, and none when
# that submission has no answer (owner 2026-12-19 secs D-F). The grid is every ordered pair
# (earlier submission, newest submission) over every writer of a submission and every answer it
# can have: an ordinary File or Amend made by hand (no answer), a submission made elsewhere and
# recorded while the module files by hand (the answer kept on the submission), one recorded while
# the module sends returns (an operation opened at the stated answer), and one the module sent
# (accepted, rejected, or not answered yet). zzES 303 has a return transport (the hand writers
# switch it off for their write), zzPH 2550Q is filed by hand. With ``after`` the earlier
# submission amends an accepted recorded filing, so it is an amendment; without, it is the filing.
# Every pair that stores its newest submission is also read again after the company is restored
# from its own backup (``again``): a restore is itself a writer (``end_unsent``: a submission sent
# from here the authority rejected is dropped, a recorded one stays, an unanswered one is carried as the copy's
# own operation, an answered one keeps its answer), and afterwards every operation a stored
# submission names is held by the copy or carries its answer. Oracle: the return page (authority, submitted,
# fileable, amendable), the doors it offers and refuses, and what the next submission the module
# sends cites as ``previous`` and ``accepted``; a pair the product refuses asserts the refusal.
_WRITERS = {"zzES": ("hand", "recorded hand", "recorded transport", "transport"), "zzPH": ("hand", "recorded hand")}
_ANSWERS = {"hand": ("none",), "recorded hand": ("accepted", "rejected"),
            "recorded transport": ("accepted", "rejected"), "transport": ("accepted", "rejected", "none")}
_PATHS = {"zzES": RETURN, "zzPH": MANUAL_RETURN}


def _submitters(country: str) -> list[tuple[str, str]]:
    return [(writer, answer) for writer in _WRITERS[country] for answer in _ANSWERS[writer]]


_PAIR_GRID = [(country, after, earlier, newest, again)
              for country in _WRITERS for after in (False, True)
              for earlier in _submitters(country) for newest in _submitters(country)
              for again in ((False, True) if earlier != ("transport", "none") else (False,))]


def _pair_id(cell) -> str:
    country, after, earlier, newest, again = cell
    return (f"{country}{'-after accepted' if after else ''}-{earlier[0]} {earlier[1]}-then-{newest[0]} {newest[1]}"
            f"{'-restored' if again else ''}")


async def _submit_as(real_client, company, path: str, monkeypatch, writer: str, answer: str, kind: str,
                     reference: str):
    """One submission of ``kind`` ("filed" or "amended") by ``writer``, answered ``answer``. A
    recorded one is built from what the page shows: its fingerprint, the accepted submission it
    amends and the figures confirmed, and is a submission of its own the person establishes as
    another (``target`` new, with its own acknowledgement), so no submission the return holds
    without identifiers is taken for it."""
    import celerp_l10n_zzes.compliance as zzes

    view = await _shown(real_client, company, path)
    reconciled = (view.get("recovery") or {}).get("fingerprint")
    with monkeypatch.context() as m:
        if writer in ("hand", "recorded hand"):
            m.setattr(operations, "awaits_transport", lambda module, kind: False)
        if writer.startswith("recorded"):
            return await post(real_client, company, f"{path}/record",
                              _recording(view, reference, outcome=answer, kind=kind, target="new",
                                         acknowledgement=_ack(reference)))
        zzes.SCRIPT.update({"send": "rejected"} if answer == "rejected" else {})
        try:
            _, r = await _submission(real_client, company, "file" if kind == "filed" else "amend", path,
                                     reconciled=reconciled)
            if r.status_code == 200 and writer == "transport" and answer != "none":
                assert await _run() == 1
        finally:
            zzes.SCRIPT.clear()
    return r


def _ack(reference: str) -> str:
    """The acknowledgement a person states for the submission recorded under ``reference``."""
    return f"ACK-{reference}"


def _stored_newest(body: dict, kind: str) -> dict:
    return body["amendments"][-1] if kind == "amended" else body["filed"]


def _expected_cite(writer: str, answer: str, operation_id: str | None, reference: str) -> dict:
    """How a later submission cites one, from what was written and how the authority answered:
    a hand submission has no answer, a recorded one the answer and reference the person stated,
    one the module sent the fixture authority's answer (its csv on acceptance)."""
    if writer == "hand":
        return {"operation_id": None, "state": None, "authority_ids": {}}
    if writer.startswith("recorded"):
        return {"operation_id": operation_id, "state": answer, "authority_ids": {"reference": reference},
                "acknowledgement": _ack(reference)}
    return {"operation_id": operation_id, "state": answer,
            "authority_ids": {"csv": "ES-2026-3T"} if answer == "accepted" else {}}


def _answers_shown(view: dict) -> list[str]:
    """The answer column of the recovery panel's table of the submissions the return holds."""
    import html
    import re

    from fasthtml.common import to_xml
    from ui.i18n import t
    from ui.routes.tax_returns import _recovery_panel

    panel = to_xml(_recovery_panel(view))
    if "empty-state-msg" in panel:  # the return holds no submission
        return []
    table = re.search(r"<table.*?</table>", panel, re.S).group(0)
    text = lambda cell: html.unescape(re.sub(r"<[^>]+>", "", cell)).strip()  # noqa: E731
    column = [text(h) for h in re.findall(r"<th[^>]*>(.*?)</th>", table, re.S)].index(t("compliance.th_answer"))
    rows = [re.findall(r"<td[^>]*>(.*?)</td>", row, re.S) for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.S)]
    return [text(row[column]) for row in rows if row]


def _answer_shown(writer: str, answer: str) -> str:
    from ui.components.table import EMPTY, display_enum

    shown = {"none": "pending", "carried": "outcome_unknown"}.get(answer, answer)
    return EMPTY if writer == "hand" else display_enum(shown, "statutory_operation")


@pytest.mark.parametrize("country,after,earlier,newest,again", _PAIR_GRID, ids=[_pair_id(c) for c in _PAIR_GRID])
async def test_the_newest_submission_decides_where_the_return_stands(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, monkeypatch,
        country, after, earlier, newest, again):
    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    await _prepared_at(real_client, company, path)
    written = []  # (writer, answer, kind, operation_id, reference) in statutory order
    if after:
        prefix = "recorded transport" if country == "zzES" else "recorded hand"
        r = await _submit_as(real_client, company, path, monkeypatch, prefix, "accepted", "filed", "REF-0")
        assert r.status_code == 200, r.text[:300]
        written.append((prefix, "accepted", "filed", r.json()["filed"]["operation_id"], "REF-0"))
    kind = "amended" if after else "filed"
    r = await _submit_as(real_client, company, path, monkeypatch, *earlier, kind, "REF-1")
    assert r.status_code == 200, r.text[:300]
    written.append((*earlier, kind, _stored_newest(r.json(), kind)["operation_id"], "REF-1"))

    open_earlier = earlier == ("transport", "none")
    stands = kind == "amended" or earlier[1] != "rejected"
    kind = "amended" if stands else "filed"
    before = (await real_client.get(path, headers=company["headers"])).json()
    r = await _submit_as(real_client, company, path, monkeypatch, *newest, kind, "REF-2")
    if open_earlier:
        # The authority has not answered the newest submission: nothing amends or records over it,
        # neither another submission nor, stated with no identifier telling it apart, the waiting
        # one itself (its answer comes from the authority).
        assert _refused(r, "tax_return.err_unanswered"), r.text[:300]
        if newest[0].startswith("recorded"):
            r = await post(real_client, company, f"{path}/record",
                           _recording(before, "REF-2", outcome=newest[1], kind=kind))
            assert _refused(r, "tax_return.err_unanswered"), r.text[:300]
        view = (await real_client.get(path, headers=company["headers"])).json()
        assert (view["filed"], view["amendments"], view["authority"]) == (
            before["filed"], before["amendments"], before["authority"]), view
        assert (view["authority"]["operation"], view["authority"]["state"] in operations.OPEN_STATES) == (
            written[-1][3], True), view["authority"]
        return
    assert r.status_code == 200, r.text[:300]
    stored = _stored_newest(r.json(), kind)
    if newest[0] == "hand":
        assert stored.get("operation_id") is None and stored.get("external") is None, stored
    written.append((*newest, kind, stored["operation_id"], "REF-2"))
    # The submissions the return holds: a filing another filing replaced is no longer held.
    held = [w for i, w in enumerate(written) if not (w[2] == "filed" and any(x[2] == "filed" for x in written[i + 1:]))]
    if again:
        company = await _return_copy(real_engine, real_client, company, country=country)
        # A restore drops a submission sent from here the authority rejected as never made (a
        # recorded one stays, rejected), and carries an unanswered one as the copy's own operation,
        # still waiting for its answer.
        held = [w for w in held if not (w[0] == "transport" and w[1] == "rejected")]
        view = (await real_client.get(path, headers=company["headers"])).json()
        copied = [s for s in (view["filed"] or {}, *(view["amendments"] or [])) if s]
        carried = {s["restored_from"]: s["operation_id"] for s in copied if s.get("restored_from")}
        held = [(w, "carried", k, carried[o], ref) if a == "none" and w == "transport" else (w, a, k, o, ref)
                for w, a, k, o, ref in held]
        async with real_engine.connect() as c:
            own = set((await c.execute(text(
                "SELECT DISTINCT operation_id FROM statutory_operations WHERE company_id=:c"),
                {"c": company["company_id"]})).scalars())
        assert all(str(s["operation_id"]) in {str(o) for o in own}
                   or (s.get("authority") or {}).get("state") in ("accepted", "rejected")
                   for s in copied if s.get("operation_id")), copied

    writer, answer, kind, operation_id, reference = held[-1] if held else (None, None, "filed", None, None)
    open_newest = writer == "transport" and answer in ("none", "carried")
    stands = bool(held) and (kind == "amended" or answer != "rejected")
    view = (await real_client.get(path, headers=company["headers"])).json()
    authority = view["authority"]
    if writer in ("hand", None):
        assert authority is None, authority
    else:
        assert (authority or {}).get("operation") == operation_id, authority
        assert (authority["state"] in operations.OPEN_STATES if open_newest else authority["state"] == answer), authority
        if writer.startswith("recorded"):
            assert authority["ids"] == {"reference": reference}, authority
    assert (view["submitted"], view["fileable"], view["amendable"]) == (stands, not stands, stands and not open_newest), (
        view["status"], authority, view["refusal"])

    # Each submission the return holds shows its own answer.
    assert _answers_shown(view) == [_answer_shown(w, a) for w, a, *_ in held], view["recovery"]

    reconciled = (await _recovery(real_client, company, path))["fingerprint"]
    if open_newest:
        _, r = await _submission(real_client, company, "amend", path, reconciled=reconciled)
        assert _refused(r, "tax_return.err_unanswered"), r.text[:300]
        return
    _, r = await _submission(real_client, company, "amend" if not stands else "file", path, reconciled=reconciled)
    assert _refused(r, "tax_return.err_overlap" if stands else "tax_return.err_nothing_filed"), r.text[:300]
    with monkeypatch.context() as m:
        if country == "zzPH":
            m.setattr(operations, "awaits_transport", lambda module, kind: False)
        _, r = await _submission(real_client, company, "amend" if stands else "file", path, reconciled=reconciled)
    assert r.status_code == 200, r.text[:300]
    if country == "zzPH":
        return
    # A filing another filing replaced was rejected, so it is neither the newest nor the accepted one.
    cites = [_expected_cite(w, a, o, ref) for w, a, _, o, ref in held] or [None]
    accepted = next((c for c in reversed(cites) if c and c["state"] in ("accepted", None)), None)
    async with real_engine.connect() as c:
        sent = json.loads((await c.execute(text(
            "SELECT request FROM statutory_operations WHERE company_id=:c AND series LIKE 'return:%' "
            "AND request IS NOT NULL ORDER BY id DESC LIMIT 1"), {"c": company["company_id"]})).scalar_one())
    assert (sent["amendment"], sent["previous"], sent["accepted"]) == (stands, cites[-1], accepted), sent


# Family proofs of the statutory record writer. A writer is proven over its own input space:
# the return's prior state x a change of context between the page shown and the request x the
# request's key, on a module with a return transport (zzES) and one without (zzPH). The oracle
# is what storage holds immediately after the one write (the return's projection, its ledger
# events with their keys and predecessor ids, the statutory operations, journal entries and lock
# date), or, for a refusal, the same reads unchanged; never the return page or the response.
# Every refusal has a control that succeeds, so a writer refusing everything stays red.

SUBMISSION = "tax_return:submission:"
_ENTITY = {RETURN: "tax_return:303:2026-3T", MANUAL_RETURN: "tax_return:2550Q:2026-Q3"}
_IDENTITY = {RETURN: ("303", "2026-3T", "2026-07-01", "2026-09-30"),
             MANUAL_RETURN: ("2550Q", "2026-Q3", "2026-07-01", "2026-09-30")}
_PRIORS = ("never prepared", "prepared", "filed accepted", "filed rejected", "accepted then rejected amendment")
_SUBMITTED_EVENTS = ("tax_return.filed", "tax_return.amended")


def _return_class(country: str):
    """The fixture module's return calendar and boxes, patched to change them."""
    if country == "zzES":
        from celerp_l10n_zzes.compliance import Modelo303
        return Modelo303
    from celerp_l10n_zzph.compliance import Vat2550Q
    return Vat2550Q


def _loaded(value):
    return value if isinstance(value, (dict, list)) or value is None else json.loads(value)


async def _storage(real_engine, company_id, path: str) -> dict:
    """What a write leaves, read straight from storage."""
    import celerp_l10n_zzes.compliance as zzes

    async with real_engine.connect() as c:
        row = (await c.execute(text("SELECT version, state FROM projections WHERE company_id=:c AND entity_id=:e"),
                               {"c": company_id, "e": _ENTITY[path]})).first()
        events = (await c.execute(text(
            "SELECT event_type, idempotency_key, data FROM ledger WHERE company_id=:c AND entity_id=:e ORDER BY id"),
            {"c": company_id, "e": _ENTITY[path]})).all()
    return {"version": row[0] if row else None, "state": _loaded(row[1]) if row else {},
            "events": [(t, k, _loaded(d)) for t, k, d in events],
            "operations": [tuple(o) for o in await _ops(real_engine, company_id)],
            "journal": await _journal(real_engine, company_id), "lock": await _lock(real_engine, company_id),
            "sends": [c for c in zzes.CALLS if c[0] == "send"]}


async def _shown(real_client, company, path: str) -> dict:
    r = await real_client.get(path, headers=company["headers"])
    assert r.status_code == 200, r.text[:300]
    return r.json()


def _recording(view: dict, reference: str, *, outcome: str = "accepted", boxes: list | None = None,
               kind: str | None = None, **extra) -> dict:
    """The record request the return page builds from what it showed (``view``): an original
    while the return does not stand as submitted, else an amendment of the accepted submission
    the recovery names; under the fingerprint shown; the figures shown confirmed with their
    digest unless ``boxes`` gives the ones submitted."""
    recovery = view.get("recovery") or {}
    kind = kind or ("amended" if view["submitted"] else "filed")
    figures = {"boxes": boxes} if boxes is not None else {"figures_confirmed": True, "digest": view["digest"]}
    return {"idempotency_key": uuid.uuid4().hex, "kind": kind, "submitted_on": business_today(None).isoformat(),
            "reference": reference, "outcome": outcome, "reconciled": recovery.get("fingerprint"),
            **({"amends": recovery.get("accepted")} if kind == "amended" else {}), **figures, **extra}


def _stated(view: dict, change: int = 0) -> list[dict]:
    """The figures shown, as a person types them from the submission made elsewhere."""
    return [{"box": b["box"], "label": b["label"], "base": str(D_(b["base"]) + change), "tax": str(D_(b["tax"]) + change)}
            for b in view["boxes"]]


async def _recorded(real_client, company, path: str, reference: str, **kw) -> str:
    """Record a submission from what the page shows; answers its immutable id."""
    body = _recording(await _shown(real_client, company, path), reference, **kw)
    r = await post(real_client, company, f"{path}/record", body)
    assert r.status_code == 200, r.text[:300]
    return SUBMISSION + body["idempotency_key"]


async def _prior(real_client, company, path: str, prior: str) -> str | None:
    """The return brought to ``prior`` by records; answers the id of its accepted submission."""
    if prior == "never prepared":
        return None
    await _prepared_at(real_client, company, path)
    accepted = None
    if prior in ("filed accepted", "accepted then rejected amendment"):
        accepted = await _recorded(real_client, company, path, "PRIOR-0")
    elif prior == "filed rejected":
        await _recorded(real_client, company, path, "PRIOR-0", outcome="rejected")
    if prior == "accepted then rejected amendment":
        await _recorded(real_client, company, path, "PRIOR-1", outcome="rejected")
    return accepted


def _identity_of(view: dict) -> tuple:
    return view["type"], view["period"], view["start"], view["end"]


def _written(before: dict, after: dict, body: dict, identity: tuple, baseline: str | None) -> dict:
    """Check the one submission a successful record wrote, from storage: one event under the
    request's key carrying that key as its immutable id, the facts as stated, the recording day
    and actor apart from the day submitted, an amendment naming the accepted submission it
    corrects by that one's id, an original carrying the return's full period; one operation
    opened at its answer on a module with a return transport and none without; nothing sent, no
    journal entry, the lock moved to the period end only by an accepted original."""
    assert after["events"][:len(before["events"])] == before["events"], "earlier events rewritten"
    new = [e for e in after["events"][len(before["events"]):] if e[0] in _SUBMITTED_EVENTS]
    key = SUBMISSION + body["idempotency_key"]
    assert [(t, k) for t, k, _ in new] == [(f"tax_return.{body['kind']}", key)], new
    data = new[0][2]
    external = data.get("external") or {}
    assert (data.get("submission"), external.get("submitted_on"), external.get("reference"),
            external.get("outcome")) == (key, body["submitted_on"], body["reference"], body["outcome"]), data
    assert data.get("date") == body["submitted_on"], data
    assert external.get("recorded_on") == business_today(None).isoformat() and external.get("recorded_by"), external
    if body["kind"] == "amended":
        assert baseline and external.get("amends") == baseline, (external, baseline)
        assert baseline in {k for _, k, _ in before["events"]}, "the predecessor is not a stored submission"
    else:
        assert tuple(data.get(k) for k in ("type", "period", "start", "end")) == identity, data
        assert tuple(after["state"].get(k) for k in ("type", "period", "start", "end")) == identity, after["state"]
    stored = (after["state"].get("amendments") or [None])[-1] if body["kind"] == "amended" else after["state"].get("filed")
    assert (stored or {}).get("submission") == key, stored
    assert (after["version"] or 0) > (before["version"] or 0)
    opened = {o[0] for o in after["operations"]} - {o[0] for o in before["operations"]}
    assert opened == ({data["operation_id"]} if data.get("operation_id") else set()), (opened, data)
    assert (after["sends"], after["journal"]) == (before["sends"], before["journal"])
    end = identity[3]
    moves = body["kind"] == "filed" and body["outcome"] == "accepted" and (before["lock"] or "") < end
    assert after["lock"] == (end if moves else before["lock"]), (before["lock"], after["lock"])
    return data


def _refused_key(r, key: str) -> bool:
    return r.status_code in (409, 422) and isinstance(r.json().get("detail"), dict) \
        and r.json()["detail"].get("message_key") == key


_IDENTITY_WRITERS = [(country, writer) for country, writers in
                     (("zzES", ("record unprepared", "record prepared", "hand file", "transport file")),
                      ("zzPH", ("record unprepared", "record prepared", "file"))) for writer in writers]


async def _modules_off(real_engine, company_id, country: str) -> None:
    async with maker(real_engine)() as s:
        await s.execute(text(
            "UPDATE companies SET settings = jsonb_set(settings::jsonb, '{enabled_modules}', "
            "(settings::jsonb -> 'enabled_modules') - CAST(:m AS text))::json WHERE id=:c"),
            {"m": COUNTRY_MODULE[country], "c": company_id})
        await s.commit()


def _calendar(monkeypatch, country: str, rows: list[dict] | None = None, moved: dict | None = None) -> None:
    """The module's calendar now: ``rows`` added before its own, and the periods ``moved`` names
    given other dates under the same id."""
    cls = _return_class(country)
    own = cls.periods

    def periods(return_type, today):
        return [*(rows or []), *({**p, **(moved or {}).get(p["period"], {})} for p in own(return_type, today))]
    monkeypatch.setattr(cls, "periods", staticmethod(periods))


@pytest.mark.parametrize("country,writer", _IDENTITY_WRITERS, ids=[f"{c}-{w}" for c, w in _IDENTITY_WRITERS])
async def test_a_filing_establishes_the_return_s_full_period_by_itself(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, monkeypatch, country, writer):
    """Every new original, whichever writer makes it, carries the return's type, period and dates
    on its own event, so the stored return holds them straight after the write. A filing recorded
    with nothing prepared before it is then listed with its dates, read with its module off,
    refuses another original and an overlapping period of another calendar, takes an amendment,
    keeps its dates through a portable restore and a replay, and keeps them when the module's
    calendar later gives the period other dates, refusing a submission against those."""
    import celerp_l10n_zzes.compliance as zzes

    path = _PATHS[country]
    identity = _IDENTITY[path]
    company = await _recorded_company(real_engine, real_client, country)
    cid = company["company_id"]
    if writer != "record unprepared":
        await _prepared_at(real_client, company, path)
    shown = await _shown(real_client, company, path)
    before = await _storage(real_engine, cid, path)
    if writer.startswith("record"):
        body = _recording(shown, "REC-1")
        r = await post(real_client, company, f"{path}/record", body)
        assert r.status_code == 200, r.text[:300]
        _written(before, await _storage(real_engine, cid, path), body, identity, None)
    else:
        with monkeypatch.context() as m:
            if writer == "hand file":
                m.setattr(operations, "awaits_transport", lambda module, kind: False)
            _, r = await _submission(real_client, company, "file", path, reconciled=shown["recovery"]["fingerprint"])
        assert r.status_code == 200, r.text[:300]
        if writer == "transport file":
            assert await _run() == 1
    after = await _storage(real_engine, cid, path)
    [filed] = [d for t, _, d in after["events"] if t == "tax_return.filed"]
    assert tuple(filed.get(k) for k in ("type", "period", "start", "end")) == identity, filed
    if writer != "record unprepared":
        return

    # Listed with its dates, and read with its module off, before anything is prepared.
    rows = (await real_client.get("/tax-returns", headers=company["headers"])).json()["returns"]
    assert [(r["type"], r["period"], r["start"], r["end"]) for r in rows] == [identity], rows
    # Another original of the period, and an overlapping period of another calendar, are refused.
    stands = await _storage(real_engine, cid, path)
    r = await post(real_client, company, f"{path}/record", _recording(await _shown(real_client, company, path),
                                                                    "REC-2", kind="filed"))
    assert _refused_key(r, "tax_return.err_overlap"), r.text[:300]
    with monkeypatch.context() as m:
        _calendar(m, country, rows=[{"period": "2026-09", "start": "2026-09-01", "end": "2026-09-30"}])
        alternative = f"{path.rsplit('/', 1)[0]}/2026-09"
        r = await post(real_client, company, f"{alternative}/record",
                       _recording(await _shown(real_client, company, alternative), "REC-3"))
        assert _refused_key(r, "tax_return.err_overlap"), r.text[:300]
    assert await _storage(real_engine, cid, path) == stands
    await _modules_off(real_engine, cid, country)
    off = await _shown(real_client, company, path)
    assert _identity_of(off) == identity, off
    rows = (await real_client.get("/tax-returns", headers=company["headers"])).json()["returns"]
    assert [(r["type"], r["period"], r["start"], r["end"]) for r in rows] == [identity], rows
    await _using(real_engine, real_client, company, country)

    _, r = await _submission(real_client, company, "file", path,
                             reconciled=(await _recovery(real_client, company, path))["fingerprint"])
    assert _refused_key(r, "tax_return.err_overlap"), r.text[:300]
    accepted = SUBMISSION + body["idempotency_key"]
    before = await _storage(real_engine, cid, path)
    amendment = _recording(await _shown(real_client, company, path), "REC-4")
    r = await post(real_client, company, f"{path}/record", amendment)
    assert r.status_code == 200, r.text[:300]
    _written(before, await _storage(real_engine, cid, path), amendment, identity, accepted)

    # A replay builds the return the writes stored; a portable restore carries it.
    stored = (await _storage(real_engine, cid, path))["state"]
    await settle(real_engine, cid)
    assert (await _storage(real_engine, cid, path))["state"] == stored
    copy = await _return_copy(real_engine, real_client, company, country=country)
    held = (await _storage(real_engine, copy["company_id"], path))["state"]
    assert tuple(held.get(k) for k in ("type", "period", "start", "end")) == identity, held

    # The module's calendar now gives the period other dates: the return keeps the dates it was
    # filed with, and a submission against the other ones is refused with no effect.
    with monkeypatch.context() as m:
        _calendar(m, country, moved={identity[1]: {"start": "2026-07-15", "end": "2026-10-14"}})
        view = await _shown(real_client, copy, path)
        assert _identity_of(view) == identity, _identity_of(view)
        zzes.CALLS.clear()
        before = await _storage(real_engine, copy["company_id"], path)
        r = await post(real_client, copy, f"{path}/record", _recording(view, "REC-5"))
        assert _refused_key(r, "tax_return.err_period_changed"), r.text[:300]
        assert await _storage(real_engine, copy["company_id"], path) == before


@pytest.mark.parametrize("country", ["zzES", "zzPH"])
async def test_a_recorded_filing_keeps_its_period_and_stands_once_through_a_full_recovery(
        tmp_path, monkeypatch, code_config, real_engine, real_client, zz_modules, data_dir, _authority, country):
    """A filing recorded with nothing prepared, then the installation recovered from a full
    backup: the return keeps its full period, the same submission recorded again under a fresh
    key converges on it (one receipt, no other submission), and the next amendment corrects it
    by its id."""
    from test_system_recovery_exact import _Recovery, _set_enabled, released_migration_history

    from celerp.services import backup_export, backup_import

    _set_enabled(["celerp-inventory"])
    (tmp_path / "installation").mkdir()
    _Recovery(tmp_path / "installation", monkeypatch, real_database=True)
    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    body = _recording(await _shown(real_client, company, path), "REC-1")
    r = await post(real_client, company, f"{path}/record", body)
    assert r.status_code == 200, r.text[:300]
    with released_migration_history():
        source = await backup_export.export_full()
        try:
            result = await backup_import.run_recovery(source)
            assert result.ok is True, result.error
        finally:
            source.unlink(missing_ok=True)
    company = await _as(real_engine, company, company["company_id"])
    cid = company["company_id"]
    state = (await _storage(real_engine, cid, path))["state"]
    assert tuple(state.get(k) for k in ("type", "period", "start", "end")) == _IDENTITY[path], state
    view = await _shown(real_client, company, path)
    before = await _storage(real_engine, cid, path)
    again = {**body, "idempotency_key": uuid.uuid4().hex, "reconciled": view["recovery"]["fingerprint"]}
    r = await post(real_client, company, f"{path}/record", again)
    assert r.status_code == 200 and r.json()["result"] == "unchanged", r.text[:300]
    after = await _storage(real_engine, cid, path)
    _converged(before, after, again["idempotency_key"], SUBMISSION + body["idempotency_key"])
    amendment = _recording(view, "REC-2")
    r = await post(real_client, company, f"{path}/record", amendment)
    assert r.status_code == 200, r.text[:300]
    _written(after, await _storage(real_engine, cid, path), amendment, _IDENTITY[path],
             SUBMISSION + body["idempotency_key"])


def _corrected_history(storage: dict) -> list:
    """What storage holds about the submissions as recorded: each statutory submission by id, kind
    and predecessor, what was recorded about it and what each correction replaced; the ledger's
    corrections in order. Who recorded them is left out (a copy may hold other user ids)."""
    held = [{**{k: s.get(k) for k in ("submission", "kind", "amends", "external", "date")},
             "corrections": [c["previous"] for c in s.get("corrections") or []]}
            for s in (storage["state"].get("filed") or {}, *(storage["state"].get("amendments") or [])) if s]
    ledger = [(t, k, d["submission"], d["facts"]) for t, k, d in storage["events"]
              if t == "tax_return.record_reconciled"]
    return [held, ledger, _held_events(storage)]


@pytest.mark.parametrize("country", ["zzES", "zzPH"])
@pytest.mark.parametrize("route", ["portable restore", "full recovery"])
async def test_a_corrected_record_keeps_its_history_through_repeated_restoration(
        tmp_path, monkeypatch, code_config, real_engine, real_client, zz_modules, data_dir, _authority, country, route):
    """A recorded submission corrected twice, then the company restored from its own backup twice
    (as a new company each time, or the whole installation recovered twice): the copy holds the
    same submission under its original id with the newest facts canonical, each earlier value
    in its corrections and the same ledger; the correction's request sent again answers as it
    first did and changes nothing; an identical record converges on the corrected submission."""
    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    body = _recording(await _shown(real_client, company, path), "REC-1", acknowledgement="ACK-1")
    assert (await post(real_client, company, f"{path}/record", body)).status_code == 200
    held = SUBMISSION + body["idempotency_key"]
    corrections = []
    for change in ({"reference": "REC-9"}, {"acknowledgement": "ACK-9"}):
        shown = await _shown(real_client, company, path)
        fix = {**body, **change, "idempotency_key": uuid.uuid4().hex, "target": held,
               "reference": change.get("reference", "REC-9"), "reconciled": shown["recovery"]["fingerprint"]}
        r = await post(real_client, company, f"{path}/record", fix)
        assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
        corrections.append(fix)
    expected = _corrected_history(await _storage(real_engine, company["company_id"], path))
    assert expected[0][0]["external"]["reference"] == "REC-9" and expected[0][0]["external"]["acknowledgement"] == "ACK-9"
    assert expected[0][0]["corrections"] == [{"reference": "REC-1"}, {"acknowledgement": "ACK-1"}], expected[0]
    if route == "full recovery":
        from test_system_recovery_exact import _Recovery, _set_enabled, released_migration_history

        from celerp.services import backup_export, backup_import

        _set_enabled(["celerp-inventory"])
        (tmp_path / "installation").mkdir()
        _Recovery(tmp_path / "installation", monkeypatch, real_database=True)
    for _ in range(2):
        if route == "portable restore":
            company = await _return_copy(real_engine, real_client, company, country=country)
        else:
            with released_migration_history():
                source = await backup_export.export_full()
                try:
                    result = await backup_import.run_recovery(source)
                    assert result.ok is True, result.error
                finally:
                    source.unlink(missing_ok=True)
            company = await _as(real_engine, company, company["company_id"])
        cid = company["company_id"]
        settled = await _storage(real_engine, cid, path)
        assert _corrected_history(settled) == expected
        r = await post(real_client, company, f"{path}/record", corrections[0])
        assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
        assert await _storage(real_engine, cid, path) == settled, "a replayed correction changed the copy"
    shown = await _shown(real_client, company, path)
    again = {**corrections[-1], "idempotency_key": uuid.uuid4().hex, "reconciled": shown["recovery"]["fingerprint"]}
    again.pop("target")
    r = await post(real_client, company, f"{path}/record", again)
    assert r.status_code == 200 and r.json()["result"] == "unchanged", r.text[:300]
    _converged(settled, await _storage(real_engine, cid, path), again["idempotency_key"], held)


_CHANGES = ("none", "restore", "taxpayer", "another submission", "figures confirmed", "figures stated", "period")
_BINDING_GRID = [(country, prior, change) for country in ("zzES", "zzPH") for prior in _PRIORS for change in _CHANGES]


async def _changed(real_engine, real_client, monkeypatch, company, country: str, path: str, change: str,
                   n: int) -> dict:
    """``change`` made after the page was shown (the ``n``th time); answers the company written to."""
    from l10n_b_support import company_tax_ids

    if change == "restore":
        return await _return_copy(real_engine, real_client, company, country=country)
    if change == "taxpayer":
        rows = (_nif_rows([((OTHER_NIF, NEXT_NIF)[n % 2], None)]) if country == "zzES"
                else [{"scheme": "ph-tin", "number": ("123456789", "987654321")[n % 2], "label": "", "valid_from": None}])
        assert (await company_tax_ids(real_client, company, rows)).status_code == 200
    elif change == "another submission":
        await _recorded(real_client, company, path, f"OTHER-{n}", outcome="rejected")
    elif change.startswith("figures"):
        cls = _return_class(country)
        own = cls.boxes
        monkeypatch.setattr(cls, "boxes", staticmethod(
            lambda return_type: [{**b, "label": f"{b['label']} ({n})"} if i == 0 else b
                                 for i, b in enumerate(own(return_type))]))
    elif change == "period":
        _calendar(monkeypatch, country, moved={_IDENTITY[path][1]: {"start": f"2026-07-0{n + 2}"}})
    return company


@pytest.mark.parametrize("country,prior,change", _BINDING_GRID, ids=[f"{c}-{p}-{x}" for c, p, x in _BINDING_GRID])
async def test_a_record_against_a_changed_context_or_figures_is_refused_without_effect(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, monkeypatch, country, prior, change):
    """A record request built from the page shown, then the context changed before it ran:
    another restore, the taxpayer's identity, another submission or answer, the calculated
    figures it confirmed, or the period's dates. It is refused with nothing written, and refused
    again when retried; the request built from the refreshed page goes through. Figures stated
    as submitted do not depend on the calculated ones, so their change refuses nothing. The
    committed request retried after a later change answers what it did and writes nothing."""
    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    baseline = await _prior(real_client, company, path, prior)
    stated = change == "figures stated"
    shown = await _shown(real_client, company, path)
    body = _recording(shown, "REC-1", boxes=_stated(shown, 3) if stated else None)
    company = await _changed(real_engine, real_client, monkeypatch, company, country, path, change, 0)
    cid = company["company_id"]
    before = await _storage(real_engine, cid, path)
    r = await post(real_client, company, f"{path}/record", body)
    if change not in ("none", "figures stated"):
        key = "tax_return.err_stale" if change == "figures confirmed" else "tax_return.err_record_stale"
        assert _refused_key(r, key), r.text[:300]
        assert await _storage(real_engine, cid, path) == before
        r = await post(real_client, company, f"{path}/record", body)
        assert _refused_key(r, key), r.text[:300]
        assert await _storage(real_engine, cid, path) == before
        shown = await _shown(real_client, company, path)
        body = _recording(shown, "REC-1")
        if change == "period" and prior not in ("never prepared", "prepared"):
            # A submission stored under the period's earlier dates keeps them: none is made against the new ones.
            r = await post(real_client, company, f"{path}/record", body)
            assert _refused_key(r, "tax_return.err_period_changed"), r.text[:300]
            assert await _storage(real_engine, cid, path) == before
            return
        r = await post(real_client, company, f"{path}/record", body)
    assert r.status_code == 200, r.text[:300]
    # A rejected amendment recorded in between leaves the accepted submission as the one amended.
    _written(before, await _storage(real_engine, cid, path), body, _identity_of(shown), baseline)

    if change != "none":
        company = await _changed(real_engine, real_client, monkeypatch, company, country, path, change, 1)
        cid = company["company_id"]
    before = await _storage(real_engine, cid, path)
    r = await post(real_client, company, f"{path}/record", body)
    assert r.status_code == 200, r.text[:300]
    assert await _storage(real_engine, cid, path) == before


_BAD_FIGURES = {
    "both modes": (lambda view: {"boxes": _stated(view), "figures_confirmed": True, "digest": view["digest"]},
                   "tax_return.err_record_figures_both"),
    "neither mode": (lambda view: {}, "tax_return.err_record_figures"),
    "confirmed without its digest": (lambda view: {"figures_confirmed": True}, "tax_return.err_record_figures"),
    "the same box twice": (lambda view: {"boxes": _stated(view) + _stated(view)[:1]}, None),
    "a box with no id": (lambda view: {"boxes": [{**_stated(view)[0], "box": ""}]}, None),
    "a fraction of a cent": (lambda view: {"boxes": [{**_stated(view)[0], "base": "10.001"}]}, None),
    "not a number": (lambda view: {"boxes": [{**_stated(view)[0], "tax": "NaN"}]}, None),
    "infinite": (lambda view: {"boxes": [{**_stated(view)[0], "base": "Infinity"}]}, None),
    "an amount missing": (lambda view: {"boxes": [{k: v for k, v in _stated(view)[0].items() if k != "tax"}]}, None),
    "no boxes": (lambda view: {"boxes": []}, None),
}


@pytest.mark.parametrize("country", ["zzES", "zzPH"])
@pytest.mark.parametrize("case", list(_BAD_FIGURES))
async def test_a_record_s_figures_are_the_ones_submitted_or_the_ones_confirmed(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country, case):
    """A record states its figures one way: the boxes as submitted elsewhere, each amount exact
    at the currency's minor unit and each box once, or a confirmation of the calculated figures
    shown, named by their digest. Anything else is refused with nothing written. The control:
    boxes of the time, zero and negative amounts among them, are kept exactly as stated, with
    the calculated ones beside them, and no claim that today's marks produced them."""
    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    cid = company["company_id"]
    view = await _shown(real_client, company, path)
    make, key = _BAD_FIGURES[case]
    body = {k: v for k, v in _recording(view, "REC-1").items() if k not in ("figures_confirmed", "digest")}
    before = await _storage(real_engine, cid, path)
    r = await post(real_client, company, f"{path}/record", {**body, **make(view)})
    assert r.status_code == 422 and (key is None or _refused_key(r, key)), r.text[:300]
    assert await _storage(real_engine, cid, path) == before
    boxes = [{"box": "H-1", "label": "Output tax as filed then", "base": "0", "tax": "-12.50"},
             {"box": "H-2", "label": "Input tax as filed then", "base": "-100.25", "tax": "0.00"}]
    body = {**body, "boxes": boxes}
    r = await post(real_client, company, f"{path}/record", body)
    assert r.status_code == 200, r.text[:300]
    data = _written(before, await _storage(real_engine, cid, path), body, _IDENTITY[path], None)
    assert [(b["box"], b["label"], D_(b["base"]), D_(b["tax"])) for b in data["boxes"]] == \
        [(b["box"], b["label"], D_(b["base"]), D_(b["tax"])) for b in boxes], data["boxes"]
    assert [b["box"] for b in data["calculated"]] == [b["box"] for b in view["boxes"]], data
    assert data.get("marks") is None and not data.get("digest"), data


_REQUESTS = ("exact retry", "fresh key same submission", "fresh key conflicting facts", "fresh key new submission")
_IDENTITY_GRID = [(country, prior, request) for country in ("zzES", "zzPH") for prior in _PRIORS
                  for request in _REQUESTS]


@pytest.mark.parametrize("country,prior,request_", _IDENTITY_GRID, ids=[f"{c}-{p}-{q}" for c, p, q in _IDENTITY_GRID])
async def test_one_external_submission_stands_once_and_amends_the_accepted_one(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country, prior, request_):
    """A submission recorded, then a second request: the exact retry answers it and writes
    nothing; the same submission under a fresh key converges on it (one receipt, no other
    submission); the same reference with an answer that differs and nothing else to tell them
    apart writes nothing until the person names the submission, which then takes the newer
    answer in place; a new submission goes through as the next one, an amendment correcting the
    accepted submission by its id. The amendment of a return whose newest amendment was rejected
    corrects the accepted one, never the rejected."""
    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    cid = company["company_id"]
    baseline = await _prior(real_client, company, path, prior)
    shown = await _shown(real_client, company, path)
    # Submitted elsewhere before the day it is recorded, where the history allows an earlier day.
    earlier = {"submitted_on": "2026-10-20"} if prior in ("never prepared", "prepared") else {}
    body = _recording(shown, "REC-1", **earlier)
    before = await _storage(real_engine, cid, path)
    r = await post(real_client, company, f"{path}/record", body)
    assert r.status_code == 200, r.text[:300]
    _written(before, await _storage(real_engine, cid, path), body, _identity_of(shown), baseline)
    baseline = SUBMISSION + body["idempotency_key"]

    shown = await _shown(real_client, company, path)
    before = await _storage(real_engine, cid, path)
    fresh = {"idempotency_key": uuid.uuid4().hex, "reconciled": shown["recovery"]["fingerprint"],
             "digest": shown["digest"]}
    if request_ == "exact retry":
        r = await post(real_client, company, f"{path}/record", body)
        assert r.status_code == 200, r.text[:300]
    elif request_ == "fresh key same submission":
        r = await post(real_client, company, f"{path}/record", {**body, **fresh})
        assert r.status_code == 200 and r.json()["result"] == "unchanged", r.text[:300]
        _converged(before, await _storage(real_engine, cid, path), fresh["idempotency_key"], baseline)
        return
    elif request_ == "fresh key conflicting facts":
        conflicting = {**body, **fresh, "outcome": "rejected"}
        r = await post(real_client, company, f"{path}/record", conflicting)
        assert _refused_key(r, "tax_return.err_record_ambiguous"), r.text[:300]
        assert [(h["submission"], h["reference"]) for h in r.json()["detail"]["held"]] == [(baseline, "REC-1")], r.text
        assert await _storage(real_engine, cid, path) == before
        r = await post(real_client, company, f"{path}/record", {**conflicting, "target": baseline})
        assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
        after = await _storage(real_engine, cid, path)
        assert _held_events(after) == _held_events(before), "another statutory submission was written"
        assert {o[0] for o in after["operations"]} == {o[0] for o in before["operations"]}, "another operation"
        stored = _stored_submission(after, baseline)
        assert (stored["external"]["outcome"], stored["corrections"][-1]["previous"]["outcome"]) == (
            "rejected", "accepted"), stored
        # A recorded submission's operation takes the corrected statement as its newest answer.
        assert [o[2] for o in after["operations"] if o[0] == stored.get("operation_id")][-1:] == (
            ["rejected"] if stored.get("operation_id") else []), after["operations"]
        assert (await _shown(real_client, company, path))["recovery"]["accepted"] != baseline
        return
    else:
        nxt = _recording(shown, "REC-2")
        r = await post(real_client, company, f"{path}/record", nxt)
        assert r.status_code == 200, r.text[:300]
        assert nxt["kind"] == "amended", nxt
        _written(before, await _storage(real_engine, cid, path), nxt, _identity_of(shown), baseline)
        return
    assert await _storage(real_engine, cid, path) == before


def _held_events(storage: dict) -> list[tuple[str, str]]:
    """The statutory submissions storage holds: every filed or amended event, by type and key."""
    return [(t, k) for t, k, _ in storage["events"] if t in _SUBMITTED_EVENTS]


def _converged(before: dict, after: dict, key: str, held: str) -> None:
    """A record that converged on the submission ``held`` with nothing new to say about it: the
    return as it stood, one receipt under the request's ``key`` naming it with no facts, and no
    other event, operation, send, journal entry or lock move."""
    assert after["state"] == before["state"], "the receipt changed the return"
    assert after["events"][:len(before["events"])] == before["events"], "earlier events rewritten"
    assert [(t, k, d["submission"], d["facts"]) for t, k, d in after["events"][len(before["events"]):]] == [
        ("tax_return.record_reconciled", SUBMISSION + key, held, {})], after["events"][len(before["events"]):]
    assert tuple(after[k] for k in ("operations", "sends", "journal", "lock")) == \
        tuple(before[k] for k in ("operations", "sends", "journal", "lock"))


def _stored_submission(storage: dict, submission: str) -> dict | None:
    """The submission ``submission`` as the projection holds it, None when it holds none."""
    state = storage["state"]
    return next((s for s in (state.get("filed") or {}, *(state.get("amendments") or []))
                 if s.get("submission") == submission), None)


_CONVERGENCE = ("identical same key", "identical fresh key", "acknowledgement added later",
                "acknowledgement omitted", "figures corrected", "reference corrected",
                "distinct amendment sharing a reference", "several plausible matches",
                "default amendment of a recorded original", "older request replayed after a correction",
                "older correction replayed after a newer one", "stale request after a correction",
                "concurrent conflicting corrections", "identifiers typed with other spacing",
                "reference of spaces only")
_CONVERGENCE_GRID = [(country, case) for country in ("zzES", "zzPH") for case in _CONVERGENCE]


@pytest.mark.parametrize("country,case", _CONVERGENCE_GRID, ids=[f"{c}-{x}" for c, x in _CONVERGENCE_GRID])
async def test_recording_a_held_submission_again_converges_on_one_statutory_history(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country, case):
    """A submission recorded, then information about it recorded again: identical information
    succeeds and changes nothing (a fresh key leaves one receipt, never another submission); an
    acknowledgement supplied later enriches the same submission and one omitted is kept; newer
    figures or a corrected reference, once the person continues past the warning naming the
    held record, update that record in place under its immutable id with the earlier values kept;
    an amendment with an acknowledgement of its own is another submission; several plausible
    matches write nothing until the person names one; the page's default amendment action on
    information about the recorded original never makes an amendment; a request replayed under
    its key answers as it first did, and the older request replayed after a correction answers
    without reverting it. No operation is opened and nothing is sent."""
    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    cid = company["company_id"]
    await _prepared_at(real_client, company, path)
    ack = {} if case in ("acknowledgement added later", "default amendment of a recorded original",
                         "reference corrected") else {"acknowledgement": "ACK-1"}
    shown = await _shown(real_client, company, path)
    first = _recording(shown, "REC-1", **ack)
    r = await post(real_client, company, f"{path}/record", first)
    assert r.status_code == 200 and r.json()["result"] == "new", r.text[:300]
    held = SUBMISSION + first["idempotency_key"]
    shown = await _shown(real_client, company, path)
    fresh = {"idempotency_key": uuid.uuid4().hex, "reconciled": shown["recovery"]["fingerprint"]}
    before = await _storage(real_engine, cid, path)

    async def again(body, result="updated"):
        r = await post(real_client, company, f"{path}/record", body)
        assert r.status_code == 200 and r.json()["result"] == result, r.text[:300]
        after = await _storage(real_engine, cid, path)
        assert _held_events(after) == _held_events(before), "another statutory submission was written"
        assert after["events"][:len(before["events"])] == before["events"], "earlier events rewritten"
        assert (after["sends"], after["journal"]) == (before["sends"], before["journal"])
        assert {o[0] for o in after["operations"]} == {o[0] for o in before["operations"]}, "another operation"
        return after

    if case == "identical same key":
        after = await again(first, "new")
        assert after == before
    elif case == "identical fresh key":
        _converged(before, await again({**first, **fresh}, "unchanged"), fresh["idempotency_key"], held)
        assert (await _shown(real_client, company, path))["recovery"]["fingerprint"] == fresh["reconciled"]
    elif case == "acknowledgement added later":
        after = await again({**first, **fresh, "acknowledgement": "ACK-9"})
        assert _stored_submission(after, held)["external"]["acknowledgement"] == "ACK-9"
    elif case == "acknowledgement omitted":
        body = {k: v for k, v in first.items() if k != "acknowledgement"}
        after = await again({**body, **fresh}, "unchanged")
        assert _stored_submission(after, held)["external"]["acknowledgement"] == "ACK-1"
    elif case in ("figures corrected", "older request replayed after a correction"):
        newer = {**first, **fresh, "figures_confirmed": False, "digest": None, "boxes": _stated(shown, 7)}
        newer = {k: v for k, v in newer.items() if v not in (None, False)}
        r = await post(real_client, company, f"{path}/record", newer)
        assert _refused_key(r, "tax_return.err_record_existing"), r.text[:300]
        assert [h["submission"] for h in r.json()["detail"]["held"]] == [held], r.json()["detail"]
        assert await _storage(real_engine, cid, path) == before
        after = await again({**newer, "idempotency_key": uuid.uuid4().hex, "target": held})
        stored = _stored_submission(after, held)
        assert [D_(b["tax"]) for b in stored["boxes"]] == [D_(b["tax"]) for b in newer["boxes"]], stored
        assert stored.get("digest") is None and stored.get("marks") is None, stored
        assert [D_(b["tax"]) for b in stored["corrections"][0]["previous"]["boxes"]] == \
            [D_(b["tax"]) for b in shown["boxes"]], stored["corrections"]
        if case == "older request replayed after a correction":
            r = await post(real_client, company, f"{path}/record", first)
            assert r.status_code == 200 and r.json()["result"] == "new", r.text[:300]
            assert await _storage(real_engine, cid, path) == after
    elif case in ("older correction replayed after a newer one", "stale request after a correction",
                  "concurrent conflicting corrections"):
        def correction(change, reconciled):
            body = {**first, "idempotency_key": uuid.uuid4().hex, "reconciled": reconciled, "target": held,
                    "boxes": _stated(shown, change)}
            return {k: v for k, v in body.items() if k not in ("figures_confirmed", "digest")}

        def taxes(storage):
            return [D_(b["tax"]) for b in _stored_submission(storage, held)["boxes"]]

        older = correction(5, fresh["reconciled"])
        if case == "concurrent conflicting corrections":
            import asyncio
            rivals = [older, correction(9, fresh["reconciled"])]
            responses = await asyncio.gather(*(post(real_client, company, f"{path}/record", b) for b in rivals))
            assert sorted(r.status_code for r in responses) == [200, 409], \
                [(r.status_code, r.text[:200]) for r in responses]
            [won] = [b for b, r in zip(rivals, responses) if r.status_code == 200]
            [lost] = [r for r in responses if r.status_code == 409]
            # Both were built on the same review; the one that lost it is refused, never applied over the winner.
            assert _refused_key(lost, "tax_return.err_record_stale"), lost.text[:300]
            after = await _storage(real_engine, cid, path)
            assert _held_events(after) == _held_events(before)
            assert taxes(after) == [D_(b["tax"]) for b in won["boxes"]]
            assert len(_stored_submission(after, held)["corrections"]) == 1, "a lost update was applied"
            return
        await again(older)
        reviewed = (await _shown(real_client, company, path))["recovery"]["fingerprint"]
        assert reviewed != fresh["reconciled"], "a correction left the review fingerprint as it was"
        if case == "stale request after a correction":
            # The first figures again, under a fresh key and the review made before the correction.
            stale = {**first, "idempotency_key": uuid.uuid4().hex, "target": held}
            settled = await _storage(real_engine, cid, path)
            r = await post(real_client, company, f"{path}/record", stale)
            assert _refused_key(r, "tax_return.err_record_stale"), r.text[:300]
            assert await _storage(real_engine, cid, path) == settled
            return
        newest = correction(11, reviewed)
        settled = await again(newest)
        r = await post(real_client, company, f"{path}/record", older)
        assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
        assert await _storage(real_engine, cid, path) == settled, "the older request's replay changed the record"
        assert taxes(settled) == [D_(b["tax"]) for b in newest["boxes"]]
        assert [D_(b["tax"]) for b in _stored_submission(settled, held)["corrections"][-1]["previous"]["boxes"]] == \
            [D_(b["tax"]) for b in older["boxes"]], "the earlier correction is not auditable"
    elif case == "reference corrected":
        after = await again({**first, **fresh, "reference": "REC-9", "target": held})
        assert _stored_submission(after, held)["external"]["reference"] == "REC-9"
        assert _stored_submission(after, held)["corrections"][0]["previous"]["reference"] == "REC-1"
        # The answer the return shows, also from the recorded operation where there is one.
        assert (await _shown(real_client, company, path))["authority"]["ids"]["reference"] == "REC-9"
    elif case == "distinct amendment sharing a reference":
        other = _recording(shown, "REC-1", acknowledgement="ACK-2")
        r = await post(real_client, company, f"{path}/record", other)
        assert r.status_code == 200 and r.json()["result"] == "new", r.text[:300]
        _written(before, await _storage(real_engine, cid, path), other, _identity_of(shown), held)
    elif case == "several plausible matches":
        other = _recording(shown, "REC-1", acknowledgement="ACK-2")
        assert (await post(real_client, company, f"{path}/record", other)).status_code == 200
        shown = await _shown(real_client, company, path)
        before = await _storage(real_engine, cid, path)
        vague = {k: v for k, v in _recording(shown, "REC-1").items() if k != "acknowledgement"}
        r = await post(real_client, company, f"{path}/record", vague)
        assert _refused_key(r, "tax_return.err_record_ambiguous"), r.text[:300]
        assert {h["submission"] for h in r.json()["detail"]["held"]} == \
            {held, SUBMISSION + other["idempotency_key"]}, r.json()["detail"]
        assert await _storage(real_engine, cid, path) == before
    elif case == "identifiers typed with other spacing":
        # As pasted from the authority's receipt: spaces, a no-break space and a zero-width space around the ids.
        typed = {"reference": " REC-1\u00a0", "acknowledgement": "\u200bACK-1  "}
        _converged(before, await again({**first, **fresh, **typed}, "unchanged"), fresh["idempotency_key"], held)
    elif case == "reference of spaces only":
        r = await post(real_client, company, f"{path}/record", {**first, **fresh, "reference": " \u00a0 "})
        assert r.status_code == 422, r.text[:300]
        assert await _storage(real_engine, cid, path) == before
    else:
        assert shown["submitted"], shown
        body = _recording(shown, "REC-1", acknowledgement="ACK-1", submitted_on=first["submitted_on"])
        assert body["kind"] == "amended"
        after = await again(body)
        assert not after["state"].get("amendments") and after["state"]["filed"]["submission"] == held, after["state"]
        assert after["state"]["filed"]["external"]["acknowledgement"] == "ACK-1"


@pytest.mark.parametrize("country,reference", [("zzES", "REC-1 "), ("zzPH", " REC-1")])
async def test_a_padded_reference_converges_on_the_held_submission(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country, reference):
    """The same external submission recorded again with its reference padded by a space (a paste
    from the authority's receipt), through the page's default action on a return that stands as
    submitted, is the held submission: no other statutory submission is written."""
    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    await _prepared_at(real_client, company, path)
    first = _recording(await _shown(real_client, company, path), "REC-1")
    assert (await post(real_client, company, f"{path}/record", first)).status_code == 200
    before = await _storage(real_engine, company["company_id"], path)
    again = _recording(await _shown(real_client, company, path), reference)
    await post(real_client, company, f"{path}/record", again)
    after = await _storage(real_engine, company["company_id"], path)
    assert _held_events(after) == _held_events(before), (
        "another statutory submission was written", _held_events(after), after["state"].get("status"))


async def test_the_page_records_a_held_submission_typed_with_spacing_as_the_same_one(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    """The return page's record form, filled from the authority's receipt with the reference
    padded, records nothing new about the submission it already holds: its default action (an
    amendment of the one that stands) converges on the held original as a receipt."""
    path = _PATHS["zzES"]
    company = await _recorded_company(real_engine, real_client, "zzES")
    cid = company["company_id"]
    await _prepared_at(real_client, company, path)
    first = _recording(await _shown(real_client, company, path), "REC-1")
    assert (await post(real_client, company, f"{path}/record", first)).status_code == 200
    held = SUBMISSION + first["idempotency_key"]
    page_path = f"/reports{path}"
    page = await ui(company, "GET", page_path)
    shown = await _shown(real_client, company, path)
    hidden = {name: _hidden_in(page.text, name) for name in ("kind", "reconciled", "amends", "digest")}
    assert hidden["kind"] == "amended", hidden
    form = {"idempotency_key": uuid.uuid4().hex, "submitted_on": first["submitted_on"], "reference": "  REC-1 ",
            "outcome": "accepted", "figures_confirmed": "true", **{k: v for k, v in hidden.items() if v is not None}}
    before = await _storage(real_engine, cid, path)
    r = await ui(company, "POST", f"{page_path}/record", data=form)
    assert r.status_code == 200, r.text[-2000:]
    _converged(before, await _storage(real_engine, cid, path), form["idempotency_key"], held)
    assert (await _shown(real_client, company, path))["recovery"]["fingerprint"] == shown["recovery"]["fingerprint"]



_ANSWERED_AS_TYPED = [
    ("plain both", "ES-AUTH-1", "ES-AUTH-1"),
    ("record padded", "ES-AUTH-1", " ES-AUTH-1\u200b "),
    ("inner spacing both", "ES-AUTH  1", "ES-AUTH  1"),
    ("inner spacing answer only", "ES-AUTH  1", "ES-AUTH 1"),
    ("zero-width both", "ES-AUTH-1\u200b", "ES-AUTH-1\u200b"),
    ("zero-width answer only", "\ufeffES-AUTH-1", "ES-AUTH-1")]


@pytest.mark.parametrize("answered,typed", [(a, t) for _, a, t in _ANSWERED_AS_TYPED],
                         ids=[n for n, _, _ in _ANSWERED_AS_TYPED])
async def test_an_answer_recorded_on_its_operation_converges_when_recorded_again_as_typed(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, answered, typed):
    """The authority's reference a person types on an operation whose answer never came (the
    operation's outcome route) and then types again, the same way or with other spacing, on the
    return page's record form is one submission: the page's default action converges on the
    filing the operation answered, with nothing else written, sent or posted. Both are a
    person's statement of the same authority id, so one id typed two ways identifies one
    submission whichever form it entered by."""
    path = _PATHS["zzES"]
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, path)
    body, r = await _submission(real_client, company, "file", path,
                                reconciled=(await _recovery(real_client, company, path))["fingerprint"])
    assert r.status_code == 200, r.text[:300]
    held = SUBMISSION + body["idempotency_key"]
    company = await _return_copy(real_engine, real_client, company, country="zzES")
    cid = company["company_id"]
    [op] = [o[0] for o in await _ops(real_engine, cid)][:1]
    r = await post(real_client, company, f"/compliance/operations/{op}/outcome", {"state": "accepted", "reference": answered})
    assert r.status_code == 200, r.text[:300]
    shown = await _shown(real_client, company, path)
    assert shown["recovery"]["accepted"] == held, shown["recovery"]
    before = await _storage(real_engine, cid, path)
    again = _recording(shown, typed)
    r = await post(real_client, company, f"{path}/record", again)
    after = await _storage(real_engine, cid, path)
    assert _held_events(after) == _held_events(before), (
        "another statutory submission was written", r.status_code, r.text[:300], _held_events(after))
    assert r.status_code == 200, r.text[:300]
    assert after["state"] == before["state"], "the return changed"
    assert tuple(after[k] for k in ("operations", "sends", "journal", "lock")) == \
        tuple(before[k] for k in ("operations", "sends", "journal", "lock")), "something was sent, posted or answered"

_TRUTH_CASES = [(country, case) for country in ("zzES", "zzPH")
                for case in ("superseded rejected filing corrected", "rejected original corrected to accepted")] + [
    ("zzES", case) for case in ("sent filing supplemented", "sent filing contradicted", "unanswered operation answered")]


@pytest.mark.parametrize("country,case", _TRUTH_CASES, ids=[f"{c}-{x}" for c, x in _TRUTH_CASES])
async def test_recording_about_a_held_submission_keeps_its_lineage_and_the_authority_s_answer(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country, case):
    """Information recorded about a submission the return holds or once held, named by the
    person: a rejected filing a later one replaced takes its corrected reference in the history
    read from the ledger (recording it again converges on it) and is never brought back, and an
    answer changed on it is refused, since the filing after it stands on it; a recorded original
    corrected from rejected to accepted becomes the effective submission, locks the period as a
    filing does and is what the next amendment corrects; a filing sent from here takes an
    acknowledgement the authority never gave as recorded beside its answer, and keeps its
    frozen figures against contradicting ones; an operation restored waiting for its answer
    takes the answer recorded for it through the operation's own outcome, with nothing sent."""
    import celerp_l10n_zzes.compliance as zzes

    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    end = _IDENTITY[path][3]
    await _prepared_at(real_client, company, path)
    if case == "unanswered operation answered":
        body, r = await _submission(real_client, company, "file", path,
                                    reconciled=(await _recovery(real_client, company, path))["fingerprint"])
        assert r.status_code == 200, r.text[:300]
        held = SUBMISSION + body["idempotency_key"]
        company = await _return_copy(real_engine, real_client, company, country=country)
    elif case.startswith("sent filing"):
        body, r = await _submission(real_client, company, "file", path,
                                    reconciled=(await _recovery(real_client, company, path))["fingerprint"])
        assert r.status_code == 200 and await _run() == 1, r.text[:300]
        held = SUBMISSION + body["idempotency_key"]
    elif case == "superseded rejected filing corrected":
        await _recorded(real_client, company, path, "PRIOR-0", outcome="rejected")
        await _recorded(real_client, company, path, "REC-1")
    else:
        held = await _recorded(real_client, company, path, "REC-1", outcome="rejected")
    cid = company["company_id"]
    shown = await _shown(real_client, company, path)
    before = await _storage(real_engine, cid, path)
    if case == "superseded rejected filing corrected":
        held = next(k for t, k, d in before["events"] if (d.get("external") or {}).get("reference") == "PRIOR-0")
    zzes.CALLS.clear()
    before["sends"] = []

    async def recorded(reference, *, result="updated", **kw):
        body = _recording(shown, reference, kind="filed", **kw)
        r = await post(real_client, company, f"{path}/record", body)
        assert r.status_code == 200 and r.json()["result"] == result, r.text[:300]
        after = await _storage(real_engine, cid, path)
        assert _held_events(after) == _held_events(before), "another statutory submission was written"
        assert {o[0] for o in after["operations"]} == {o[0] for o in before["operations"]}, "another operation"
        assert (after["sends"], after["journal"]) == ([], before["journal"]), "something was sent or posted"
        return body, after

    async def refused(key, reference, **kw):
        r = await post(real_client, company, f"{path}/record", _recording(shown, reference, kind="filed", **kw))
        assert _refused_key(r, key), r.text[:300]
        assert await _storage(real_engine, cid, path) == before

    if case == "superseded rejected filing corrected":
        assert _stored_submission(before, held) is None, "the replaced filing is still stored"
        _, after = await recorded("PRIOR-0X", outcome="rejected", target=held)
        assert after["state"] == before["state"], "the replaced filing changed the return"
        shown, before = await _shown(real_client, company, path), after
        again, after = await recorded("PRIOR-0X", outcome="rejected", result="unchanged")
        _converged(before, after, again["idempotency_key"], held)
        shown, before = await _shown(real_client, company, path), after
        await refused("tax_return.err_record_lineage", "PRIOR-0X", target=held)
    elif case == "rejected original corrected to accepted":
        assert (before["lock"] or "") < end and shown["recovery"]["accepted"] is None, (before["lock"], shown["recovery"])
        _, after = await recorded("REC-1", target=held)
        assert after["lock"] == end, (before["lock"], after["lock"])
        assert _stored_submission(after, held)["external"]["outcome"] == "accepted"
        view = await _shown(real_client, company, path)
        assert view["recovery"]["accepted"] == held, view["recovery"]
        amendment = _recording(view, "REC-2")
        r = await post(real_client, company, f"{path}/record", amendment)
        assert r.status_code == 200, r.text[:300]
        _written(after, await _storage(real_engine, cid, path), amendment, _IDENTITY[path], held)
    elif case == "unanswered operation answered":
        [(op, state)] = [(o[0], o[2]) for o in before["operations"]]
        assert state == "outcome_unknown", before["operations"]
        _, after = await recorded("ES-AUTH-1", target=held)
        assert [o[2] for o in after["operations"] if o[0] == op][-1] == "accepted", after["operations"]
        view = await _shown(real_client, company, path)
        assert (view["recovery"]["accepted"], view["authority"]["ids"].get("reference")) == (held, "ES-AUTH-1"), view
        assert after["lock"] == end and after["state"]["filed"]["submission"] == held, after["state"]
    else:
        reference = next(iter(shown["authority"]["ids"].values()))
        frozen = _stored_submission(before, held)
        if case == "sent filing supplemented":
            _, after = await recorded(reference, acknowledgement="ACK-E")
            stored = _stored_submission(after, held)
            assert stored["supplement"]["acknowledgement"] == "ACK-E" and "external" not in stored, stored
            assert stored["boxes"] == frozen["boxes"] and after["operations"] == before["operations"]
        else:
            await refused("tax_return.err_record_contradicts", reference, boxes=_stated(shown, 7), target=held)


_HELD_CASES = [(country, case) for country in ("zzES", "zzPH")
               for case in ("accepted filing", "rejected filing replaced", "rejected amendment",
                            "same reference another day")] + [("zzES", "sent filing by its authority id")]


@pytest.mark.parametrize("country,case", _HELD_CASES, ids=[f"{c}-{x}" for c, x in _HELD_CASES])
async def test_a_submission_the_return_ever_held_converges_when_recorded_again(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country, case):
    """A submission the return holds or once held, entered again under a fresh key: an accepted
    filing, a rejected filing a later one replaced (in the ledger only), a rejected amendment,
    and a filing the module sent, by the id the authority answered it with. Each converges on
    the one held: a receipt naming it, the return unchanged (the replaced filing is not brought
    back); the same reference given another day with no acknowledgement on either cannot be told
    apart, so nothing is written until the person says which. The control: the person says it is
    another submission, and it records as the next one."""
    import celerp_l10n_zzes.compliance as zzes

    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    cid = company["company_id"]
    kind, outcome = "filed", "accepted"
    if case == "accepted filing":
        await _prior(real_client, company, path, "filed accepted")
        reference = "PRIOR-0"
    elif case == "rejected filing replaced":
        await _prior(real_client, company, path, "filed rejected")
        await _recorded(real_client, company, path, "REC-1")
        reference, outcome = "PRIOR-0", "rejected"
    elif case == "rejected amendment":
        await _prior(real_client, company, path, "accepted then rejected amendment")
        reference, kind, outcome = "PRIOR-1", "amended", "rejected"
    elif case == "same reference another day":
        await _prior(real_client, company, path, "prepared")
        await _recorded(real_client, company, path, "REC-1", submitted_on="2026-10-20")
        reference, kind = "REC-1", "amended"
    else:
        for answer in ("rejected", "accepted"):
            reconciled = (await _recovery(real_client, company, path))["fingerprint"]
            zzes.SCRIPT.update({"send": "rejected"} if answer == "rejected" else {})
            try:
                _, r = await _submission(real_client, company, "file", path, reconciled=reconciled)
                assert r.status_code == 200, r.text[:300]
                assert await _run() == 1
            finally:
                zzes.SCRIPT.clear()
        reference = "ES-2026-3T"
    shown = await _shown(real_client, company, path)
    baseline = shown["recovery"]["accepted"]
    assert baseline, shown["recovery"]
    before = await _storage(real_engine, cid, path)
    held = baseline if case.startswith("sent") else next(
        k for t, k, d in before["events"]
        if t in _SUBMITTED_EVENTS and (d.get("external") or {}).get("reference") == reference)
    body = _recording(shown, reference, kind=kind, outcome=outcome)
    r = await post(real_client, company, f"{path}/record", body)
    if case == "same reference another day":
        assert _refused_key(r, "tax_return.err_record_ambiguous"), r.text[:300]
        assert [h["submission"] for h in r.json()["detail"]["held"]] == [held], r.json()["detail"]
        assert await _storage(real_engine, cid, path) == before
    else:
        assert r.status_code == 200 and r.json()["result"] == "unchanged", r.text[:300]
        after = await _storage(real_engine, cid, path)
        _converged(before, after, body["idempotency_key"], held)
        before = after

    # The person says it is another submission: it records as the next one.
    control = {**_recording(shown, reference, acknowledgement="ACK-2"), "target": "new"}
    r = await post(real_client, company, f"{path}/record", control)
    assert r.status_code == 200, r.text[:300]
    assert control["kind"] == "amended", control
    _written(before, await _storage(real_engine, cid, path), control, _identity_of(shown), baseline)


async def test_a_submission_whose_operation_the_company_lost_stands_unanswered(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    """A stored filing naming an operation the company does not hold, with no answer kept for
    it, read by the one reader of where the return's submissions stand: it stands with its
    answer unknown, so it is never the accepted submission an amendment corrects."""
    from celerp.compliance import returns
    from celerp.projections.handlers.tax_return import apply_tax_return_event

    company = await _recorded_company(real_engine, real_client, "zzES")
    lost = str(uuid.uuid4())
    state = apply_tax_return_event({}, "tax_return.filed", {
        "operation_id": lost, "submission": SUBMISSION + "lost", "date": "2026-10-20",
        "module": COUNTRY_MODULE["zzES"], "module_name": "zzES"})
    async with maker(real_engine)() as s:
        sent = await returns._sent(s, company["company_id"], _ENTITY[RETURN], state)
        authority = await returns._authority(s, company["company_id"], _ENTITY[RETURN], state)
    assert sent == [{"operation": lost, "state": "outcome_unknown", "message": "", "ids": {},
                     "submission": SUBMISSION + "lost"}], sent
    assert authority == sent[0] and returns._accepted(sent) is None, authority


_LINEAGE_CASES = [("zzES", "shared reference"), ("zzPH", "shared reference"), ("zzES", "hand filing"),
                  ("zzPH", "hand filing"), ("zzES", "sent filing, recorded amendment, sent amendment"),
                  ("zzES", "sent filing, recorded rejected amendment, sent amendment"),
                  ("zzES", "after a portable restore"), ("zzPH", "after a portable restore"),
                  ("zzES", "same submission at once"), ("zzPH", "same submission at once"),
                  ("zzES", "filing and record at once")]


@pytest.mark.parametrize("country,case", _LINEAGE_CASES, ids=[f"{c}-{x}" for c, x in _LINEAGE_CASES])
async def test_an_external_submission_s_identity_and_lineage_through_mixed_histories(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, monkeypatch, country, case):
    """Histories that mix submissions sent, filed by hand and recorded: distinct amendments that
    share the authority's reference are told apart by their acknowledgement; an amendment of a
    filing made by hand corrects it by its id, with no operation or answer invented; one sent
    after a recorded amendment cites it, and after a rejected recorded amendment cites the
    accepted filing as what it amends; the same submission recorded again converges on it, also
    after a restore; two requests for one submission at once, or a filing and a record at once,
    stand as one submission."""
    import asyncio

    import celerp_l10n_zzes.compliance as zzes

    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    cid = company["company_id"]
    identity = _IDENTITY[path]
    await _prepared_at(real_client, company, path)

    async def record(body):
        before = await _storage(real_engine, cid, path)
        r = await post(real_client, company, f"{path}/record", body)
        assert r.status_code == 200, r.text[:300]
        return before

    if case == "shared reference":
        filing = await _recorded(real_client, company, path, "PRIOR-0")
        first = _recording(await _shown(real_client, company, path), "SAME", acknowledgement="ACK-1")
        _written(await record(first), await _storage(real_engine, cid, path), first, identity, filing)
        second = _recording(await _shown(real_client, company, path), "SAME", acknowledgement="ACK-2")
        _written(await record(second), await _storage(real_engine, cid, path), second, identity,
                 SUBMISSION + first["idempotency_key"])
        shown = await _shown(real_client, company, path)
        before = await _storage(real_engine, cid, path)
        retry = {**second, "idempotency_key": uuid.uuid4().hex, "reconciled": shown["recovery"]["fingerprint"],
                 "digest": shown["digest"]}
        r = await post(real_client, company, f"{path}/record", retry)
        assert r.status_code == 200 and r.json()["result"] == "unchanged", r.text[:300]
        _converged(before, await _storage(real_engine, cid, path), retry["idempotency_key"],
                   SUBMISSION + second["idempotency_key"])
    elif case == "hand filing":
        with monkeypatch.context() as m:
            m.setattr(operations, "awaits_transport", lambda module, kind: False)
            body, r = await _submission(real_client, company, "file", path,
                                        reconciled=(await _recovery(real_client, company, path))["fingerprint"])
        assert r.status_code == 200, r.text[:300]
        shown = await _shown(real_client, company, path)
        assert shown["recovery"].get("accepted") == SUBMISSION + body["idempotency_key"], shown["recovery"]
        # The hand filing holds no identifier, so the person establishes the amendment as another
        # submission (``target`` new, with its own acknowledgement) rather than the filing itself.
        amendment = _recording(shown, "REC-1", target="new", acknowledgement=_ack("REC-1"))
        data = _written(await record(amendment), await _storage(real_engine, cid, path), amendment, identity,
                        SUBMISSION + body["idempotency_key"])
        filed = (await _storage(real_engine, cid, path))["state"]["filed"]
        assert filed.get("operation_id") is None and "authority" not in filed, filed
        assert data["external"]["amends"] != "--"
    elif case.startswith("sent filing"):
        _, r = await _submission(real_client, company, "file", path,
                                 reconciled=(await _recovery(real_client, company, path))["fingerprint"])
        assert r.status_code == 200 and await _run() == 1, r.text[:300]
        sent = r.json()["operation_id"]
        outcome = "rejected" if "rejected" in case else "accepted"
        await _recorded(real_client, company, path, "REC-1", outcome=outcome)
        _, r = await _submission(real_client, company, "amend", path,
                                 reconciled=(await _recovery(real_client, company, path))["fingerprint"])
        assert r.status_code == 200, r.text[:300]
        assert await _run(24 * 60 + 1) == 1
        async with real_engine.connect() as c:
            request = json.loads((await c.execute(text(
                "SELECT request FROM statutory_operations WHERE company_id=:c AND series LIKE 'return:%' "
                "AND request IS NOT NULL ORDER BY id DESC LIMIT 1"), {"c": cid})).scalar_one())
        recorded = {"state": outcome, "authority_ids": {"reference": "REC-1"}}
        assert {k: request["previous"].get(k) for k in recorded} == recorded, request["previous"]
        if outcome == "accepted":
            assert {k: request["accepted"].get(k) for k in recorded} == recorded, request["accepted"]
        else:
            assert request["accepted"]["operation_id"] == sent, request["accepted"]
    elif case == "after a portable restore":
        filing = await _recorded(real_client, company, path, "REC-1")
        copy = await _return_copy(real_engine, real_client, company, country=country)
        shown = await _shown(real_client, copy, path)
        before = await _storage(real_engine, copy["company_id"], path)
        again = _recording(shown, "REC-1", kind="filed")
        r = await post(real_client, copy, f"{path}/record", again)
        assert r.status_code == 200 and r.json()["result"] == "unchanged", r.text[:300]
        after = await _storage(real_engine, copy["company_id"], path)
        _converged(before, after, again["idempotency_key"], filing)
        amendment = _recording(shown, "REC-2")
        r = await post(real_client, copy, f"{path}/record", amendment)
        assert r.status_code == 200, r.text[:300]
        _written(after, await _storage(real_engine, copy["company_id"], path), amendment, identity, filing)
    elif case == "same submission at once":
        shown = await _shown(real_client, company, path)
        bodies = [_recording(shown, "REC-1"), _recording(shown, "REC-1")]
        before = await _storage(real_engine, cid, path)
        responses = await asyncio.gather(*(post(real_client, company, f"{path}/record", b) for b in bodies))
        assert sorted(r.status_code for r in responses) == [200, 409], [(r.status_code, r.text[:200]) for r in responses]
        [won] = [b for b, r in zip(bodies, responses) if r.status_code == 200]
        [lost] = [r for r in responses if r.status_code == 409]
        # The company lock lets one through; the other was built on the page before that write.
        assert _refused_key(lost, "tax_return.err_record_stale"), lost.text[:300]
        after = await _storage(real_engine, cid, path)
        _written(before, after, won, identity, None)
        # The loser sent again from the refreshed page converges on the winner.
        again = _recording(await _shown(real_client, company, path), "REC-1", kind="filed")
        r = await post(real_client, company, f"{path}/record", again)
        assert r.status_code == 200 and r.json()["result"] == "unchanged", r.text[:300]
        _converged(after, await _storage(real_engine, cid, path), again["idempotency_key"],
                   SUBMISSION + won["idempotency_key"])
    else:  # filing and record at once
        shown = await _shown(real_client, company, path)
        digest = await _prepared_at(real_client, company, path)
        zzes.CALLS.clear()
        before = await _storage(real_engine, cid, path)
        responses = await asyncio.gather(
            post(real_client, company, f"{path}/file", {"idempotency_key": uuid.uuid4().hex, "digest": digest,
                                                       "reconciled": shown["recovery"]["fingerprint"]}),
            post(real_client, company, f"{path}/record", _recording(shown, "REC-RACE")))
        await _run(24 * 60 + 1)
        assert sorted(r.status_code for r in responses) == [200, 409], [(r.status_code, r.text[:200]) for r in responses]
        after = await _storage(real_engine, cid, path)
        new = [t for t, _, _ in after["events"][len(before["events"]):] if t in _SUBMITTED_EVENTS]
        assert new == ["tax_return.filed"], new
        assert len(after["sends"]) == (1 if responses[0].status_code == 200 else 0), after["sends"]


# RECOVERY-UI: only a person records an external submission, so the return page is the only door
# to ``record``. One cell per refusal the record path can raise (the census reads them from the
# writer at run time), driven through the page from the state that reaches it; the oracle is
# storage. Four kinds: a step the refusal names is taken on the same page form (``_STEPS``); a
# submission the return holds comes back as the form kept, with the warning or the choice of
# which one it is (``_IDENTIFY``); a state with no page step shows no record form (``_NO_FORM``);
# a request the page never builds (``_NEVER_BUILT``) is refused when built by hand, and the form
# as rendered records.
_RECORD_PATHS = {"zzES": RETURN, "zzPH": MANUAL_RETURN}
_EN = json.loads((Path(__file__).resolve().parents[1] / "ui" / "locales" / "en.json").read_text())


def _page(path: str) -> str:
    return "/reports/tax-returns" + path.removeprefix("/tax-returns")


def _form_of(page: str) -> str | None:
    """The record form of a return page as the browser posts it (its row template left out)."""
    found = re.search(r'<form[^>]*hx-post="[^"]*/record".*?</form>', page, re.S)
    return found and re.sub(r"<template>.*?</template>", "", found.group(0), flags=re.S)


def _fields(form: str) -> dict[str, list[str]]:
    """Every field the form sends as rendered: inputs by value (a checkbox or radio only when
    checked), each select's selected option (else its first)."""
    sent: dict[str, list[str]] = {}
    for tag in re.findall(r"<input\b[^>]*>", form):
        attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
        if "name" not in attrs or (attrs.get("type") in ("checkbox", "radio")
                                   and not re.search(r"\schecked\b", tag)):
            continue
        sent.setdefault(attrs["name"], []).append(html.unescape(attrs.get("value", "")))
    for name, body in re.findall(r'<select[^>]*name="([^"]+)"[^>]*>(.*?)</select>', form, re.S):
        options = re.findall(r"<option([^>]*)>", body)
        chosen = next((o for o in options if re.search(r"\sselected\b", o)), options[0])
        sent[name] = [html.unescape(re.search(r'value="([^"]*)"', chosen).group(1))]
    return sent


def _entered(sent: dict, reference: str, *, confirm: bool = True, **over) -> dict:
    """The form as a person fills it: the day (today), the reference, accepted, the figures
    confirmed or the box rows as shown, then ``over`` (a field set to None is left empty)."""
    filled = {**sent, "submitted_on": [business_today(None).isoformat()], "reference": [reference],
              "outcome": ["accepted"], **({"figures_confirmed": ["1"]} if confirm else {})}
    for k, v in over.items():
        filled[k] = [] if v is None else (v if isinstance(v, list) else [v])
    return filled


def _said(r, key: str) -> bool:
    """The response shows the catalog's message for ``key`` (its longest literal part)."""
    part = max(re.split(r"\{[^}]*\}", _EN[key]), key=len).strip()
    return part in html.unescape(r.text)


def _holds(storage: dict, value: str) -> bool:
    """The write stored what the person entered: in the projection row or the event it appended."""
    return value in repr(storage["state"]) or any(value in repr(e) for e in storage["events"])


async def _form(company, path: str) -> str:
    form = _form_of((await ui(company, "GET", _page(path))).text)
    assert form, "the page offers no record form"
    return form


async def _record_page(company, path: str, data: dict):
    return await ui(company, "POST", f"{_page(path)}/record", data=data)


def _rows(sent: dict, change) -> dict:
    """The box rows as shown, changed by ``change`` (a list of rows -> a list of rows)."""
    rows = [dict(zip(BOX_KEYS, r)) for r in zip(*(sent[k] for k in BOX_KEYS))]
    assert rows, "the record form shows no box rows"
    rows = change(rows)
    return {k: [r[k] for r in rows] for k in BOX_KEYS}


BOX_KEYS = ("box", "label", "base", "tax")


def _row0(**change):
    return lambda rows: [{**rows[0], **change}, *rows[1:]]


# step -> (state, the form as refused, the form after the named step, the value the step stores).
# The refused form and the step are posted under the same operation key, the form's own.
_STEPS = {
    "tax_return.err_record_day": (
        "prepared", lambda s: _entered(s, "REC-7", submitted_on="2999-01-01"), lambda s: _entered(s, "REC-7"),
        "REC-7"),
    "tax_return.err_record_box_twice": (
        "prepared", lambda s: _entered(s, "REC-7", confirm=False, **_rows(s, lambda rows: rows + rows[:1])),
        lambda s: _entered(s, "REC-7", confirm=False), "REC-7"),
    "tax_return.err_record_rows": (
        "prepared", lambda s: _entered(s, "REC-7", confirm=False, **_rows(s, _row0(tax=""))),
        lambda s: _entered(s, "REC-7", confirm=False), "REC-7"),
    "tax_return.err_record_figures": (
        "prepared", lambda s: _entered(s, "REC-7", confirm=False, **{k: None for k in BOX_KEYS}),
        lambda s: _entered(s, "REC-7", **{k: None for k in BOX_KEYS}), "REC-7"),
    "acct.err_amount_minor_unit": (
        "prepared", lambda s: _entered(s, "REC-7", confirm=False, **_rows(s, _row0(base="10.001"))),
        lambda s: _entered(s, "REC-7", confirm=False, **_rows(s, _row0(base="10.01"))), "REC-7"),
    "money.err_amount_too_large": (
        "prepared", lambda s: _entered(s, "REC-7", confirm=False, **_rows(s, _row0(base="9" * 30))),
        lambda s: _entered(s, "REC-7", confirm=False), "REC-7"),
    "error.invalid_input_fields": (
        "prepared", lambda s: _entered(s, "REC-7", confirm=False, **_rows(s, _row0(tax="abc"))),
        lambda s: _entered(s, "REC-7", confirm=False), "REC-7"),
}
# A refusal that comes back as the refreshed return (the history or the figures moved after the
# page was shown): the step is the re-rendered form, sent as it comes back with what was typed.
_REFRESHED = {"tax_return.err_record_stale": "another submission", "tax_return.err_stale": "figures confirmed"}
# A state with no step on this page: the page shows no record form in it.
# A submission the return holds (or may hold): state -> the form as first sent and the message
# it comes back with, then each step taken on the form as it comes back (its fields, the held
# ids the page lists as choices) with the message the page shows for it; the last one says what
# the record did. A filing sent from here is first one the entry may be (its reference), and
# differs from it once chosen.
_IDENTIFY = {
    "tax_return.err_record_existing": ("recorded with acknowledgement", (
        lambda s: _entered(s, "REC-1", confirm=False, acknowledgement="ACK-1", **_rows(s, _row0(tax="1.00"))),
        "tax_return.err_record_existing",
        [(lambda kept, choices: kept, "tax_return.record_updated")])),
    "tax_return.err_record_ambiguous": ("recorded on another day", (
        lambda s: _entered(s, "REC-1"), "tax_return.err_record_ambiguous",
        [(lambda kept, choices: {**kept, "target": [choices[0]]}, "tax_return.record_updated")])),
    "tax_return.err_record_contradicts": ("sent filing", (
        lambda s: _entered(s, s["reference"][0], confirm=False, **_rows(s, _row0(tax="1.00"))),
        "tax_return.err_record_ambiguous",
        [(lambda kept, choices: {**kept, "target": [choices[0]]}, "tax_return.err_record_contradicts"),
         (lambda kept, choices: {**kept, "target": ["new"]}, "tax_return.record_new")])),
    "tax_return.err_record_lineage": ("rejected then replaced", (
        lambda s: _entered(s, "PRIOR-0"), "tax_return.err_record_ambiguous",
        [(lambda kept, choices: {**kept, "target": [choices[0]]}, "tax_return.err_record_lineage"),
         (lambda kept, choices: {**kept, "outcome": ["rejected"]}, "tax_return.record_unchanged")])),
}
_NO_FORM = ("tax_return.err_record_unaffected", "tax_return.err_period_changed", "tax_return.err_unanswered",
            "tax_return.err_overlap")
# A request the page never builds: by hand it is refused, the form as rendered records.
_NEVER_BUILT = {
    "tax_return.err_record_figures_both": (
        "prepared", lambda view: _recording(view, "REC-9", boxes=_stated(view), figures_confirmed=True,
                                            digest=view["digest"])),
    "tax_return.err_record_amends": (
        "accepted then rejected amendment", lambda view: _recording(view, "REC-9", amends=SUBMISSION + "other")),
    "tax_return.err_nothing_filed": (
        "prepared", lambda view: _recording(view, "REC-9", kind="amended", amends=SUBMISSION + "other")),
    "tax_return.err_record_target": ("prepared", lambda view: _recording(view, "REC-9", target=SUBMISSION + "other")),
}
_KEY_REUSED = "request.key_reused"
_CELLS = [*_STEPS, *_IDENTIFY, *_REFRESHED, *_NO_FORM, *_NEVER_BUILT, _KEY_REUSED]
# The waiting state and a filing sent from here need a transport: only zzES has one.
_SENT_ONLY = ("tax_return.err_unanswered", "tax_return.err_record_contradicts")
_RECORD_GRID = [(c, k) for c in _RECORD_PATHS for k in _CELLS if not (k in _SENT_ONLY and c == "zzPH")]


async def _state(real_engine, real_client, monkeypatch, country: str, state: str) -> tuple[dict, str]:
    """A restored company with its return brought to ``state``; answers it and the return's path."""
    path = _RECORD_PATHS[country]
    if state == "not restored":
        company = await _governed_company(real_engine, real_client, country)
        await _prepared_at(real_client, company, path)
        return company, path
    company = await _recorded_company(real_engine, real_client, country)
    if state == "recorded on another day":
        await _prior(real_client, company, path, "prepared")
        await _recorded(real_client, company, path, "REC-1", submitted_on="2026-10-20")
    elif state == "recorded with acknowledgement":
        await _prior(real_client, company, path, "prepared")
        await _recorded(real_client, company, path, "REC-1", acknowledgement="ACK-1")
    elif state == "rejected then replaced":
        await _prior(real_client, company, path, "filed rejected")
        await _recorded(real_client, company, path, "REC-1")
    elif state == "sent filing":
        await _prior(real_client, company, path, "prepared")
        _, r = await _submission(real_client, company, "file", path,
                                 reconciled=(await _recovery(real_client, company, path))["fingerprint"])
        assert r.status_code == 200 and await _run() == 1, r.text[:300]
    elif state == "waiting":
        await _prior(real_client, company, path, "prepared")
        r = await _submit_as(real_client, company, path, monkeypatch, "transport", "none", "filed", "SENT-1")
        assert r.status_code == 200, r.text[:300]
    elif state in ("period moved", "overlapped"):
        await _prior(real_client, company, path, "filed accepted")
        if state == "period moved":
            _calendar(monkeypatch, country, moved={_IDENTITY[path][1]: {"start": "2026-07-15", "end": "2026-10-14"}})
        else:
            _calendar(monkeypatch, country, rows=[{"period": "2026-09", "start": "2026-09-01", "end": "2026-09-30"}])
            path = f"{path.rsplit('/', 1)[0]}/2026-09"
    else:
        await _prior(real_client, company, path, state)
    return company, path


_NO_FORM_STATE = {"tax_return.err_record_unaffected": "not restored", "tax_return.err_period_changed": "period moved",
                  "tax_return.err_unanswered": "waiting", "tax_return.err_overlap": "overlapped"}


@pytest.mark.parametrize("country,key", _RECORD_GRID, ids=[f"{c}-{k}" for c, k in _RECORD_GRID])
async def test_every_record_refusal_is_answered_on_the_return_page(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, monkeypatch, country, key):
    if key in _NO_FORM:
        company, path = await _state(real_engine, real_client, monkeypatch, country, _NO_FORM_STATE[key])
        if key != "tax_return.err_record_unaffected":
            # The writer refuses the record this state would take, so the page must not offer it.
            # Told it is another submission: what is recorded could otherwise be the waiting one's answer.
            target = {"target": "new"} if key == "tax_return.err_unanswered" else {}
            r = await post(real_client, company, f"{path}/record", _recording(await _shown(real_client, company, path),
                                                                            "REC-9", **target))
            assert _refused_key(r, key), r.text[:300]
        form = _form_of((await ui(company, "GET", _page(path))).text)
        held = (await _shown(real_client, company, path)).get("filed")
        if key not in RECORD_REFUSED or not held:
            assert form is None, "the page offers a record form the writer refuses"
            return
        # Another submission is refused, a correction of the held one is not: the page offers
        # the form for the held submissions only, and the form as rendered records.
        assert form and 'value="new"' not in form, "the page hides the correction or offers another submission"
        cid = company["company_id"]
        r = await _record_page(company, path, _entered(_fields(form), "PRIOR-0", target=held["submission"],
                                                       submitted_on=held["date"], acknowledgement="ACK-7"))
        assert r.status_code == 200 and _said(r, "tax_return.record_updated"), (r.status_code, r.text[:300])
        assert _holds(await _storage(real_engine, cid, path), "ACK-7"), "the correction was not recorded"
        return

    if key in _NEVER_BUILT:
        state, built = _NEVER_BUILT[key]
        company, path = await _state(real_engine, real_client, monkeypatch, country, state)
        cid = company["company_id"]
        form = await _form(company, path)
        before = await _storage(real_engine, cid, path)
        r = await post(real_client, company, f"{path}/record", built(await _shown(real_client, company, path)))
        assert _refused_key(r, key), r.text[:300]
        assert await _storage(real_engine, cid, path) == before
        sent = _fields(form)
        r = await _record_page(company, path, _entered(sent, "REC-7", confirm=key.endswith("figures_both")))
        assert r.status_code == 200 and not _said(r, key), (r.status_code, r.text[:300])
        assert _holds(await _storage(real_engine, cid, path), "REC-7"), "the form as rendered was not recorded"
        return

    if key == _KEY_REUSED:
        # Sent, its answer lost, then sent again changed under the same key: refused; the page
        # reloaded (Try again) carries a new key and records it.
        company, path = await _state(real_engine, real_client, monkeypatch, country, "prepared")
        cid = company["company_id"]
        sent = _fields(await _form(company, path))
        assert (await _record_page(company, path, _entered(sent, "REC-7"))).status_code == 200
        before = await _storage(real_engine, cid, path)
        r = await _record_page(company, path, _entered(sent, "REC-8", acknowledgement="ACK-8"))
        assert r.status_code == 409 and _said(r, key), (r.status_code, r.text[:300])
        assert await _storage(real_engine, cid, path) == before
        again = _fields(await _form(company, path))
        assert again[FIELD] != sent[FIELD]
        r = await _record_page(company, path, _entered(again, "REC-8", acknowledgement="ACK-8"))
        assert r.status_code == 200, (r.status_code, r.text[:300])
        assert _holds(await _storage(real_engine, cid, path), "ACK-8")
        return

    if key in _REFRESHED:
        company, path = await _state(real_engine, real_client, monkeypatch, country, "prepared")
        sent = _fields(await _form(company, path))
        confirm = key == "tax_return.err_stale"
        company = await _changed(real_engine, real_client, monkeypatch, company, country, path, _REFRESHED[key], 0)
        cid = company["company_id"]
        before = await _storage(real_engine, cid, path)
        r = await _record_page(company, path, _entered(sent, "REC-7", confirm=confirm, acknowledgement="ACK-7",
                                                       outcome="rejected"))
        assert r.status_code == 200 and _said(r, key), (r.status_code, r.text[:300])
        assert await _storage(real_engine, cid, path) == before
        form = _form_of(r.text)
        assert form, "the refreshed return offers no record form"
        kept = _fields(form)
        assert {k: kept.get(k) for k in ("reference", "acknowledgement", "outcome", "submitted_on", FIELD)} == {
            "reference": ["REC-7"], "acknowledgement": ["ACK-7"], "outcome": ["rejected"],
            "submitted_on": [business_today(None).isoformat()], FIELD: sent[FIELD]}, kept
        # A confirmation is of the figures shown: the figures moved, so it is given again on the new ones.
        assert "figures_confirmed" not in kept, kept
        r = await _record_page(company, path, {**kept, **({"figures_confirmed": ["1"]} if confirm else {})})
        assert r.status_code == 200 and not _said(r, key), (r.status_code, r.text[:300])
        assert _holds(await _storage(real_engine, cid, path), "ACK-7"), "the re-rendered form was not recorded"
        return

    if key in _IDENTIFY:
        state, (first, said, steps) = _IDENTIFY[key]
        company, path = await _state(real_engine, real_client, monkeypatch, country, state)
        cid = company["company_id"]
        sent = _fields(await _form(company, path))
        if state == "sent filing":
            # The reference the authority answered the filing with, as the person reads it there.
            sent = {**sent, "reference": [next(iter((await _shown(real_client, company, path))["authority"]["ids"]
                                                     .values()))]}
        before = await _storage(real_engine, cid, path)
        data = first(sent)
        r = await _record_page(company, path, data)
        assert r.status_code == 200 and _said(r, said), (said, r.status_code, r.text[:300])
        assert key in {said, *(s for _, s in steps)}, "the cell never reaches its refusal"
        for change, said in steps:
            assert await _storage(real_engine, cid, path) == before, "a refused record wrote"
            form = _form_of(r.text)
            assert form, "the refused record's form is not kept"
            kept = _fields(form)
            # What the person entered comes back as entered, under its key, sent as it was.
            assert {k: kept.get(k) for k in ("reference", "acknowledgement", "outcome", "submitted_on", FIELD,
                                             "kind", "amends", *BOX_KEYS)} == {
                k: data.get(k) for k in ("reference", "acknowledgement", "outcome", "submitted_on", FIELD, "kind",
                                         "amends", *BOX_KEYS)}, (kept, data)
            choices = re.findall(r'<input[^>]*type="radio"[^>]*name="target"[^>]*value="([^"]*)"', form)
            held = {k for t, k, _ in before["events"] if t in _SUBMITTED_EVENTS}
            assert not choices or (set(choices[:-1]) <= held and choices[-1] == "new"), choices
            data = change(kept, choices)
            r = await _record_page(company, path, data)
            assert r.status_code == 200 and _said(r, said), (said, r.status_code, r.text[:300])
        after = await _storage(real_engine, cid, path)
        assert after["events"][:len(before["events"])] == before["events"], "earlier events rewritten"
        new = [(t, d.get("submission")) for t, _, d in after["events"][len(before["events"]):]]
        if said == "tax_return.record_new":
            assert [t for t, _ in new if t in _SUBMITTED_EVENTS] == ["tax_return.amended"], new
        else:
            target = data["target"][0]
            assert new == [("tax_return.record_reconciled", target)] and target in held, (new, held)
        assert (after["sends"], after["journal"]) == (before["sends"], before["journal"])
        return

    state, refused, step, stored = _STEPS[key]
    company, path = await _state(real_engine, real_client, monkeypatch, country, state)
    cid = company["company_id"]
    sent = _fields(await _form(company, path))
    before = await _storage(real_engine, cid, path)
    r = await _record_page(company, path, refused(sent))
    assert r.status_code in (409, 422) and _said(r, key), (r.status_code, r.text[:300])
    assert await _storage(real_engine, cid, path) == before
    # The refusal is plain text; the form stays in place under its key, the step taken on it.
    assert "acknowledgement" in sent or "acknowledgement" not in repr(step(sent)), "the form has no acknowledgement field"
    r = await _record_page(company, path, step(sent))
    assert r.status_code == 200, (r.status_code, r.text[:300])
    assert _holds(await _storage(real_engine, cid, path), stored), "the page dropped what was entered"


@pytest.mark.parametrize("country", list(_RECORD_PATHS))
async def test_a_stale_record_form_is_never_turned_into_an_amendment(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, monkeypatch, country):
    """A filing typed on the page while another one, accepted, was recorded: the refreshed form
    keeps it as typed (a filing, no predecessor, the figures and the request key), so sending it
    again is refused for the period that now stands filed rather than recorded as an amendment of
    a submission the person never chose; the page reloaded offers the amendment under a new key."""
    company, path = await _state(real_engine, real_client, monkeypatch, country, "prepared")
    cid = company["company_id"]
    sent = _fields(await _form(company, path))
    assert sent["kind"] == ["filed"] and "amends" not in sent, sent
    other = await _recorded(real_client, company, path, "OTHER-1")
    before = await _storage(real_engine, cid, path)
    typed = _entered(sent, "REC-7", confirm=False, **_rows(sent, _row0(tax="1.00")))
    r = await _record_page(company, path, typed)
    assert r.status_code == 200 and _said(r, "tax_return.err_record_stale"), (r.status_code, r.text[:300])
    kept = _fields(_form_of(r.text))
    assert {k: kept.get(k) for k in ("kind", "amends", "reference", FIELD, *BOX_KEYS)} == {
        k: typed.get(k) for k in ("kind", "amends", "reference", FIELD, *BOX_KEYS)}, kept
    r = await _record_page(company, path, kept)
    assert r.status_code == 200 and _said(r, "tax_return.err_overlap"), (r.status_code, r.text[:300])
    assert _fields(_form_of(r.text)).get("reference") == typed.get("reference"), "the page dropped what was entered"
    assert await _storage(real_engine, cid, path) == before, "the stale form was recorded"
    again = _fields(await _form(company, path))
    assert (again["kind"], again["amends"]) == (["amended"], [other]) and again[FIELD] != sent[FIELD], again
    r = await _record_page(company, path, _entered(again, "REC-7"))
    assert r.status_code == 200 and _said(r, "tax_return.record_new"), (r.status_code, r.text[:300])
    _written(before, await _storage(real_engine, cid, path),
             {"kind": "amended", "submitted_on": business_today(None).isoformat(), "reference": "REC-7", "outcome": "accepted",
              "idempotency_key": again[FIELD][0]}, _IDENTITY[path], other)


def _record_path_refusals() -> tuple[set[str], set[str]]:
    """The refusal keys ``returns.record`` can raise, read from its source: every key at a raise,
    a ``refuse`` call, a module-local helper given the key to refuse with, or a refusal the
    module hands to ``_refuse_unfileable``, through every module-local function it reaches;
    and the names of the functions it reaches. Keys ``read`` raises too refuse the page itself
    before any form is shown, so they are not the record form's."""
    import ast
    import inspect

    from celerp.compliance import returns

    tree = ast.parse(inspect.getsource(returns))
    fns = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    key_re = re.compile(r"(tax_return\.)?err_[a-z_]+")

    def keys(node) -> set[str]:
        return {c.value if "." in c.value else f"tax_return.{c.value}" for c in ast.walk(node)
                if isinstance(c, ast.Constant) and isinstance(c.value, str) and key_re.fullmatch(c.value)}

    def raised(entry: str) -> tuple[set[str], set[str]]:
        seen, found, called = set(), set(), set()

        def walk(name: str) -> None:
            if name in seen:
                return
            seen.add(name)
            for n in ast.walk(fns[name]):
                if isinstance(n, ast.Raise):
                    found.update(keys(n))
                if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Name)):
                    continue
                called.add(n.func.id)
                if n.func.id == "refuse":
                    found.update(keys(n))
                elif n.func.id == "_refuse_unfileable":
                    for a in n.args:
                        if isinstance(a, ast.Call) and isinstance(a.func, ast.Name) and a.func.id in fns:
                            found.update(*[keys(r) for r in ast.walk(fns[a.func.id]) if isinstance(r, ast.Return)])
                elif n.func.id in fns:
                    found.update(keys(ast.Tuple(elts=list(n.args), ctx=ast.Load())))
                if n.func.id in fns:
                    walk(n.func.id)
        walk(entry)
        return found, called

    record, called = raised("record")
    return record - raised("read")[0], called


def test_every_record_refusal_has_a_page_cell():
    """The refusals the record path raises are the grid's cells, read from the writer at run
    time, so a refusal added to it without a page cell fails here. Beside the module's own: the
    request's (its box amounts read as ``ExactAmount``: text that is no number, a figure past
    what the books hold), the amount reader's (``money_value``: finer than the currency's minor
    unit; it is given only finite figures below that bound), the request key's (``keyed_event``)
    and the page's own incomplete-row refusal."""
    refusals, called = _record_path_refusals()
    assert {"money_value", "keyed_event"} <= called, called
    refusals |= {"error.invalid_input_fields", "money.err_amount_too_large", "acct.err_amount_minor_unit",
                 _KEY_REUSED, "tax_return.err_record_rows"}
    assert refusals == set(_CELLS), (sorted(refusals - set(_CELLS)), sorted(set(_CELLS) - refusals))
    assert all(k in _EN for k in refusals), sorted(k for k in refusals if k not in _EN)


@pytest.mark.parametrize("country", ["zzES", "zzPH"])
async def test_a_correction_of_a_replaced_submission_binds_the_review_and_a_receipt_does_not(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country):
    """The review a record request names covers every submission the return was ever given,
    also one it no longer holds: information corrected about a rejected filing a later one
    replaced makes a request built on the earlier review stale (refused, nothing written),
    while the same information recorded again under a fresh key (a receipt) leaves the review
    as it was, so a request built on it still goes through and amends the effective filing."""
    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    cid = company["company_id"]
    await _prepared_at(real_client, company, path)
    await _recorded(real_client, company, path, "PRIOR-0", outcome="rejected")
    effective = await _recorded(real_client, company, path, "REC-1")
    shown = await _shown(real_client, company, path)
    before = await _storage(real_engine, cid, path)
    replaced = next(k for t, k, d in before["events"] if (d.get("external") or {}).get("reference") == "PRIOR-0")
    assert _stored_submission(before, replaced) is None, "the replaced filing is still stored"
    pending = _recording(shown, "REC-2")
    assert pending["kind"] == "amended" and pending["amends"] == effective, pending

    corrected = _recording(shown, "PRIOR-0X", kind="filed", outcome="rejected", target=replaced)
    r = await post(real_client, company, f"{path}/record", corrected)
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    after = await _storage(real_engine, cid, path)
    assert _held_events(after) == _held_events(before), "another statutory submission was written"
    assert after["state"] == before["state"], "the replaced filing changed the return"
    reviewed = (await _shown(real_client, company, path))["recovery"]["fingerprint"]
    assert reviewed != shown["recovery"]["fingerprint"], "a correction of a replaced submission left the review as it was"

    r = await post(real_client, company, f"{path}/record", pending)
    assert _refused_key(r, "tax_return.err_record_stale"), r.text[:300]
    assert await _storage(real_engine, cid, path) == after

    shown = await _shown(real_client, company, path)
    rebuilt = _recording(shown, "REC-2")
    receipt = _recording(shown, "PRIOR-0X", kind="filed", outcome="rejected", target=replaced)
    r = await post(real_client, company, f"{path}/record", receipt)
    assert r.status_code == 200 and r.json()["result"] == "unchanged", r.text[:300]
    settled = await _storage(real_engine, cid, path)
    assert (_held_events(settled), settled["state"]) == (_held_events(after), after["state"])
    assert (await _shown(real_client, company, path))["recovery"]["fingerprint"] == reviewed, "a receipt changed the review"

    r = await post(real_client, company, f"{path}/record", rebuilt)
    assert r.status_code == 200 and r.json()["result"] == "new", r.text[:300]
    final = await _storage(real_engine, cid, path)
    [amendment] = final["state"]["amendments"]
    assert amendment["submission"] == SUBMISSION + rebuilt["idempotency_key"], amendment
    assert amendment["external"]["amends"] == effective, amendment["external"]


# Owner 2026-12-21 15:17 sec 2: a record is resolved by every submission-specific identifier it
# states (its reference and its acknowledgement), each compared with every held submission. The
# grid varies each identifier independently over its domain (a held one, the other held one, an
# unknown one; the acknowledgement also omitted) against each held history; the expected answer of
# every cell is written out, not derived: "same" (no statutory submission written, 200), "new"
# (exactly one written), or the references of the held submissions a 409 asks between.
_IDENTITY_HELD = {"one with ack": [("REC-1", "ACK-1")], "one without ack": [("REC-1", None)],
                  "two with acks": [("REC-1", "ACK-1"), ("REC-2", "ACK-2")]}
_IDENTITY_EXPECTED = {
    "one with ack": {
        ("REC-1", None): "same", ("REC-1", "ACK-1"): "same", ("REC-1", "ACK-2"): "new", ("REC-1", "ACK-9"): "new",
        ("REC-2", None): "new", ("REC-2", "ACK-1"): {"REC-1"}, ("REC-2", "ACK-2"): "new", ("REC-2", "ACK-9"): "new",
        ("REC-9", None): "new", ("REC-9", "ACK-1"): {"REC-1"}, ("REC-9", "ACK-2"): "new", ("REC-9", "ACK-9"): "new"},
    "one without ack": {
        ("REC-1", None): "same", ("REC-1", "ACK-1"): "same", ("REC-1", "ACK-2"): "same", ("REC-1", "ACK-9"): "same",
        ("REC-2", None): "new", ("REC-2", "ACK-1"): "new", ("REC-2", "ACK-2"): "new", ("REC-2", "ACK-9"): "new",
        ("REC-9", None): "new", ("REC-9", "ACK-1"): "new", ("REC-9", "ACK-2"): "new", ("REC-9", "ACK-9"): "new"},
    "two with acks": {
        ("REC-1", None): "same", ("REC-1", "ACK-1"): "same", ("REC-1", "ACK-2"): {"REC-1", "REC-2"},
        ("REC-1", "ACK-9"): "new", ("REC-2", None): "same", ("REC-2", "ACK-1"): {"REC-1", "REC-2"},
        ("REC-2", "ACK-2"): "same", ("REC-2", "ACK-9"): "new", ("REC-9", None): "new", ("REC-9", "ACK-1"): {"REC-1"},
        ("REC-9", "ACK-2"): {"REC-2"}, ("REC-9", "ACK-9"): "new"},
}
_IDENTITY_CELLS = [(country, held, ref, ack) for country in ("zzPH", "zzES") for held in _IDENTITY_HELD
                   for (ref, ack) in _IDENTITY_EXPECTED[held]]


@pytest.mark.parametrize("country,held,ref,ack", _IDENTITY_CELLS,
                         ids=[f"{c}-{h.replace(' ', '_')}-{r}-{a or 'omitted'}" for c, h, r, a in _IDENTITY_CELLS])
async def test_a_record_is_resolved_by_every_identifier_it_states(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country, held, ref, ack):
    """Each held history answers each stated pair as its cell says: a pair that agrees with one
    held submission on every identifier it states is that submission; an acknowledgement held
    under another reference, or a pair whose identifiers name two held submissions, asks which
    (409 naming each, nothing written); a pair matching none, or sharing a reference that holds
    an acknowledgement of its own, is another submission."""
    expected = _IDENTITY_EXPECTED[held][(ref, ack)]
    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    cid = company["company_id"]
    await _prepared_at(real_client, company, path)
    for h_ref, h_ack in _IDENTITY_HELD[held]:
        await _recorded(real_client, company, path, h_ref, **({"acknowledgement": h_ack} if h_ack else {}))
    before = await _storage(real_engine, cid, path)
    stated = _recording(await _shown(real_client, company, path), ref, **({"acknowledgement": ack} if ack else {}))
    r = await post(real_client, company, f"{path}/record", stated)
    added = len(_held_events(await _storage(real_engine, cid, path))) - len(_held_events(before))
    if expected == "same":
        assert r.status_code == 200 and r.json()["result"] in ("unchanged", "updated"), r.text[:300]
        assert added == 0, f"{added} statutory submissions written"
    elif expected == "new":
        assert r.status_code == 200 and r.json()["result"] == "new", r.text[:300]
        assert added == 1, f"{added} statutory submissions written"
    else:
        assert _refused_key(r, "tax_return.err_record_ambiguous"), r.text[:300]
        assert {h["reference"] for h in r.json()["detail"]["held"]} == expected, r.json()["detail"]
        assert await _storage(real_engine, cid, path) == before, "a refused record wrote"


@pytest.mark.parametrize("country", ["zzPH", "zzES"])
async def test_a_mistyped_reference_is_corrected_on_the_submission_its_acknowledgement_names(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country):
    """A filing recorded as REC-1 with ACK-1, recorded again as REC-9 with ACK-1: the person is
    asked which submission it is; naming the held one corrects its reference under the same
    immutable id, with no filed or amended event, the earlier reference kept in the ledger."""
    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    cid = company["company_id"]
    await _prepared_at(real_client, company, path)
    original = await _recorded(real_client, company, path, "REC-1", acknowledgement="ACK-1")
    before = await _storage(real_engine, cid, path)
    stated = _recording(await _shown(real_client, company, path), "REC-9", acknowledgement="ACK-1")
    r = await post(real_client, company, f"{path}/record", stated)
    assert _refused_key(r, "tax_return.err_record_ambiguous"), r.text[:300]
    assert [h["submission"] for h in r.json()["detail"]["held"]] == [original], r.json()["detail"]
    r = await post(real_client, company, f"{path}/record", {**stated, "idempotency_key": uuid.uuid4().hex,
                                                           "target": original})
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    after = await _storage(real_engine, cid, path)
    assert _held_events(after) == _held_events(before), "a statutory submission was written"
    corrected = _stored_submission(after, original)
    assert corrected is not None and corrected["external"]["reference"] == "REC-9", corrected
    assert corrected["external"]["acknowledgement"] == "ACK-1", corrected
    assert after["events"][:len(before["events"])] == before["events"], "earlier events rewritten"
    assert any((d.get("external") or {}).get("reference") == "REC-1" for _, _, d in after["events"]), \
        "the earlier reference is not kept"


@pytest.mark.parametrize("country", ["zzPH", "zzES"])
async def test_the_page_asks_which_submission_a_held_acknowledgement_belongs_to(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country):
    """On the return page of a filed return (whose action is an amendment), a record typed with
    another reference and the acknowledgement of the held filing is not an amendment: the page
    keeps the form and offers the held filing to choose; choosing it updates that filing."""
    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    cid = company["company_id"]
    await _prepared_at(real_client, company, path)
    original = await _recorded(real_client, company, path, "REC-1", acknowledgement="ACK-1")
    before = await _storage(real_engine, cid, path)
    data = _entered(_fields(await _form(company, path)), "REC-9", acknowledgement="ACK-1")
    r = await _record_page(company, path, data)
    assert r.status_code == 200 and _said(r, "tax_return.err_record_ambiguous"), r.text[:300]
    assert await _storage(real_engine, cid, path) == before, "a refused record wrote"
    form = _form_of(r.text)
    assert form, "the refused record's form is not kept"
    kept = _fields(form)
    choices = re.findall(r'<input[^>]*type="radio"[^>]*name="target"[^>]*value="([^"]*)"', form)
    assert choices == [original, "new"], choices
    r = await _record_page(company, path, {**kept, "target": [original]})
    assert r.status_code == 200 and _said(r, "tax_return.record_updated"), r.text[:300]
    after = await _storage(real_engine, cid, path)
    assert _held_events(after) == _held_events(before), "a statutory submission was written"
    assert _stored_submission(after, original)["external"]["reference"] == "REC-9"


# Every selection mode resolves a record against the same identity: a record named as another
# submission (``target`` new) that the return already holds converges on it, and a record named
# as a held submission never takes on the reference and acknowledgement another one is known by.
# Each held history is recorded through the return page's requests; each cell states the record
# (reference, acknowledgement, the held submission whose other facts it repeats, and its target:
# "new", the index of a held submission, or none) and the expected answer: "same:<i>" (no
# statutory submission written, the receipt or correction names held submission i), "new"
# (exactly one written), "refused" (409, nothing written) or "not new" (nothing written, whether
# refused or converged).
_SELECTION_HELD = {
    "one without ack": [("REC-1", None, "accepted")],
    "one with ack": [("REC-1", "ACK-1", "accepted")],
    "amendment without ack": [("REC-0", "ACK-0", "accepted"), ("REC-1", None, "accepted")],
    "amendment with ack": [("REC-0", "ACK-0", "accepted"), ("REC-1", "ACK-1", "accepted")],
    "shared reference": [("REC-1", "ACK-1", "accepted"), ("REC-1", "ACK-2", "accepted")],
    "two references": [("REC-1", "ACK-1", "accepted"), ("REC-2", "ACK-2", "accepted")],
    "replaced rejected filing": [("REC-1", None, "rejected"), ("REC-2", None, "accepted")],
    "rejected amendment": [("REC-1", None, "accepted"), ("REC-2", None, "rejected")],
}
_SELECTION_CELLS = {
    "identical without ack named new": ("one without ack", "REC-1", None, 0, "new", "same:0"),
    "identical with ack omitted named new": ("one with ack", "REC-1", None, 0, "new", "same:0"),
    "identical with ack named new": ("one with ack", "REC-1", "ACK-1", 0, "new", "same:0"),
    "identical amendment without ack named new": ("amendment without ack", "REC-1", None, 1, "new", "same:1"),
    "identical amendment with ack omitted named new": ("amendment with ack", "REC-1", None, 1, "new", "same:1"),
    "two plausible matches named new": ("shared reference", "REC-1", None, 1, "new", "not new"),
    "two plausible matches unnamed": ("shared reference", "REC-1", None, 1, None, "refused"),
    "held ack under another reference named new": ("one with ack", "REC-2", "ACK-1", 0, "new", "not new"),
    "distinct amendment sharing a reference named new": ("one with ack", "REC-1", "ACK-2", 0, "new", "new"),
    "other figures without ack named new": ("one without ack", "REC-1", None, None, "new", "new"),
    "A named with B's reference and ack": ("two references", "REC-2", "ACK-2", 0, 0, "refused"),
    "A named with B's ack": ("two references", "REC-1", "ACK-2", 0, 0, "refused"),
    "A named with B's reference, own ack kept": ("two references", "REC-2", None, 0, 0, "same:0"),
    "incomplete record enriched": ("one without ack", "REC-1", "ACK-1", 0, 0, "same:0"),
    "replaced rejected filing named new": ("replaced rejected filing", "REC-1", None, 0, "new", "same:0"),
    "rejected amendment named new": ("rejected amendment", "REC-2", None, 1, "new", "same:1"),
}
_RESTORED_CELLS = ("identical amendment without ack named new", "identical amendment with ack omitted named new",
                   "A named with B's reference and ack", "rejected amendment named new")
# A return module that sends returns ends a rejected submission at a restore (it comes back as
# never filed), so a rejected amendment is restored as held only where the module files by hand.
_SELECTION_GRID = [(country, cell, restored) for country in ("zzES", "zzPH") for cell in _SELECTION_CELLS
                   for restored in ((False, True) if cell in _RESTORED_CELLS else (False,))
                   if not (restored and country == "zzES" and cell == "rejected amendment named new")]


async def _selection_history(real_client, company, path: str, held: str) -> list[str]:
    """The return given the held history ``held`` by records; the ids of its submissions."""
    await _prepared_at(real_client, company, path)
    return [await _recorded(real_client, company, path, ref, outcome=outcome,
                            **({"acknowledgement": ack} if ack else {}))
            for ref, ack, outcome in _SELECTION_HELD[held]]


@pytest.mark.parametrize("country,cell,restored", _SELECTION_GRID,
                         ids=[f"{c}-{x}{'-restored twice' if r else ''}" for c, x, r in _SELECTION_GRID])
async def test_every_selection_mode_resolves_a_record_by_the_same_identity(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country, cell, restored):
    """A record of a submission the return holds, named as another one, converges on the held one
    (after a portable restore of a portable restore as well), whether or not it repeats the held
    acknowledgement; a record naming one held submission with the reference and acknowledgement
    of another is refused with nothing written; a correction that keeps the submission's own
    acknowledgement, or adds one it lacked, updates it in place; a genuinely distinct
    submission (its own acknowledgement, or other figures) named new is recorded as the next."""
    held_as, ref, ack, like, target, expected = _SELECTION_CELLS[cell]
    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    held = await _selection_history(real_client, company, path, held_as)
    if restored:
        for _ in range(2):
            company = await _return_copy(real_engine, real_client, company, country=country)
    cid = company["company_id"]
    shown = await _shown(real_client, company, path)
    before = await _storage(real_engine, cid, path)
    kinds = {k: t.removeprefix("tax_return.") for t, k in _held_events(before)}
    facts = {"boxes": _stated(shown, 7)} if like is None else {} if expected == "new" else {
        "kind": kinds[held[like]], "outcome": _SELECTION_HELD[held_as][like][2],
        **({"amends": _stored_submission(before, held[like])["external"]["amends"]} if kinds[held[like]] == "amended" else {})}
    body = _recording(shown, ref, **facts, **({"acknowledgement": ack} if ack else {}),
                      **({} if target is None else {"target": "new" if target == "new" else held[target]}))
    r = await post(real_client, company, f"{path}/record", body)
    after = await _storage(real_engine, cid, path)
    added = [e for e in _held_events(after) if e not in _held_events(before)]
    assert after["events"][:len(before["events"])] == before["events"], "earlier events rewritten"
    assert (after["sends"], after["journal"]) == (before["sends"], before["journal"]), "something was sent or posted"
    if expected == "new":
        assert r.status_code == 200 and r.json()["result"] == "new", r.text[:300]
        assert len(added) == 1, added
        return
    assert added == [], ("another statutory submission was written", r.status_code, r.text[:200], added)
    if expected == "not new":
        assert r.status_code in (200, 409), r.text[:300]
        if r.status_code == 409:
            assert after == before, "a refused record wrote"
        return
    if expected == "refused":
        assert r.status_code == 409 and not _refused_key(r, "tax_return.err_unanswered"), r.text[:300]
        assert after == before, "a refused record wrote"
        return
    which = held[int(expected.removeprefix("same:"))]
    assert r.status_code == 200 and r.json().get("result") in ("unchanged", "updated"), (
        r.status_code, r.json().get("result"), r.text[:300])
    [receipt] = [d for t, _, d in after["events"][len(before["events"]):] if t == "tax_return.record_reconciled"]
    assert receipt["submission"] == which, (receipt, which)
    assert {o[0] for o in after["operations"]} == {o[0] for o in before["operations"]}, "another operation"
    if cell == "A named with B's reference, own ack kept":
        external = _stored_submission(after, which)["external"]
        assert (external["reference"], external["acknowledgement"]) == ("REC-2", "ACK-1"), external
    elif cell == "incomplete record enriched":
        assert _stored_submission(after, which)["external"]["acknowledgement"] == "ACK-1"
    else:
        assert r.json()["result"] == "unchanged", r.json()["result"]
        assert after["state"] == before["state"], "the return changed"


# Distinctness is positive evidence only: a held submission that knows neither identifier (filed
# here by hand; sent and rejected, a rejection carries no id) is a candidate for the information
# recorded about it, so the record asks or converges and never becomes another submission; and
# what a person adds about a sent submission whose operation has its answer is kept beside that
# answer as a supplement (owner 12-21 sec 2, 5 and 8).


def _asks_or_converges(r, before, after, held):
    if r.status_code == 409:
        body = r.json().get("detail") or {}
        assert "err_record_ambiguous" in str(body.get("key", body)), r.text[:300]
        assert held in [h["submission"] for h in body.get("held", [])], r.text[:300]
        assert after == before, "a refused record changed storage"
        return
    assert r.status_code == 200, r.text[:300]
    assert _held_events(after) == _held_events(before), \
        f"information about the held submission became another one: {r.json().get('result')}"


async def _hand_filed(real_client, company, path):
    await _prepared_at(real_client, company, path)
    body, r = await _submission(real_client, company, "file", path,
                                reconciled=(await _recovery(real_client, company, path))["fingerprint"])
    assert r.status_code == 200 and r.json()["operation_id"] is None, r.text[:300]
    return SUBMISSION + body["idempotency_key"]


# held: a hand-filed original (filing action takes no reference: neither identifier known)
@pytest.mark.parametrize("stated,kind", [
    ({"reference": "BIR-REF-1"}, None),                              # page default (amendment)
    ({"reference": "BIR-REF-1"}, "filed"),                           # stated as the original
    ({"reference": "BIR-REF-1", "acknowledgement": "ACK-1"}, None),  # both identifiers, page default
    ({"reference": "BIR-REF-1", "acknowledgement": "ACK-1"}, "filed"),
], ids=["ref-default", "ref-filed", "ref-ack-default", "ref-ack-filed"])
async def test_a_record_about_an_identifierless_held_submission_asks_or_converges(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, stated, kind):
    path = _PATHS["zzPH"]
    company = await _recorded_company(real_engine, real_client, "zzPH")
    held = await _hand_filed(real_client, company, path)
    cid = company["company_id"]
    shown = await _shown(real_client, company, path)
    before = await _storage(real_engine, cid, path)
    extra = {k: v for k, v in stated.items() if k != "reference"}
    rec = _recording(shown, stated["reference"], kind=kind, **extra)
    if rec["kind"] == "filed":
        rec.pop("amends", None)
    r = await post(real_client, company, f"{path}/record", rec)
    after = await _storage(real_engine, cid, path)
    print("PROBE", r.status_code, r.text[:160])
    _asks_or_converges(r, before, after, held)


# held: an amendment sent from here and rejected (a rejection carries no id)
async def test_the_rejection_reference_of_a_sent_amendment_asks_or_converges(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    import celerp_l10n_zzes.compliance as zzes
    path = _PATHS["zzES"]
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, path)
    _, r = await _submission(real_client, company, "file", path,
                             reconciled=(await _recovery(real_client, company, path))["fingerprint"])
    assert r.status_code == 200 and await _run() == 1, r.text[:300]
    zzes.SCRIPT.update({"send": "rejected"})
    try:
        _, r = await _submission(real_client, company, "amend", path,
                                 reconciled=(await _recovery(real_client, company, path))["fingerprint"])
        assert r.status_code == 200 and await _run() == 1, r.text[:300]
    finally:
        zzes.SCRIPT.clear()
    cid = company["company_id"]
    shown = await _shown(real_client, company, path)
    assert shown["authority"]["state"] == "rejected" and len(shown["amendments"]) == 1, shown["authority"]
    held = shown["amendments"][0].get("submission") if isinstance(shown["amendments"][0], dict) else None
    before = await _storage(real_engine, cid, path)
    r = await post(real_client, company, f"{path}/record", _recording(shown, "REJ-NOTICE-1", outcome="rejected"))
    after = await _storage(real_engine, cid, path)
    print("PROBE", r.status_code, r.text[:160])
    if r.status_code == 409 and held is None:
        assert after == before
        return
    _asks_or_converges(r, before, after, held)


# control: positive distinct evidence still records another submission
async def test_a_record_with_distinct_identifiers_from_every_held_one_is_another_submission(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    path = _PATHS["zzPH"]
    company = await _recorded_company(real_engine, real_client, "zzPH")
    await _prepared_at(real_client, company, path)
    cid = company["company_id"]
    shown = await _shown(real_client, company, path)
    r = await post(real_client, company, f"{path}/record", _recording(shown, "BIR-A", acknowledgement="ACK-A"))
    assert r.status_code == 200, r.text[:300]
    shown = await _shown(real_client, company, path)
    before = await _storage(real_engine, cid, path)
    r = await post(real_client, company, f"{path}/record", _recording(shown, "BIR-B", acknowledgement="ACK-B"))
    after = await _storage(real_engine, cid, path)
    print("PROBE", r.status_code, r.text[:160])
    assert r.status_code == 200 and len(_held_events(after)) == len(_held_events(before)) + 1, r.text[:300]


@pytest.mark.parametrize("kind", ["filed", "amended"])
async def test_a_rejected_sent_submission_takes_the_reference_and_acknowledgement_recorded(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, kind):
    import celerp_l10n_zzes.compliance as zzes
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, RETURN)
    if kind == "amended":
        _, r = await _submission(real_client, company, "file", RETURN,
                                 reconciled=(await _recovery(real_client, company, RETURN))["fingerprint"])
        assert r.status_code == 200 and await _run() == 1, r.text[:300]
    zzes.SCRIPT.update({"send": "rejected"})
    try:
        body, r = await _submission(real_client, company, "file" if kind == "filed" else "amend", RETURN,
                                    reconciled=(await _recovery(real_client, company, RETURN))["fingerprint"])
        assert r.status_code == 200 and await _run() == 1, r.text[:300]
    finally:
        zzes.SCRIPT.clear()
    held = SUBMISSION + body["idempotency_key"]
    cid = company["company_id"]
    shown = await _shown(real_client, company, RETURN)
    print("PROBE authority", json.dumps(shown["authority"]))
    assert shown["authority"]["state"] == "rejected" and not shown["authority"]["ids"], shown["authority"]
    before = await _storage(real_engine, cid, RETURN)
    assert _stored_submission(before, held) is not None
    rec = _recording(shown, "REJ-NOTICE-1", kind=kind, outcome="rejected", acknowledgement="ACK-R", target=held)
    r = await post(real_client, company, f"{RETURN}/record", rec)
    print("PROBE record", r.status_code, r.text[:400])
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    stored = _stored_submission(await _storage(real_engine, cid, RETURN), held)
    assert stored["supplement"] == {"reference": "REJ-NOTICE-1", "acknowledgement": "ACK-R"}, stored


@pytest.mark.parametrize("country", ["zzES", "zzPH"])
async def test_the_same_submission_named_new_twice_at_once_stands_once(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country):
    """A held submission recorded again twice at the same moment, each request naming it as
    another submission: neither writes a statutory submission, and neither is refused as
    another submission of the return; at least one converges on the held one."""
    import asyncio

    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    [held] = await _selection_history(real_client, company, path, "one without ack")
    cid = company["company_id"]
    shown = await _shown(real_client, company, path)
    before = await _storage(real_engine, cid, path)
    bodies = [_recording(shown, "REC-1", kind="filed", target="new") for _ in range(2)]
    responses = await asyncio.gather(*(post(real_client, company, f"{path}/record", b) for b in bodies))
    after = await _storage(real_engine, cid, path)
    assert _held_events(after) == _held_events(before), (
        "another statutory submission was written", [(r.status_code, r.text[:120]) for r in responses])
    answers = [(r.status_code, r.text[:200]) for r in responses]
    assert 200 in [r.status_code for r in responses], answers
    assert not [r for r in responses if _refused_key(r, "tax_return.err_overlap")], answers


# One authority answer per submission, whichever door writes it: the Operations outcome action
# settles an operation whose answer never came; a human-recorded return's terminal answer is
# corrected only where the return's own lineage, period lock and external facts move with it.
_OUTCOME_LINEAGE = {
    "rejected original corrected to accepted": ([("REC-1", "rejected")], 0, "accepted"),
    "accepted original corrected to rejected": ([("REC-1", "accepted")], 0, "rejected"),
    "superseded original corrected": ([("REC-1", "rejected"), ("REC-2", "accepted")], 0, "accepted"),
    "original under a later amendment corrected": ([("REC-1", "accepted"), ("REC-2", "accepted")], 0, "rejected"),
}
_OUTCOME_ROUTES = [(case, route) for case in _OUTCOME_LINEAGE for route in ("local", "full recovery")] + [
    ("rejected original corrected to accepted", "portable restore")]


def _operation_of(storage: dict, submission: str) -> str | None:
    return next(d.get("operation_id") for t, k, d in storage["events"] if t in _SUBMITTED_EVENTS and k == submission)


def _newest_state(storage: dict, operation: str) -> str | None:
    return ([o[2] for o in storage["operations"] if o[0] == operation] or [None])[-1]


async def _full_recovery(real_engine, company) -> dict:
    from test_system_recovery_exact import released_migration_history

    from celerp.services import backup_export, backup_import

    with released_migration_history():
        source = await backup_export.export_full()
        try:
            result = await backup_import.run_recovery(source)
            assert result.ok is True, result.error
        finally:
            source.unlink(missing_ok=True)
    return await _as(real_engine, company, company["company_id"])


@pytest.mark.parametrize("case,route", _OUTCOME_ROUTES, ids=[f"{c}-{r}" for c, r in _OUTCOME_ROUTES])
async def test_the_operations_outcome_action_never_rewrites_a_recorded_return_s_history(
        tmp_path, monkeypatch, code_config, real_engine, real_client, zz_modules, data_dir, _authority, case, route):
    """A return recorded as submitted elsewhere on a module with a return transport (its
    operation opens at the stated answer), then its answer changed from the Operations outcome
    action, in the company that recorded it, after a full recovery and after a portable restore:
    either the action is refused with nothing written, or the operation's answer, the recorded
    submission's outcome, where the return stands, its effective accepted submission and the
    period lock all agree afterwards. An answer changed on a submission a later one replaced,
    or under a later amendment, is always refused."""
    history, at, answer = _OUTCOME_LINEAGE[case]
    path, end = RETURN, _IDENTITY[RETURN][3]
    if route == "full recovery":
        from test_system_recovery_exact import _Recovery, _set_enabled
        _set_enabled(["celerp-inventory"])
        (tmp_path / "installation").mkdir()
        _Recovery(tmp_path / "installation", monkeypatch, real_database=True)
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, path)
    held = [await _recorded(real_client, company, path, ref, outcome=outcome) for ref, outcome in history]
    operation = _operation_of(await _storage(real_engine, company["company_id"], path), held[at])
    assert operation, "the recorded submission opened no operation"
    if route == "full recovery":
        company = await _full_recovery(real_engine, company)
    elif route == "portable restore":
        company = await _return_copy(real_engine, real_client, company, country="zzES")
    cid = company["company_id"]
    before = await _storage(real_engine, cid, path)
    r = await post(real_client, company, f"/compliance/operations/{operation}/outcome",
                   {"state": answer, "reference": history[at][0]})
    after = await _storage(real_engine, cid, path)
    assert (after["sends"], after["journal"]) == (before["sends"], before["journal"]), "something was sent or posted"
    assert _held_events(after) == _held_events(before), "another statutory submission was written"
    if r.status_code != 200 or len(history) > 1:
        assert r.status_code in (404, 409), r.text[:300]
        assert after == before, "a refused outcome wrote"
        return
    stored = _stored_submission(after, held[at])
    view = await _shown(real_client, company, path)
    accepted = held[at] if answer == "accepted" else None
    assert (_newest_state(after, operation), stored["external"]["outcome"], (view["authority"] or {}).get("state"),
            view["recovery"]["accepted"]) == (answer, answer, answer, accepted), (
        "the operation and the recorded submission disagree", after["operations"][-1:], stored["external"])
    assert after["lock"] == (end if answer == "accepted" else before["lock"]), (before["lock"], after["lock"])


@pytest.mark.parametrize("case", list(_OUTCOME_LINEAGE))
async def test_a_recorded_return_s_answer_is_corrected_on_the_return_with_its_operation_and_lock(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, case):
    """The same corrections recorded on the return page (named, under the review shown): a
    correction lineage allows moves the operation's answer, the recorded outcome, the effective
    submission and (accepted original) the period lock together, never moving the lock back;
    one on a replaced original or under a later amendment is refused with nothing written; the
    same correction recorded again is a receipt with no other operation row."""
    history, at, answer = _OUTCOME_LINEAGE[case]
    path, end = RETURN, _IDENTITY[RETURN][3]
    company = await _recorded_company(real_engine, real_client, "zzES")
    cid = company["company_id"]
    await _prepared_at(real_client, company, path)
    held = [await _recorded(real_client, company, path, ref, outcome=outcome) for ref, outcome in history]
    before = await _storage(real_engine, cid, path)
    operation = _operation_of(before, held[at])
    body = _recording(await _shown(real_client, company, path), history[at][0], kind="filed", outcome=answer,
                      target=held[at])
    r = await post(real_client, company, f"{path}/record", body)
    after = await _storage(real_engine, cid, path)
    assert _held_events(after) == _held_events(before), "another statutory submission was written"
    if len(history) > 1:
        assert _refused_key(r, "tax_return.err_record_lineage"), r.text[:300]
        assert after == before, "a refused correction wrote"
        return
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    view = await _shown(real_client, company, path)
    accepted = held[at] if answer == "accepted" else None
    assert (_newest_state(after, operation), _stored_submission(after, held[at])["external"]["outcome"],
            view["authority"]["state"], view["recovery"]["accepted"]) == (answer, answer, answer, accepted)
    assert after["lock"] == (end if answer == "accepted" else before["lock"]), (before["lock"], after["lock"])
    again = _recording(view, history[at][0], kind="filed", outcome=answer, target=held[at])
    r = await post(real_client, company, f"{path}/record", again)
    assert r.status_code == 200 and r.json()["result"] == "unchanged", r.text[:300]
    _converged(after, await _storage(real_engine, cid, path), again["idempotency_key"], held[at])


async def _unanswered_copy(real_engine, real_client) -> tuple[dict, str, str]:
    """A filing sent from a company, restored as a copy before the authority answered: the copy,
    the filing's id and the operation the copy carries it as, waiting for its answer."""
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, RETURN)
    body, r = await _submission(real_client, company, "file", RETURN,
                                reconciled=(await _recovery(real_client, company, RETURN))["fingerprint"])
    assert r.status_code == 200, r.text[:300]
    company = await _return_copy(real_engine, real_client, company, country="zzES")
    [(operation, state)] = [(o[0], o[2]) for o in await _ops(real_engine, company["company_id"])]
    assert state == "outcome_unknown", state
    return company, SUBMISSION + body["idempotency_key"], operation


async def _manager(real_engine, company) -> dict:
    """``company`` as a person who manages the accounts but not the company's settings."""
    async with maker(real_engine)() as s:
        await s.execute(text("UPDATE user_companies SET role='manager' WHERE company_id=:c"),
                        {"c": company["company_id"]})
        await s.commit()
        tok = await make_authed_token(s, str(company["user_id"]), str(company["company_id"]), "manager")
    return {**company, "tok": tok, "headers": {"Authorization": f"Bearer {tok}"}}


@pytest.mark.parametrize("case", ["settled", "settled twice", "manager", "hook fails"])
async def test_an_unanswered_operation_is_settled_once_from_operations_as_a_filing_answer(
        monkeypatch, code_config, real_engine, real_client, zz_modules, data_dir, _authority, case):
    """An operation a restore carried waiting for the authority's answer, settled from the
    Operations outcome action by a person who may: the operation, where the return stands, its
    effective accepted filing and the period lock agree, nothing is sent; settled again it is
    refused with nothing written; a person who may not manage the company's settings is refused
    (from Operations and from the return page) with nothing written; a lifecycle hook that fails
    leaves nothing of the answer."""
    from celerp.compliance import scheduler

    company, held, operation = await _unanswered_copy(real_engine, real_client)
    cid, end = company["company_id"], _IDENTITY[RETURN][3]
    before = await _storage(real_engine, cid, RETURN)
    answer = {"state": "accepted", "reference": "ES-AUTH-1"}
    if case == "manager":
        manager = await _manager(real_engine, company)
        r = await post(real_client, manager, f"/compliance/operations/{operation}/outcome", answer)
        assert r.status_code == 403, r.text[:300]
        r = await post(real_client, manager, f"{RETURN}/record",
                       _recording(await _shown(real_client, company, RETURN), "ES-AUTH-1", target=held))
        assert r.status_code == 403, r.text[:300]
        assert await _storage(real_engine, cid, RETURN) == before, "a refused answer wrote"
        return
    if case == "hook fails":
        monkeypatch.setattr(scheduler, "fire_lifecycle", AsyncMock(return_value=["a hook failed"]))
        r = await post(real_client, company, f"/compliance/operations/{operation}/outcome", answer)
        assert r.status_code == 503, r.text[:300]
        assert await _storage(real_engine, cid, RETURN) == before, "a failed answer was kept"
        r = await post(real_client, company, f"{RETURN}/record",
                       _recording(await _shown(real_client, company, RETURN), "ES-AUTH-1", target=held))
        assert r.status_code == 503, r.text[:300]
        assert await _storage(real_engine, cid, RETURN) == before, "a failed answer was kept"
        return
    r = await post(real_client, company, f"/compliance/operations/{operation}/outcome", answer)
    assert r.status_code == 200, r.text[:300]
    after = await _storage(real_engine, cid, RETURN)
    view = await _shown(real_client, company, RETURN)
    assert (_newest_state(after, operation), view["authority"]["state"], view["recovery"]["accepted"]) == (
        "accepted", "accepted", held), (after["operations"][-1:], view["authority"], view["recovery"])
    assert (after["sends"], after["journal"], _held_events(after)) == (
        before["sends"], before["journal"], _held_events(before))
    assert after["lock"] == end, ("an accepted original left the period unlocked", before["lock"], after["lock"])
    if case == "settled twice":
        r = await post(real_client, company, f"/compliance/operations/{operation}/outcome", answer)
        assert r.status_code == 409, r.text[:300]
        assert await _storage(real_engine, cid, RETURN) == after, "a repeated answer wrote"


# An amendment sent from here cites the submissions before it to the module: the acknowledgement
# a person recorded is what tells apart submissions that share the authority's reference.
@pytest.mark.parametrize("writer", ["transport", "hand"])
@pytest.mark.parametrize("case", ["as recorded", "acknowledgement corrected then restored", "newest rejected"])
async def test_an_amendment_sent_cites_its_predecessor_by_the_acknowledgement_recorded(
        monkeypatch, code_config, real_engine, real_client, zz_modules, data_dir, _authority, case, writer):
    """An accepted original and two amendments sharing a reference with acknowledgements of
    their own, recorded while the module sends returns (each with its operation) or files by
    hand (none), then an amendment sent from here: its frozen request cites as accepted and as
    previous the newest amendment by its acknowledgement, never the other one's; after that
    acknowledgement is corrected and the company restored, by the corrected one; when the newest
    amendment was rejected, previous cites it and accepted cites the one before it."""
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, RETURN)
    newest = "rejected" if case == "newest rejected" else "accepted"
    with monkeypatch.context() as m:
        if writer == "hand":
            m.setattr(operations, "awaits_transport", lambda module, kind: False)
        await _recorded(real_client, company, RETURN, "REC-0")
        await _recorded(real_client, company, RETURN, "SAME", acknowledgement="ACK-1")
        last = await _recorded(real_client, company, RETURN, "SAME", acknowledgement="ACK-2", outcome=newest)
        expected = "ACK-2"
        if case == "acknowledgement corrected then restored":
            r = await post(real_client, company, f"{RETURN}/record", _recording(
                await _shown(real_client, company, RETURN), "SAME", acknowledgement="ACK-3", target=last))
            assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
            expected = "ACK-3"
    if case == "acknowledgement corrected then restored":
        company = await _return_copy(real_engine, real_client, company, country="zzES")
    _, r = await _submission(real_client, company, "amend", RETURN,
                             reconciled=(await _recovery(real_client, company, RETURN))["fingerprint"])
    assert r.status_code == 200, r.text[:300]
    async with real_engine.connect() as c:
        sent = json.loads((await c.execute(text(
            "SELECT request FROM statutory_operations WHERE company_id=:c AND series LIKE 'return:%' "
            "AND request IS NOT NULL ORDER BY id DESC LIMIT 1"), {"c": company["company_id"]})).scalar_one())
    previous, accepted = json.dumps(sent["previous"]), json.dumps(sent["accepted"])
    assert sent["previous"]["state"] == newest, sent["previous"]
    assert expected in previous and "ACK-1" not in previous, ("previous does not name its acknowledgement", previous)
    if newest == "accepted":
        assert expected in accepted and "ACK-1" not in accepted, ("accepted does not name its acknowledgement", accepted)
    else:
        assert sent["accepted"]["state"] == "accepted", accepted
        assert "ACK-1" in accepted and "ACK-2" not in accepted, ("accepted does not name its acknowledgement", accepted)


@pytest.mark.parametrize("replay", ["same key", "fresh key"])
async def test_an_answer_recorded_on_an_unanswered_operation_replays_as_it_first_answered(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, replay):
    """The answer to an operation still waiting for it, recorded on the return page: the
    request sent again under its key answers ``updated`` as it first did and writes nothing; the
    same statement under a fresh key is a receipt (``unchanged``) that leaves the return as it was."""
    company, held, operation = await _unanswered_copy(real_engine, real_client)
    cid = company["company_id"]
    body = _recording(await _shown(real_client, company, RETURN), "ES-AUTH-1", target=held)
    r = await post(real_client, company, f"{RETURN}/record", body)
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    first = r.json()
    after = await _storage(real_engine, cid, RETURN)
    assert _newest_state(after, operation) == "accepted", after["operations"]
    if replay == "same key":
        r = await post(real_client, company, f"{RETURN}/record", body)
        assert r.status_code == 200 and r.json()["result"] == first["result"], r.text[:300]
        assert r.json()["authority"] == first["authority"], (r.json()["authority"], first["authority"])
        assert await _storage(real_engine, cid, RETURN) == after, "the replay wrote"
    else:
        shown = await _shown(real_client, company, RETURN)
        again = {**body, "idempotency_key": uuid.uuid4().hex, "reconciled": shown["recovery"]["fingerprint"]}
        r = await post(real_client, company, f"{RETURN}/record", again)
        assert r.status_code == 200 and r.json()["result"] == "unchanged", r.text[:300]
        _converged(after, await _storage(real_engine, cid, RETURN), again["idempotency_key"], held)


# A submission a person recorded stays correctable whatever restore the company passed: in the
# company that recorded it, after a portable copy (its operation, if any, stays behind), after a
# copy of that copy and after a full recovery (its operation comes back). Each correction is one
# record naming the submission; afterwards the return, its effective answer and the next
# amendment read the corrected facts, and another restore keeps them.
_CORRECTIONS = {
    "reference": ({"reference": "REC-9"}, ("reference", "REC-9")),
    "acknowledgement": ({"acknowledgement": "ACK-9"}, ("acknowledgement", "ACK-9")),
    "day": ({"submitted_on": "yesterday"}, ("submitted_on", "yesterday")),
    "figures": ({"boxes": 7}, None),
    "rejected to accepted": ({"outcome": "accepted"}, ("outcome", "accepted")),
}
_CORRECTION_ROUTES = {"zzES": ("local", "portable", "portable twice", "full recovery"),
                      "zzPH": ("local", "portable twice")}
_CORRECTION_GRID = [(country, route, correction) for country, routes in _CORRECTION_ROUTES.items()
                    for route in routes for correction in _CORRECTIONS]


@pytest.mark.parametrize("country,route,correction", _CORRECTION_GRID,
                         ids=[f"{c}-{r}-{x}" for c, r, x in _CORRECTION_GRID])
async def test_a_recorded_submission_is_corrected_after_any_restore_and_stays_corrected(
        tmp_path, monkeypatch, code_config, real_engine, real_client, zz_modules, data_dir, _authority,
        country, route, correction):
    """A filing recorded as made elsewhere (accepted with its acknowledgement; rejected for the
    outcome correction), with an operation where the module sends returns and none where it files
    by hand, then corrected by a record naming it after ``route``: the correction is one
    ``record_reconciled`` receipt with nothing sent, posted or written as another submission or
    operation, and the source company of a copy is untouched; the stored record, where the return
    stands with the authority, its effective accepted submission and the period lock read the
    corrected facts; another portable copy keeps them; and an amendment sent from here cites the
    corrected original by its own operation and the corrected reference."""
    path = _PATHS[country]
    end = _IDENTITY[path][3]
    if route == "full recovery":
        from test_system_recovery_exact import _Recovery, _set_enabled
        _set_enabled(["celerp-inventory"])
        (tmp_path / "installation").mkdir()
        _Recovery(tmp_path / "installation", monkeypatch, real_database=True)
    company = await _recorded_company(real_engine, real_client, country)
    await _prepared_at(real_client, company, path)
    outcome = "rejected" if correction == "rejected to accepted" else "accepted"
    held = await _recorded(real_client, company, path, "REC-1", outcome=outcome, acknowledgement="ACK-1")
    operation = _operation_of(await _storage(real_engine, company["company_id"], path), held)
    assert bool(operation) is (country == "zzES"), operation
    sources = []
    if route == "full recovery":
        company = await _full_recovery(real_engine, company)
    for _ in range({"portable": 1, "portable twice": 2}.get(route, 0)):
        sources.append((company["company_id"], await _storage(real_engine, company["company_id"], path)))
        company = await _return_copy(real_engine, real_client, company, country=country)
    cid = company["company_id"]
    shown = await _shown(real_client, company, path)
    before = await _storage(real_engine, cid, path)
    assert _stored_submission(before, held) is not None, ("the restore dropped the recorded submission", before["state"])
    stated, expected = _CORRECTIONS[correction]
    yesterday = (business_today(None) - dt.timedelta(days=1)).isoformat()
    stated = {k: yesterday if v == "yesterday" else _stated(shown, v) if k == "boxes" else v for k, v in stated.items()}
    body = _recording(shown, stated.pop("reference", "REC-1"), kind="filed", target=held,
                      **{"outcome": outcome, "acknowledgement": "ACK-1", **stated})
    r = await post(real_client, company, f"{path}/record", body)
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    after = await _storage(real_engine, cid, path)
    assert _held_events(after) == _held_events(before), "another statutory submission was written"
    assert {o[0] for o in after["operations"]} == {o[0] for o in before["operations"]}, "an operation was invented"
    assert (after["sends"], after["journal"]) == (before["sends"], before["journal"]), "something was sent or posted"
    assert [t for t, _, _ in after["events"][len(before["events"]):]] in (
        ["tax_return.record_reconciled"], ["tax_return.answered", "tax_return.record_reconciled"]), after["events"][-2:]
    for source, stored in sources:
        assert await _storage(real_engine, source, path) == {**stored, "sends": after["sends"]}, "the source company changed"
    fact, value = expected or (None, None)
    want = value.replace("yesterday", yesterday) if value else None
    accepted = "accepted"
    reference = body["reference"]

    async def corrected(storage: dict, view: dict) -> None:
        stored = _stored_submission(storage, held)
        assert stored is not None and bool(stored.get("operation_id")) is (country == "zzES"), stored
        if fact:
            assert stored["external"][fact] == want, (fact, stored["external"])
        else:
            assert {b["box"]: (D_(b["base"]), D_(b["tax"])) for b in stored["boxes"]} == {
                b["box"]: (D_(b["base"]), D_(b["tax"])) for b in body["boxes"]}, stored["boxes"]
        assert (view["authority"] or {}).get("state") == accepted, view["authority"]
        assert reference in json.dumps(view["authority"]), view["authority"]
        assert view["recovery"]["accepted"] == held, view["recovery"]
        assert view["submitted"] is True, view["status"]
        assert storage["lock"] == end, storage["lock"]

    await corrected(after, await _shown(real_client, company, path))
    company = await _return_copy(real_engine, real_client, company, country=country)
    cid = company["company_id"]
    await corrected(await _storage(real_engine, cid, path), await _shown(real_client, company, path))
    if country != "zzES":
        return
    _, r = await _submission(real_client, company, "amend", path,
                             reconciled=(await _recovery(real_client, company, path))["fingerprint"])
    assert r.status_code == 200, r.text[:300]
    cited = await _cites(real_engine, cid)
    assert (cited["operation_id"], cited["state"], cited["authority_ids"].get("reference")) == (
        operation, "accepted", reference), cited


@pytest.mark.parametrize("route", ["local", "portable"])
async def test_a_sent_filing_s_recorded_acknowledgement_is_cited_apart_from_the_authority_s_ids(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, route):
    """A filing sent from here and accepted, then given an acknowledgement the authority never
    answered with, recorded on the return page (in the company that sent it, or after a portable
    copy, which leaves its operation behind): the stored submission keeps the authority's answer
    as it gave it and holds the acknowledgement beside it; where the return stands with the
    authority still reads only the authority's ids; and an amendment sent from here cites the
    filing as accepted with exactly those ids and, apart from them, the acknowledgement recorded.
    A record contradicting the filing's frozen figures is refused and leaves storage as it was."""
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, RETURN)
    body, r = await _submission(real_client, company, "file", RETURN,
                                reconciled=(await _recovery(real_client, company, RETURN))["fingerprint"])
    assert r.status_code == 200 and await _run() == 1, r.text[:300]
    held = SUBMISSION + body["idempotency_key"]
    cid = company["company_id"]
    shown = await _shown(real_client, company, RETURN)
    verified = shown["authority"]["ids"]
    assert shown["authority"]["state"] == "accepted" and verified and "ACK-E" not in json.dumps(verified), shown["authority"]
    reference = next(iter(verified.values()))
    before = await _storage(real_engine, cid, RETURN)
    r = await post(real_client, company, f"{RETURN}/record",
                   _recording(shown, reference, kind="filed", boxes=_stated(shown, 7), target=held))
    assert _refused_key(r, "tax_return.err_record_contradicts"), r.text[:300]
    assert await _storage(real_engine, cid, RETURN) == before, "a refused record wrote"
    r = await post(real_client, company, f"{RETURN}/record",
                   _recording(shown, reference, kind="filed", acknowledgement="ACK-E", target=held))
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    stored = _stored_submission(await _storage(real_engine, cid, RETURN), held)
    assert stored["supplement"]["acknowledgement"] == "ACK-E" and "external" not in stored, stored
    assert stored["authority"]["ids"] == verified, ("the authority's answer changed", stored["authority"])
    if route == "portable":
        company = await _return_copy(real_engine, real_client, company, country="zzES")
        cid = company["company_id"]
    view = await _shown(real_client, company, RETURN)
    assert (view["authority"]["state"], view["authority"]["ids"]) == ("accepted", verified), view["authority"]
    _, r = await _submission(real_client, company, "amend", RETURN,
                             reconciled=(await _recovery(real_client, company, RETURN))["fingerprint"])
    assert r.status_code == 200, r.text[:300]
    cited = await _cites(real_engine, cid)
    assert (cited["state"], cited["authority_ids"]) == ("accepted", verified), cited
    assert cited.get("acknowledgement") == "ACK-E", ("the citation lacks the acknowledgement recorded", cited)
