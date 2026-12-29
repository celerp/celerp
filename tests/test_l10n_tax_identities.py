# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Tax identities: the company and every contact hold a list of {scheme, number, label,
valid_from} rows instead of one free-text tax id. Both writers take the list with the fingerprint
of the list it was edited from and check each row by one rule; a country module's validator
message saves beside the value; printed documents, the report header and the contact copy on a
document read the number in force on the document date; the self contact and imported contacts
carry the list."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from celerp.localization.taxcodes import list_fingerprint
from l10n_b_support import (company_tax_ids, contact_state, patch_contact, pdf_text, settings, ui,
                            zz_company)
from l10n_compliance_support import COUNTRY_MODULE, admit
from tax_money_support import ISSUE, contact, doc, finalized, get, line, ok

LATER = "2026-11-15"


@pytest.fixture
def zz_modules(monkeypatch):
    yield from admit(monkeypatch, *COUNTRY_MODULE.values())


def _row(number: str, valid_from: str | None = "2026-01-01", scheme: str = "ph-tin", label: str = "TIN") -> dict:
    return {"scheme": scheme, "number": number, "label": label, "valid_from": valid_from}


async def _contact_tax_ids(client, auth, cid: str, rows: list[dict]):
    """Save a contact's tax identities from the list last read."""
    old = list_fingerprint((await contact_state(client, auth, cid)).get("tax_ids") or [])
    return await patch_contact(client, auth, cid, {"tax_ids": {"new": rows, "old_fingerprint": old}})


async def test_tax_ids_list_company_and_contact(client, session):
    auth = await zz_company(client, session)
    rows = [_row("123456789"), _row("987654321", None, "other", "Old number")]

    r = await company_tax_ids(client, auth, rows)
    assert r.status_code == 200, r.text
    stored = await settings(client, auth)
    assert stored["tax_ids"] == rows
    assert "tax_id" not in stored

    cid = await contact(client, auth, "Buyer PH", "customer")
    r = await _contact_tax_ids(client, auth, cid, rows)
    assert r.status_code == 200, r.text
    state = await contact_state(client, auth, cid)
    assert state["tax_ids"] == rows
    assert "tax_id" not in state

    # Every row rule refuses the save and names the row; nothing is written.
    good = _row("123456789")
    refused = {
        "scheme outside the pack": _row("123456789", "2026-02-01", scheme="es-nif"),
        "empty number": _row("", "2026-02-01"),
        "number over 64": _row("1" * 65, "2026-02-01"),
        "label over 64": _row("123456789", "2026-02-01", label="L" * 65),
        "bad date": _row("123456789", "2026-13-01"),
        "two rows from one date": _row("111111111", "2026-01-01"),
    }
    for case, bad in refused.items():
        r = await company_tax_ids(client, auth, [good, bad])
        assert r.status_code == 422, (case, r.text)
        assert "Row 2" in r.text, (case, r.text)
        r = await _contact_tax_ids(client, auth, cid, [good, bad])
        assert r.status_code == 422, (case, r.text)
        assert "Row 2" in r.text, (case, r.text)
    assert (await settings(client, auth))["tax_ids"] == rows
    assert (await contact_state(client, auth, cid))["tax_ids"] == rows

    # Removing every row empties the list.
    r = await company_tax_ids(client, auth, [])
    assert r.status_code == 200, r.text
    assert (await settings(client, auth))["tax_ids"] == []


async def test_tax_ids_stale_write_refused(client, session):
    auth = await zz_company(client, session)
    read = list_fingerprint((await settings(client, auth)).get("tax_ids") or [])
    r = await company_tax_ids(client, auth, [_row("123456789")], read)
    assert r.status_code == 200, r.text
    r = await company_tax_ids(client, auth, [_row("987654321")], read)
    assert r.status_code == 409, r.text
    assert [row["number"] for row in (await settings(client, auth))["tax_ids"]] == ["123456789"]

    cid = await contact(client, auth, "Buyer PH", "customer")
    read = list_fingerprint((await contact_state(client, auth, cid)).get("tax_ids") or [])
    first = await patch_contact(client, auth, cid, {"tax_ids": {"new": [_row("123456789")], "old_fingerprint": read}})
    assert first.status_code == 200, first.text
    second = await patch_contact(client, auth, cid, {"tax_ids": {"new": [_row("987654321")], "old_fingerprint": read}})
    assert second.status_code == 409, second.text
    assert [row["number"] for row in (await contact_state(client, auth, cid))["tax_ids"]] == ["123456789"]


