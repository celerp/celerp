# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A governed company's backups against what it sent to the tax authority. A backup never
carries statutory operations (they stay with the company that sent them), so a restored copy
is a company that has sent nothing: a document caught mid-send comes back as the authority
never saw it. A reset, and a replace (which ends in one), would delete the record of what was
sent, so either is refused while the company has sent anything."""
from __future__ import annotations

from sqlalchemy import text

from company_backup_support import download, read, restore
from l10n_c_support import COUNTRY_MODULE, data_dir, first_location, governed, store_credential  # noqa: F401 (fixture)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from migration_support import maker, real_client, real_engine  # noqa: F401 (fixture)
from tax_money_support import doc, get, line, post
from test_l10n_c_issuance import _authority, _run  # noqa: F401 (autouse fixture)
from test_l10n_country_update import _apply_country
from test_money_stock_and_contact_invariants import _auth_company, make_authed_token


async def _governed_company(real_engine, real_client) -> dict:
    async with maker(real_engine)() as s:
        auth = await _auth_company(s)
        await s.execute(text("UPDATE user_companies SET role='owner' WHERE company_id=:c"), {"c": auth["company_id"]})
        await s.commit()
        tok = await make_authed_token(s, str(auth["user_id"]), str(auth["company_id"]), "owner")
    auth.update(tok=tok, headers={"Authorization": f"Bearer {tok}"})
    await _apply_country(real_client, auth, "zzPH")
    await governed(real_client, auth, "zzPH")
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


async def test_restored_copy_issues_no_governed_number_until_its_next_number_is_confirmed(
        real_engine, real_client, zz_modules, data_dir):
    """A backup taken before an invoice the authority accepted, restored as a new company: the
    copy holds the backup's counters, so its next governed number is refused until the user sets
    the series' next number in the period the document is dated in (setting today's period does not
    cover an older one), and a copy of that copy has to confirm again."""
    auth = await _governed_company(real_engine, real_client)
    before = await download(real_client, auth["tok"])
    doc_id, r = await _issue(real_client, auth)
    assert r.status_code == 200 and r.json().get("issuing"), r.text
    await _run()
    accepted = (await get(real_client, auth, doc_id))["legal_facts"]["number"]

    r = await restore(real_client, auth["tok"], before, mode="new_company")
    assert r.status_code == 201, r.text
    copy = await _as(real_engine, auth, r.json()["company_id"])
    assert (await store_credential(real_client, copy, COUNTRY_MODULE["zzPH"])).status_code == 200
    draft, r = await _issue(real_client, copy)
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "documents.err_numbering_unconfirmed", r.text
    async with real_engine.connect() as c:
        sent = (await c.execute(text("SELECT count(*) FROM statutory_operations WHERE company_id=:c"),
                                {"c": copy["company_id"]})).scalar_one()
    assert sent == 0
    assert not (await get(real_client, copy, draft)).get("legal_facts")

    # The draft is dated in the period the accepted number was given in; today's period is a later one.
    dated = (await get(real_client, copy, draft))["issue_date"]
    r = await real_client.patch("/docs/sequences/invoice", headers=copy["headers"], json={"next": 2})
    assert r.status_code == 200, r.text
    r = await post(real_client, copy, f"/docs/{draft}/finalize")
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "documents.err_numbering_unconfirmed", r.text
    r = await real_client.patch("/docs/sequences/invoice", headers=copy["headers"], json={"next": 2, "day": dated})
    assert r.status_code == 200, r.text
    r = await post(real_client, copy, f"/docs/{draft}/finalize")
    assert r.status_code == 200 and r.json().get("issuing"), r.text
    issued = (await get(real_client, copy, draft))["legal_facts"]["number"]
    assert issued != accepted and issued.endswith("-0002"), issued

    r = await restore(real_client, copy["tok"], await download(real_client, copy["tok"]), mode="new_company")
    assert r.status_code == 201, r.text
    again = await _as(real_engine, auth, r.json()["company_id"])
    assert (await store_credential(real_client, again, COUNTRY_MODULE["zzPH"])).status_code == 200
    _, r = await _issue(real_client, again)
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "documents.err_numbering_unconfirmed", r.text
    # The company the backup was made from numbers on as it did.
    _, r = await _issue(real_client, auth)
    assert r.status_code == 200 and r.json().get("issuing"), r.text


def test_a_branch_series_is_confirmed_by_setting_its_own_next_number():
    """A restored company confirms a branch's own series by setting that series' next number;
    the type's series stays unconfirmed, and a branch with no series of its own is refused."""
    import pytest

    from celerp.accounting_roles import Refused
    from celerp.models.company import Company
    from celerp_docs.sequences import next_doc_ref, update_sequence

    company = Company(settings={"sequences": {"invoice": {"branch_series": {"b1": "INV-B1-{####}"}}},
                                "restored_backup": {"numbering_confirmed": []}})
    update_sequence(company, "invoice", next_num=7, branch="b1")
    confirmed = company.settings["restored_backup"]["numbering_confirmed"]
    assert len(confirmed) == 1 and confirmed[0].startswith("invoice@b1 "), confirmed
    assert next_doc_ref(company, "invoice", (), branch="b1") == "INV-B1-0007"
    assert next_doc_ref(company, "invoice", ()).endswith("-0001")
    with pytest.raises(Refused):
        update_sequence(company, "invoice", next_num=3, branch="b2")
