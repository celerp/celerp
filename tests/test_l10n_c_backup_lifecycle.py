# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A governed company's backups against what it sent to the tax authority. A backup never
carries statutory operations (they stay with the company that sent them), so a restored copy
is a company that has sent nothing: a document caught mid-send comes back as the authority
never saw it. A reset, and a replace (which ends in one), would delete the record of what was
sent, so either is refused while the company has sent anything."""
from __future__ import annotations

import datetime as dt
import json
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from celerp.compliance import operations
from celerp.services.business_time import business_today
from company_backup_support import download, read, restore
from l10n_c_support import COUNTRY_MODULE, data_dir, first_location, governed, store_credential  # noqa: F401 (fixture)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from migration_support import maker, real_client, real_engine  # noqa: F401 (fixture)
from tax_money_support import doc, get, line, post
from test_l10n_c_issuance import _authority, _run  # noqa: F401 (autouse fixture)
from test_l10n_country_update import _apply_country
from test_money_stock_and_contact_invariants import _auth_company, make_authed_token
from test_ui import _authed, ui_client  # noqa: F401 (fixture)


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
    doc_id = await doc(real_client, auth, "invoice", [line(100.0)], from_location_id=loc)
    r = await post(real_client, auth, f"/docs/{doc_id}/finalize")
    assert r.status_code == 200 and r.json().get("issuing"), r.text
    return doc_id


async def _as(real_engine, auth, company_id) -> dict:
    async with maker(real_engine)() as s:
        tok = await make_authed_token(s, str(auth["user_id"]), str(company_id), "owner")
    return {**auth, "company_id": str(company_id), "tok": tok, "headers": {"Authorization": f"Bearer {tok}"}}


async def test_restored_invoice_caught_mid_send_comes_back_as_never_sent(real_engine, real_client, zz_modules,
                                                                         data_dir):
    auth = await _governed_company(real_engine, real_client)
    doc_id = await _sending(real_client, auth)
    number = (await get(real_client, auth, doc_id))["legal_facts"]["number"]
    r = await restore(real_client, auth["tok"], await download(real_client, auth["tok"]), mode="new_company")
    assert r.status_code == 201, r.text
    copy = await _as(real_engine, auth, r.json()["company_id"])

    restored = await get(real_client, copy, doc_id)
    assert not restored.get("legal_facts") and restored["status"] == "draft", restored
    assert number in restored["void_numbers"], restored
    r = await real_client.patch(f"/docs/{doc_id}", headers=copy["headers"], json={"notes": "checked"})
    assert r.status_code == 200, r.text
    # The source company's own send is untouched.
    assert (await get(real_client, auth, doc_id))["legal_facts"]["issuing"]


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
    doc_id = await doc(real_client, auth, "invoice", [line(100.0)], from_location_id=loc)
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
    return await doc(real_client, auth, "invoice", [line(100.0)], from_location_id=loc, issue_date=day.isoformat())


def _refused(r, key: str) -> bool:
    return r.status_code == 409 and r.json()["detail"]["message_key"] == key


async def _sent_by(real_engine, company_id) -> int:
    async with real_engine.connect() as c:
        return (await c.execute(text("SELECT count(*) FROM statutory_operations WHERE company_id=:c"),
                                {"c": company_id})).scalar_one()


async def test_restored_invoice_the_backup_left_unanswered_is_not_sent_again(real_engine, real_client, zz_modules,
                                                                             data_dir):
    """Disaster recovery of the same taxpayer: an invoice was sent and the authority accepted it,
    but the backup was taken before the answer came. The restored copy, with the taxpayer's
    credential and its series confirmed, does not send that sale to the authority again while
    nothing says whether the authority holds it."""
    auth = await _governed_company(real_engine, real_client)
    doc_id = await _sending(real_client, auth)
    backup = await download(real_client, auth["tok"])
    await _run()
    assert (await get(real_client, auth, doc_id))["status"] != "draft"

    copy = await _copy(real_engine, real_client, auth, backup)
    r = await real_client.patch("/docs/sequences/invoice", headers=copy["headers"], json={"confirm": True})
    assert r.status_code == 200, r.text
    await post(real_client, copy, f"/docs/{doc_id}/finalize")
    assert await _sent_by(real_engine, copy["company_id"]) == 0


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
    the series. Setting a next number is not the confirmation. The confirmation covers the
    counters the copy carries and today's period, never an older period it holds no counter for,
    which is confirmed with its own next number; a period that starts after the confirmation is
    not refused. A copy of that copy has to confirm again."""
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


# The confirmation grid: before and after a series is confirmed (on CONFIRM_DAY, 2026-12-15), every
# period a document can be dated in: one the series carries a counter for, an older one it does not,
# the confirmation's own and a later one; for the type's series and a branch's own series.
CONFIRM_DAY = dt.date(2026, 12, 15)
_PERIODS = {"carried": dt.date(2026, 10, 3), "older": dt.date(2026, 11, 3), "same": dt.date(2026, 12, 1),
            "later": dt.date(2027, 1, 2)}
_REFUSED_AFTER = {"older"}


def _restored_company():
    from celerp.models.company import Company

    counters = {"period_counters": {"2026/10": 6}}
    return Company(id="c1", settings={
        "sequences": {"invoice": {**counters, "branch_series": {"b1": "{PREFIX}-B1-{YY}{MM}-{####}"}},
                      "invoice@b1": dict(counters)},
        "restored_backup": {"numbering_confirmed": {}}})