async def test_contact_page_edits_and_removes_a_tax_id(client, session):
    """On the contact page a click-to-edit save changes a row's number, typing in the empty row adds
    one, and Remove drops a row; each save carries the fingerprint of the list shown."""
    auth = await zz_company(client, session)
    cid = await contact(client, auth, "Buyer PH", "customer")
    assert (await _contact_tax_ids(client, auth, cid, [_row("123456789")])).status_code == 200

    async def shown() -> tuple[list[dict], str]:
        rows = (await contact_state(client, auth, cid))["tax_ids"]
        return rows, list_fingerprint(rows)

    rows, fingerprint = await shown()
    r = await ui(auth, "PATCH", f"/contacts/{cid}/tax-ids/0/number", data={"value": "111222333", "fingerprint": fingerprint})
    assert r.status_code == 200 and 'id="tax-ids-section"' in r.text
    rows, fingerprint = await shown()
    assert [row["number"] for row in rows] == ["111222333"]

    r = await ui(auth, "PATCH", f"/contacts/{cid}/tax-ids/1/number", data={"value": "444555666", "fingerprint": fingerprint})
    assert r.status_code == 200
    rows, fingerprint = await shown()
    assert [row["number"] for row in rows] == ["111222333", "444555666"]

    r = await ui(auth, "POST", f"/contacts/{cid}/tax-ids/0/remove", data={"fingerprint": fingerprint})
    assert r.status_code == 200
    assert [row["number"] for row in (await shown())[0]] == ["444555666"]


async def test_tax_id_validator_message_saves_value(client, session, zz_modules):
    auth = await zz_company(client, session)
    rows = [_row("12"), _row("123456789", "2026-11-01")]

    r = await company_tax_ids(client, auth, rows)
    assert r.status_code == 200, r.text
    assert r.json()["tax_id_messages"] == ["A TIN is 9 digits", None]
    assert [row["number"] for row in (await settings(client, auth))["tax_ids"]] == ["12", "123456789"]

    cid = await contact(client, auth, "Buyer PH", "customer")
    r = await _contact_tax_ids(client, auth, cid, rows)
    assert r.status_code == 200, r.text
    assert r.json()["tax_id_messages"] == ["A TIN is 9 digits", None]
    assert [row["number"] for row in (await contact_state(client, auth, cid))["tax_ids"]] == ["12", "123456789"]


async def test_tax_id_census_readers_use_identity(client, session):
    from ui.api_client import _flatten_company
    from ui.components.report_kit import report_header
    from fasthtml.common import to_xml

    auth = await zz_company(client, session)
    assert (await company_tax_ids(client, auth, [_row("111111111"), _row("222222222", "2026-11-01")])).status_code == 200
    cid = await contact(client, auth, "Buyer PH", "customer")
    assert (await _contact_tax_ids(client, auth, cid, [_row("333333333"), _row("444444444", "2026-11-01")])
            ).status_code == 200

    early = await doc(client, auth, "invoice", [line(100.0)], contact_id=cid)
    late = await doc(client, auth, "invoice", [line(100.0)], contact_id=cid, issue_date=LATER)
    expected = {early: ("111111111", "333333333"), late: ("222222222", "444444444")}
    for doc_id, (seller, buyer) in expected.items():
        state = await get(client, auth, doc_id)
        assert state["contact_tax_id"] == buyer
        other = {"111111111", "222222222", "333333333", "444444444"} - {seller, buyer}
        printed = await ui(auth, "GET", f"/docs/{doc_id}/print")
        assert printed.status_code == 200, printed.text
        pdf = await client.get(f"/docs/{doc_id}/pdf", headers=auth["headers"])
        assert pdf.status_code == 200, pdf.text
        for text in (printed.text, pdf_text(pdf.content)):
            assert seller in text and buyer in text
            assert not any(number in text for number in other)

    # An issued document keeps the copy it took when the contact's number changes later.
    assert (await finalized(client, auth, early))["contact_tax_id"] == "333333333"
    assert (await _contact_tax_ids(client, auth, cid, [_row("555555555"), _row("444444444", "2026-11-01")])
            ).status_code == 200
    assert (await get(client, auth, early))["contact_tax_id"] == "333333333"
    assert "333333333" in (await ui(auth, "GET", f"/docs/{early}/print")).text

    # The report header prints the company number in force today.
    company = _flatten_company(ok(await client.get("/companies/me", headers=auth["headers"])))
    header = to_xml(report_header(company, "Report"))
    assert "222222222" in header and "111111111" not in header


