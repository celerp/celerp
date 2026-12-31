# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A contacts spreadsheet comes in with the gaps people leave in one.

Oracle: a row without a name is a new contact named from its company name, email or phone, in that
order, and said so on the review and the result; the name of a contact already in Celerp is never
replaced by such a name, and two rows of one company stay two contacts. A credit limit that is no
amount is left unset and named, never stored and never a reason to leave the contact out. Only a row
with nothing to name it by is left out, by its row number.
"""
from __future__ import annotations

from html import escape
from unittest.mock import patch

import pytest

from celerp.services import import_stage
from test_import_stage_invariants import _COMPANY_A, _cookies, _patched_api, _post
from test_subscriptions_import_rows import _count
from ui.i18n import t

pytestmark = pytest.mark.asyncio


@pytest.fixture
def books(client, auth, monkeypatch, tmp_path):
    monkeypatch.setattr("celerp.config.settings.data_dir", tmp_path)

    async def batch(token, path, records):
        r = await client.post(path, headers=auth["headers"], json={"records": records})
        assert r.status_code == 200, r.text
        return r.json()

    class Books:
        async def contact(self, **data):
            r = await client.post("/crm/contacts", headers=auth["headers"], json=data)
            assert r.status_code == 200, r.text

        async def step(self, step, text, **form):
            ref = import_stage.write_stage(_COMPANY_A, text)
            with _patched_api(_COMPANY_A, batch_import=batch):
                r = await _post(f"/crm/import/contacts/{step}", data={"csv_ref": ref, **form})
            assert r.status_code == 200, r.text
            return r.text

        async def contacts(self):
            r = await client.get("/crm/contacts", headers=auth["headers"], params={"exclude_self": True})
            return sorted(r.json()["items"], key=lambda c: c["name"])

    return Books()


def _said(key: str, **values) -> str:
    return escape(t(key, **values), quote=False)


def _named(name: str, field: str) -> str:
    return _said("contacts_import.name_derived", name=name, field=t(field))


async def test_a_row_without_a_name_is_named_from_what_it_states(books):
    text = ("name,company_name,email,phone\n,Shop Example,shop@example.test,\n"
            ",,ann@example.test,+1 555 010 0199\n,,,+1 555 010 0177\n")
    said = [_named("Shop Example", "label.company_name"), _named("ann@example.test", "field.contact_email"),
            _named("+1 555 010 0177", "field.contact_phone")]
    for step in ("revalidate", "confirm"):
        page = await books.step(step, text)
        assert all(s in page for s in said), step
    assert _count(page, "msg.created") == 3
    assert [c["name"] for c in await books.contacts()] == ["+1 555 010 0177", "Shop Example", "ann@example.test"]


async def test_a_file_without_a_name_column_reaches_the_review(books):
    page = await books.step("mapped", "Mail\nann@example.test\n", map__Mail="email")
    assert 'hx-post="/crm/import/contacts/confirm"' in page
    assert _named("ann@example.test", "field.contact_email") in page


async def test_a_contact_already_here_keeps_its_name(books):
    await books.contact(name="Ann Example", email="ann@example.test")
    page = await books.step("confirm", "name,company_name,email\n,Shop Example,ANN@example.test\n")
    assert _count(page, "msg.created") == 0 and _count(page, "msg.updated") == 1
    [ann] = await books.contacts()
    assert (ann["name"], ann["company_name"]) == ("Ann Example", "Shop Example")


async def test_two_rows_of_one_company_stay_two_contacts_and_come_in_once(books):
    text = "name,company_name,billing_address\n,Shop Example,1 First St\n,Shop Example,2 Second St\n"
    assert _count(await books.step("confirm", text), "msg.created") == 2
    again = await books.step("confirm", text)
    assert (_count(again, "msg.created"), _count(again, "msg.skipped")) == (0, 2)
    assert sorted(c["billing_address"] for c in await books.contacts()) == ["1 First St", "2 Second St"]


async def test_a_credit_limit_that_is_no_amount_is_left_unset_and_named(books):
    text = "name,credit_limit\nAnn Example,ask Bob\nBob Example,99999999999999.99\nCy Example,250\n"
    said = [_said("contacts_import.credit_limit_unset", name=n, value=v)
            for n, v in (("Ann Example", "ask Bob"), ("Bob Example", "99999999999999.99"))]
    for step in ("revalidate", "confirm"):
        page = await books.step(step, text)
        assert all(s in page for s in said), step
    assert [(c["name"], c.get("credit_limit")) for c in await books.contacts()] == [
        ("Ann Example", None), ("Bob Example", None), ("Cy Example", 250.0)]


async def test_only_a_row_with_nothing_to_name_it_by_is_left_out(books):
    text = "name,email,billing_address\nAnn Example,,\n,,1 First St\n"
    said = _said("contacts_import.left_out_nameless", row=2)
    for step in ("revalidate", "confirm"):
        page = await books.step(step, text)
        assert said in page, step
    assert [c["name"] for c in await books.contacts()] == ["Ann Example"]


async def test_the_columns_are_named_in_the_readers_language(books):
    cookies = {**_cookies(), "celerp_lang": "de"}
    with _patched_api(_COMPANY_A), patch("test_import_stage_invariants._cookies", return_value=cookies):
        page = await _post("/crm/import/contacts/preview",
                           files={"csv_file": ("a.csv", b"name,limit\nAnn Example,250\n")})
    assert t("label.credit_limit", "de") in page.text and t("label.credit_limit", "en") not in page.text
