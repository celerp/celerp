# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A subscriptions spreadsheet names its contacts as people do, and states no more than it states.

Oracle: a contact is linked only when its id, email or name fits exactly one contact, and is
otherwise kept as text and named on the review and the result. A direction or billing frequency
Celerp does not know is asked on the review, per word the file uses; a row whose question is left
open is not imported and is named. No row changes direction, and two different subscriptions of one
name and date both come in, once, in whatever order the file lists them.
"""
from __future__ import annotations

import asyncio
import re
from html import escape
from unittest.mock import AsyncMock

import pytest

from celerp.services import import_stage
from test_import_stage_invariants import _COMPANY_A, _patched_api, _post
from ui import api_client as api
from ui.i18n import t
from ui.routes.csv_import import MAX_QUESTIONS, column_mapping_form
from fasthtml.common import to_xml

pytestmark = pytest.mark.asyncio

HEAD = "name,doc_type,frequency,start_date,contact_id\n"


@pytest.fixture
def books(client, auth, monkeypatch, tmp_path):
    monkeypatch.setattr("celerp.config.settings.data_dir", tmp_path)
    # The result is read here, so a slow machine waits for it instead of getting the progress page.
    monkeypatch.setattr("ui.routes.import_progress.SHOW_AFTER", 60)

    async def create(token, payload):
        r = await client.post("/docs", headers=auth["headers"], json=payload)
        if r.status_code != 200:
            detail = r.json()["detail"]
            raise api.APIError(r.status_code, detail.get("message") if isinstance(detail, dict) else detail, detail)
        return r.json()

    async def agreements(token, params=None):
        r = await client.get("/subscriptions", headers=auth["headers"], params=params or {})
        assert r.status_code == 200, r.text
        return r.json()

    async def contacts(token, params=None):
        r = await client.get("/crm/contacts", headers=auth["headers"], params=params or {})
        assert r.status_code == 200, r.text
        return r.json()

    async def ledger(token, params=None):
        r = await client.get("/ledger", headers=auth["headers"], params={**(params or {}), "history": "true"})
        assert r.status_code == 200, r.text
        return r.json()

    class Books:
        list_contacts = staticmethod(contacts)
        list_ledger = staticmethod(ledger)

        async def choose(self, sub, contact_id, name):
            """The person chooses another contact on a subscription in Celerp."""
            r = await client.patch(f"/docs/{sub['id']}", headers=auth["headers"], json={"fields_changed": {
                "contact_id": {"old": sub.get("contact_id"), "new": contact_id},
                "contact_name": {"old": sub.get("contact_name"), "new": name}}})
            assert r.status_code == 200, r.text

        async def contact(self, **data):
            r = await client.post("/crm/contacts", headers=auth["headers"], json=data)
            assert r.status_code == 200, r.text
            return r.json()["id"]

        async def edit(self, contact_id, **new):
            """The person corrects a contact in the directory."""
            r = await client.patch(f"/crm/contacts/{contact_id}", headers=auth["headers"], json={
                "fields_changed": {field: {"new": value} for field, value in new.items()}})
            assert r.status_code == 200, r.text

        async def step(self, step, text, **form):
            ref = import_stage.write_stage(_COMPANY_A, text)
            with _patched_api(_COMPANY_A, create_doc=create, list_contacts=self.list_contacts,
                              list_subscriptions=agreements, list_ledger=self.list_ledger):
                r = await _post(f"/subscriptions/import/{step}", data={"csv_ref": ref, **form})
            assert r.status_code == 200, r.text
            return r.text

        async def subs(self):
            out = []
            for kind in ("subscription_invoice", "subscription_po"):
                r = await client.get(f"/docs?doc_type={kind}", headers=auth["headers"])
                out += r.json()["items"]
            return sorted(out, key=lambda d: (d["name"], d["doc_type"], d.get("contact_name") or ""))

    return Books()


def _count(page: str, key: str) -> int:
    found = re.search(r'import-card-value">(\d+)</div>\s*<div class="import-card-label">' + re.escape(t(key)), page)
    return int(found.group(1))


def _left_out(row: int, contact: str, direction: str = "sales") -> str:
    return escape(t("subscriptions_import.repeated", row=row, subscription=", ".join(
        ("Support plan", "2026-01-01", t(f"subscriptions.type_{direction}"), contact))), quote=False)


async def test_a_contact_is_found_by_its_name_or_email(books):
    ann = await books.contact(name="Ann Example", email="ann@example.test")
    shop = await books.contact(name="Shop Example")
    page = await books.step("confirm", HEAD + "A,sales,monthly,2026-01-01,ANN@example.test\n"
                            f"B,sales,monthly,2026-01-01, shop  example\nC,sales,monthly,2026-01-01,{shop}\n")
    assert _count(page, "msg.created") == 3
    subs = await books.subs()
    assert [s["contact_id"] for s in subs] == [ann, shop, shop]
    assert [s["contact_name"] for s in subs] == ["Ann Example", "Shop Example", "Shop Example"]


async def test_a_contact_that_fits_none_or_several_is_kept_as_text_and_named(books):
    for email in ("one@example.test", "two@example.test"):
        await books.contact(name="Twin Example", email=email)
    text = HEAD + "A,sales,monthly,2026-01-01,Twin Example\nB,sales,monthly,2026-01-01,Nobody Example\n"
    said = [escape(t("subscriptions_import.contact_unmatched", name=n, contact=c), quote=False)
            for n, c in (("A", "Twin Example"), ("B", "Nobody Example"))]
    for step in ("revalidate", "confirm"):
        page = await books.step(step, text)
        assert all(s in page for s in said), step
    subs = await books.subs()
    assert [(s.get("contact_id"), s["contact_name"]) for s in subs] == [(None, "Twin Example"), (None, "Nobody Example")]


async def test_contacts_that_cannot_be_read_do_not_stop_the_import(books):
    books.list_contacts = AsyncMock(side_effect=api.APIError(403, "Not allowed."))
    page = await books.step("confirm", HEAD + "A,sales,monthly,2026-01-01,Ann Example\n")
    assert _count(page, "msg.created") == 1
    assert t("subscriptions_import.contact_unmatched", name="A", contact="Ann Example") in page


async def test_a_contact_past_the_first_page_is_found(books, monkeypatch):
    from ui.routes import subscriptions_import
    monkeypatch.setattr(subscriptions_import, "_CONTACT_PAGE", 1)
    await books.contact(name="Aaa Example")
    last = await books.contact(name="Zzz Example")
    await books.step("confirm", HEAD + "A,sales,monthly,2026-01-01,Zzz Example\n")
    assert (await books.subs())[0]["contact_id"] == last


async def test_a_frequency_is_read_in_the_words_people_use(books):
    await books.step("confirm", HEAD + "A,sales,Monthly,2026-01-01,\nB,sales,yearly,2026-01-01,\nC,sales,Every 2 weeks,2026-01-01,\n")
    assert [s["frequency"] for s in await books.subs()] == ["monthly", "annually", "biweekly"]


async def test_a_file_without_a_frequency_is_asked_once_and_never_assumed_monthly(books):
    text = "name,start_date\nA,2026-01-01\nB,2026-02-01\n"
    page = await books.step("revalidate", text)
    assert page.count('name="frequency_written"') == 1
    assert escape(t("subscriptions_import.frequency_missing", n=2), quote=False) in page
    page = await books.step("confirm", text, frequency_written="", frequency_chosen="")
    assert _count(page, "msg.created") == 0 and await books.subs() == []
    assert t("subscriptions_import.left_out_frequency", name="A") in page
    page = await books.step("confirm", text, frequency_written="", frequency_chosen="quarterly")
    assert _count(page, "msg.created") == 2
    assert {s["frequency"] for s in await books.subs()} == {"quarterly"}


async def test_an_unknown_direction_is_asked_and_never_read_as_sales(books):
    text = HEAD + "A,purchase order,monthly,2026-01-01,\nB,outgoing,monthly,2026-01-01,\nC,sales,monthly,2026-01-01,\n"
    page = await books.step("revalidate", text)
    assert escape(t("subscriptions_import.direction_unknown", word="outgoing", n=1), quote=False) in page
    page = await books.step("confirm", text)
    assert _count(page, "msg.created") == 1
    assert t("subscriptions_import.left_out_direction", name="B") in page
    await books.step("confirm", text, doc_type_written=["purchase order", "outgoing"],
                     doc_type_chosen=["subscription_po", "subscription_po"])
    assert [(s["name"], s["doc_type"]) for s in await books.subs()] == [
        ("A", "subscription_po"), ("B", "subscription_po"), ("C", "subscription_invoice")]


async def test_a_blank_direction_beside_stated_ones_is_not_assumed(books):
    text = HEAD + "A,purchasing,monthly,2026-01-01,\nB,,monthly,2026-01-01,\n"
    page = await books.step("confirm", text)
    assert t("subscriptions_import.left_out_direction", name="B") in page
    assert [s["name"] for s in await books.subs()] == ["A"]


async def test_two_subscriptions_of_one_name_and_date_both_come_in_once(books):
    rows = ["Hosting,sales,monthly,2026-01-01,Ann Example\n", "Hosting,sales,monthly,2026-01-01,Bob Example\n",
            "Hosting,purchasing,monthly,2026-01-01,Ann Example\n"]
    page = await books.step("confirm", HEAD + "".join(rows))
    assert _count(page, "msg.created") == 3
    page = await books.step("confirm", HEAD + "".join(reversed(rows)))
    assert (_count(page, "msg.created"), _count(page, "msg.skipped")) == (0, 3)
    assert len(await books.subs()) == 3


async def test_the_same_plan_for_another_customer_comes_in_from_a_second_file(books):
    for name in ("Ann", "Bob", "Cy"):
        await books.contact(name=name)
    row = "Support plan,sales,monthly,2026-01-01,{}\n"
    assert _count(await books.step("confirm", HEAD + row.format("Bob")), "msg.created") == 1
    # Ann sorts before Bob, who is in already: she comes in and he does not come in again.
    page = await books.step("confirm", HEAD + row.format("Ann") + row.format("Bob"))
    assert (_count(page, "msg.created"), _count(page, "msg.skipped")) == (1, 1)
    page = await books.step("confirm", HEAD + row.format("Cy"))
    assert _count(page, "msg.created") == 1 and "Error details" not in page
    page = await books.step("confirm", HEAD + "".join(row.format(n) for n in ("Cy", "Bob", "Ann")))
    assert (_count(page, "msg.created"), _count(page, "msg.skipped")) == (0, 3)
    assert [s["contact_name"] for s in await books.subs()] == ["Ann", "Bob", "Cy"]


@pytest.mark.parametrize("written,known_before,known_after", [
    ("Acme", False, False), ("Acme", True, True), ("Acme", False, True), ("billing@acme.test", False, True),
])
async def test_a_file_imported_again_after_its_contact_was_changed_adds_nothing(
        books, written, known_before, known_after):
    """The subscription a row made is that row, whatever its contact is now."""
    other = await books.contact(name="Acme Holdings Ltd")
    if known_before:
        await books.contact(name="Acme", email="billing@acme.test")
    row = "Support plan,sales,monthly,2026-01-01,{}\n"
    text = HEAD + row.format(written)
    assert _count(await books.step("confirm", text), "msg.created") == 1
    if known_after and not known_before:
        await books.contact(name="Acme", email="billing@acme.test")
    await books.choose((await books.subs())[0], other, "Acme Holdings Ltd")
    named = _left_out(1, written)
    assert named in await books.step("revalidate", text)
    page = await books.step("confirm", text)
    assert named in page and (_count(page, "msg.created"), _count(page, "msg.skipped")) == (0, 1)
    assert [s["contact_name"] for s in await books.subs()] == ["Acme Holdings Ltd"]
    # Another customer written in the file is still another subscription.
    page = await books.step("confirm", text + row.format("Zed"))
    assert (_count(page, "msg.created"), _count(page, "msg.skipped")) == (1, 1)
    assert [s["contact_name"] for s in await books.subs()] == ["Acme Holdings Ltd", "Zed"]


@pytest.mark.parametrize("field,old,new", [
    ("email", "ann@example.test", "accounts@example.test"),
    ("company_name", "Ann Trading", "Ann Trading Ltd"),
    ("name", "Ann", "Ann Example"),
])
@pytest.mark.parametrize("taken_over", [False, True])
async def test_a_file_imported_again_after_the_directory_was_corrected_adds_nothing(books, field, old, new, taken_over):
    """What the file calls a contact is what the directory called it when the row came in, also
    when another contact is called that now."""
    ann = await books.contact(name="Ann", email="ann@example.test", company_name="Ann Trading")
    row = "Support plan,sales,monthly,2026-01-01,{}\n"
    assert _count(await books.step("confirm", HEAD + row.format(old)), "msg.created") == 1
    await books.edit(ann, **{field: new})
    if taken_over:
        await books.contact(**{"name": "Bob", field: old})
    page = await books.step("confirm", HEAD + row.format(old.upper()))
    assert (_count(page, "msg.created"), _count(page, "msg.skipped")) == (0, 1)
    assert t("subscriptions_import.not_imported", n=1) in page
    # Another customer of the plan still comes in.
    page = await books.step("confirm", HEAD + row.format(old) + row.format("zed@example.test"))
    assert (_count(page, "msg.created"), _count(page, "msg.skipped")) == (1, 1)
    assert len(await books.subs()) == 2


async def test_a_row_without_a_contact_is_not_taken_for_a_customer_without_an_email(books):
    await books.contact(name="Ann")
    row = "Support plan,sales,monthly,2026-01-01,{}\n"
    await books.step("confirm", HEAD + row.format("Ann"))
    page = await books.step("confirm", HEAD + row.format(""))
    assert (_count(page, "msg.created"), _count(page, "msg.skipped")) == (1, 0)
    page = await books.step("confirm", HEAD + row.format("") + row.format("Ann"))
    assert (_count(page, "msg.created"), _count(page, "msg.skipped")) == (0, 2)


async def test_two_customers_whose_contacts_were_both_changed_stay_two(books):
    ids = {name: await books.contact(name=name) for name in ("Ann", "Bob", "Cy", "Dee")}
    row = "Support plan,sales,monthly,2026-01-01,{}\n"
    text = HEAD + row.format("Ann") + row.format("Bob")
    assert _count(await books.step("confirm", text), "msg.created") == 2
    for sub, name in zip(await books.subs(), ("Cy", "Dee")):
        await books.choose(sub, ids[name], name)
    assert _count(await books.step("confirm", text), "msg.skipped") == 2
    assert [s["contact_name"] for s in await books.subs()] == ["Cy", "Dee"]


async def test_a_row_that_cannot_be_told_from_a_changed_one_is_named_and_not_billed_twice(books):
    """When the history cannot be read, a changed contact and another customer look alike."""
    async def unread(token, params=None):
        raise api.APIError(500, "unavailable")
    for name in ("Ann", "Bob"):
        await books.contact(name=name)
    row = "Support plan,sales,monthly,2026-01-01,{}\n"
    await books.step("confirm", HEAD + row.format("Ann"))
    books.list_ledger = unread
    page = await books.step("confirm", HEAD + row.format("Bob"))
    named = _left_out(1, "Bob")
    assert named in page and _count(page, "msg.skipped") == 1
    assert [s["contact_name"] for s in await books.subs()] == ["Ann"]


async def test_each_repeated_row_is_named_by_its_number_customer_and_direction(books):
    row = "Support plan,{},monthly,2026-01-01,{}\n"
    text = HEAD + row.format("sales", "Ann") + row.format("sales", "Bob") + row.format("purchasing", "Bob")
    assert _count(await books.step("confirm", text), "msg.created") == 3
    said = [_left_out(1, "Ann"), _left_out(2, "Bob"), _left_out(3, "Bob", "purchasing")]
    for step, title in (("revalidate", "docs_import.left_out"), ("confirm", "subscriptions_import.not_imported")):
        page = await books.step(step, text)
        assert all(s in page for s in said) and t(title, n=3) in page, step


async def test_the_histories_of_one_plan_are_read_together(books):
    """Every customer of a plan is still told apart, and no more reads run at once than the app
    has connections to spare for them."""
    from ui.routes.subscriptions_import import _HISTORIES_AT_ONCE
    names = [f"Customer {n}" for n in range(_HISTORIES_AT_ONCE * 2 + 1)]
    row = "Support plan,sales,monthly,2026-01-01,{}\n"
    await books.step("confirm", HEAD + "".join(map(row.format, names)))
    read, running, most = books.list_ledger, 0, 0

    async def watched(token, params=None):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1
        return await read(token, params)

    books.list_ledger = watched
    page = await books.step("confirm", HEAD + "".join(map(row.format, [*names, "Zed"])))
    assert (_count(page, "msg.created"), _count(page, "msg.skipped")) == (1, len(names))
    assert most == _HISTORIES_AT_ONCE


async def test_a_repeated_subscription_is_named_and_comes_in_under_another_name(books):
    """Repeated in the file, or a corrected row of one already in: named on the review and the
    result, counted as skipped, and in once under another name."""
    await books.contact(name="Ann")
    row = "{},sales,{},2026-01-01,Ann\n"
    named = _left_out(2, "Ann")
    text = HEAD + row.format("Support plan", "monthly") + row.format("Support plan", "annually")
    assert named in await books.step("revalidate", text)
    page = await books.step("confirm", text)
    assert named in page and (_count(page, "msg.created"), _count(page, "msg.skipped")) == (1, 1)
    page = await books.step("confirm", HEAD + row.format("Support plan", "quarterly"))
    assert _left_out(1, "Ann") in page and "Try again" not in page and _count(page, "msg.skipped") == 1
    page = await books.step("confirm", HEAD + row.format("Support plan yearly", "annually"))
    assert _count(page, "msg.created") == 1
    assert [(s["name"], s["frequency"]) for s in await books.subs()] == [
        ("Support plan", "monthly"), ("Support plan yearly", "annually")]


async def test_a_corrected_row_is_named_when_the_subscriptions_cannot_be_read(books, monkeypatch):
    async def unread(token):
        return []
    row = "Support plan,sales,{},2026-01-01,Ann\n"
    await books.step("confirm", HEAD + row.format("monthly"))
    monkeypatch.setattr("ui.routes.subscriptions_import._agreements", unread)
    page = await books.step("confirm", HEAD + row.format("annually"))
    assert _count(page, "msg.skipped") == 1 and "Try again" not in page and _left_out(1, "Ann") in page
    assert t("subscriptions_import.not_imported", n=1) in page
    assert [s["frequency"] for s in await books.subs()] == ["monthly"]


async def test_the_headings_people_use_are_suggested():
    from ui.routes.subscriptions_import import _SUB_IMPORT_ALIASES, _SUB_IMPORT_SPEC
    form = to_xml(column_mapping_form(
        csv_cols=["Name", "Customer", "Direction", "Billing cycle", "Start date"], target_cols=_SUB_IMPORT_SPEC.cols,
        csv_ref="x", sample_rows=[], confirm_action="/x", back_href="/", aliases=_SUB_IMPORT_ALIASES))
    for target in ("contact_id", "doc_type", "frequency", "start_date"):
        assert re.search(rf'<input[^>]*value="{target}"', form), target


async def test_a_file_with_very_many_unknown_words_asks_no_more_than_a_form_can_carry(books):
    """A wrong column mapped to the frequency: the page still opens and its form can be sent; the
    rows past the last question are named as left out, never refused with the whole form."""
    text = HEAD + "".join(f"Plan {n},sales,word{n},2026-07-01,\n" for n in range(1200))
    page = await books.step("revalidate", text)
    assert page.count('name="frequency_written"') == MAX_QUESTIONS
    assert "Plan 1199" in page or t("subscriptions_import.left_out_frequency", name="Plan 0") in page