async def _claim(monkeypatch, company, day: dt.date, branch: str | None):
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


@pytest.mark.parametrize("branch", [None, "b1"])
@pytest.mark.parametrize("period", sorted(_PERIODS))
async def test_a_confirmation_covers_the_counters_the_series_carries_and_every_later_period(
        monkeypatch, branch, period):
    from celerp_docs.sequences import update_sequence

    refused = "documents.err_numbering_unconfirmed"
    company, day = _restored_company(), _PERIODS[period]
    assert await _claim(monkeypatch, company, day, branch) == refused
    update_sequence(company, "invoice", next_num=9, branch=branch)
    assert await _claim(monkeypatch, company, day, branch) == refused
    update_sequence(company, "invoice", confirm=True, branch="b1" if branch is None else None)
    assert await _claim(monkeypatch, company, day, branch) == refused
    update_sequence(company, "invoice", confirm=True, branch=branch)
    got = await _claim(monkeypatch, company, day, branch)
    assert (got == refused) == (period in _REFUSED_AFTER), got
    if period in _REFUSED_AFTER:
        update_sequence(company, "invoice", confirm=True, next_num=4, day=day, branch=branch)
        assert (await _claim(monkeypatch, company, day, branch)).endswith("-0004")
    # A company that was never restored confirms nothing.
    plain = _restored_company()
    plain.settings = {k: v for k, v in plain.settings.items() if k != "restored_backup"}
    assert await _claim(monkeypatch, plain, day, branch) != refused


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


async def _return_copy(real_engine, real_client, auth) -> dict:
    """The company's backup restored as a new company that uses the zzES module again."""
    r = await restore(real_client, auth["tok"], await download(real_client, auth["tok"]), mode="new_company")
    assert r.status_code == 201, r.text
    copy = await _as(real_engine, auth, r.json()["company_id"])
    assert (await store_credential(real_client, copy, COUNTRY_MODULE["zzES"])).status_code == 200
    async with maker(real_engine)() as s:
        await s.execute(text(
            "UPDATE companies SET settings = jsonb_set(settings::jsonb, '{enabled_modules}', "
            "(settings::jsonb -> 'enabled_modules') || CAST(:m AS jsonb))::json WHERE id=:c"),
            {"m": json.dumps([COUNTRY_MODULE["zzES"]]), "c": copy["company_id"]})
        await s.commit()
    return copy


async def _prepared(real_client, auth) -> str:
    r = await post(real_client, auth, f"{RETURN}/prepare")
    assert r.status_code == 200, r.text
    return r.json()["digest"]


@pytest.mark.parametrize("answer", ["rejected", "none", "accepted", "amendment unanswered"])
async def test_restored_return_stands_only_as_the_authority_accepted_it(real_engine, real_client, zz_modules,
                                                                        data_dir, answer):
    """A tax return in a backup restored as a new company. The copy holds no operation, so a
    filing the authority rejected or never answered comes back as never filed: it is filed again
    from the copy as an original and cannot be amended. A filing the authority accepted stays
    filed with the authority's ids, cannot be filed twice and is amended; an amendment the
    authority never answered comes back as never sent, so the same amendment sends from the copy."""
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
    source = (await real_client.get(RETURN, headers=auth["headers"])).json()
    copy = await _return_copy(real_engine, real_client, auth)

    restored = (await real_client.get(RETURN, headers=copy["headers"])).json()
    request = {"idempotency_key": uuid.uuid4().hex, **amendment, "digest": await _prepared(real_client, copy)}
    if answer in ("rejected", "none"):
        assert (restored["status"], restored["submitted"], restored["filed"]) == ("prepared", False, None), restored
        r = await post(real_client, copy, f"{RETURN}/amend", request)
        assert r.status_code == 409 and r.json()["detail"]["message_key"] == "tax_return.err_nothing_filed", r.text
        r = await post(real_client, copy, f"{RETURN}/file", {"idempotency_key": uuid.uuid4().hex, "digest": request["digest"]})
    else:
        ids = source["filed"]["authority"]["ids"]
        assert ids and source["filed"]["authority"]["state"] == "accepted", source
        assert (restored["status"], restored["submitted"], restored["amendments"]) == ("filed", True, []), restored
        assert restored["authority"]["state"] == "accepted" and restored["authority"]["ids"] == ids, restored
        r = await post(real_client, copy, f"{RETURN}/file", {"idempotency_key": uuid.uuid4().hex, "digest": request["digest"]})
        assert r.status_code == 409 and r.json()["detail"]["message_key"] == "tax_return.err_overlap", r.text
        assert await _sent_by(real_engine, copy["company_id"]) == 0
        r = await post(real_client, copy, f"{RETURN}/amend", request)
        cited = {"operation_id": source["filed"]["operation_id"], "state": "accepted", "authority_ids": ids}
    assert r.status_code == 200 and r.json()["operation_id"], r.text
    async with maker(real_engine)() as s:
        sent = await operations.for_document(s, uuid.UUID(copy["company_id"]), "tax_return:303:2026-3T")
    assert [o.operation_id for o in sent] == [r.json()["operation_id"]], "the copy sends the one submission made from it"
    submission = operations.submission_of(sent[0])
    assert (submission["amendment"], submission["previous"], submission["accepted"]) == (
        (False, None, None) if answer in ("rejected", "none") else (True, cited, cited)), submission