async def test_self_contact_copies_tax_ids(client, session):
    from celerp.models.company import Company
    from celerp.services.company_lock import locked_company
    from celerp_contacts.migrations import backfill_self_contact_identity

    auth = await zz_company(client, session)
    cid = await contact(client, auth, "Self Co", "both")
    company = await locked_company(session, auth["company_id"])
    company.settings = {**(company.settings or {}), "self_contact_id": cid}
    await session.commit()

    rows = [_row("123456789")]
    assert (await company_tax_ids(client, auth, rows)).status_code == 200
    session.expire_all()
    assert (await session.get(Company, auth["company_id"])).settings["tax_ids"] == rows
    assert await backfill_self_contact_identity(session, auth["company_id"]) is True
    await session.commit()
    state = await contact_state(client, auth, cid)
    assert state["tax_ids"] == rows
    assert "tax_id" not in state


async def test_self_contact_an_earlier_release_filled_still_receives_its_tax_ids(client, session):
    """An earlier release filled phone and email under the key self-migrate:identity:<id>; the
    tax number rows are still copied, never dropped as a repeat of that event."""
    from celerp.events.engine import emit_event
    from celerp.models.company import Company
    from celerp.services.company_lock import locked_company
    from celerp_contacts.migrations import backfill_self_contact_identity

    auth = await zz_company(client, session)
    cid = await contact(client, auth, "Self Co", "both")
    company = await locked_company(session, auth["company_id"])
    company.settings = {**(company.settings or {}), "self_contact_id": cid}
    await emit_event(session, company_id=auth["company_id"], entity_id=cid, entity_type="contact",
                     event_type="crm.contact.updated", data={"fields_changed": {}}, actor_id=None,
                     location_id=None, source="migration", idempotency_key=f"self-migrate:identity:{cid}",
                     metadata_={})
    await session.commit()

    rows = [_row("123456789")]
    assert (await company_tax_ids(client, auth, rows)).status_code == 200
    session.expire_all()
    assert (await session.get(Company, auth["company_id"])).settings["tax_ids"] == rows
    assert await backfill_self_contact_identity(session, auth["company_id"]) is True
    await session.commit()
    assert (await contact_state(client, auth, cid))["tax_ids"] == rows


async def test_a_field_the_backfill_filled_and_the_user_cleared_stays_cleared(client, session):
    """The backfill runs at every startup. Phone, email and tax number rows it filled once and the
    user then cleared on the company's own contact stay cleared at the next startup, whichever of
    them were cleared."""
    from celerp.services.company_lock import locked_company
    from celerp_contacts.migrations import backfill_self_contact_identity

    auth = await zz_company(client, session)
    cid = await contact(client, auth, "Self Co", "both")
    company = await locked_company(session, auth["company_id"])
    company.settings = {**(company.settings or {}), "self_contact_id": cid, "phone": "+1 555 0100",
                        "email": "office@example.test"}
    await session.commit()
    assert (await company_tax_ids(client, auth, [_row("123456789")])).status_code == 200
    session.expire_all()
    assert await backfill_self_contact_identity(session, auth["company_id"]) is True
    await session.commit()
    state = await contact_state(client, auth, cid)
    assert (state["phone"], state["email"], state["tax_ids"]) == ("+1 555 0100", "office@example.test",
                                                                  [_row("123456789")])

    for cleared in ({"phone": {"new": ""}}, {"email": {"new": ""}}):
        assert (await patch_contact(client, auth, cid, cleared)).status_code == 200
        session.expire_all()
        await backfill_self_contact_identity(session, auth["company_id"])
        await session.commit()
        state = await contact_state(client, auth, cid)
        assert not any(state.get(f) for f in cleared), state
    assert (await _contact_tax_ids(client, auth, cid, [])).status_code == 200
    session.expire_all()
    await backfill_self_contact_identity(session, auth["company_id"])
    await session.commit()
    state = await contact_state(client, auth, cid)
    assert not state.get("phone") and not state.get("email") and not state.get("tax_ids"), state


async def test_migration_sink_writes_tax_ids(session):
    from celerp.importers.schema import CIFContact
    from celerp.models.projections import Projection
    from test_posting_roles_migration_sinks import _PROVENANCE, _staged_context, _via

    context = await _staged_context(session)
    record = CIFContact(**_PROVENANCE, source_type="Customer", source_external_id="party-1", name="Harbor Traders",
                        roles=["customer"], tax_id="TAX-123")
    assert (await _via(context, "contacts", [record])).errors == []
    states = (await session.execute(select(Projection.state).where(
        Projection.company_id == context.company_id, Projection.entity_type == "contact"))).scalars().all()
    [state] = [s for s in states if s.get("name") == "Harbor Traders"]
    assert state["tax_ids"] == [{"scheme": "other", "number": "TAX-123", "label": "", "valid_from": None}]
    assert "tax_id" not in state
