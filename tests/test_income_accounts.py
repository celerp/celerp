# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Item and category income accounts, and the revenue lines a sale posts from them.

Initial conditions per test: a fresh company with the seeded chart (4000 Revenue is a
header, 4100 Sales Revenue, 4200 Service Revenue and 4300 Other Income are revenue
accounts, 1120 is the receivable). Items are service items made through POST /items;
invoices and credit notes are made and finalized through /docs. An item's own income
account wins over its category's; an item with neither sells on the sales revenue
account, as every sale did before. A credit note line linked to an invoice line reverses
the account that invoice line posted, read from the invoice's entry, never from the
item as it is now.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from income_books import _account, _category, _draft, _issued, _item, _line, _set_category_account
from test_credit_note_settlement_owned import _post
from test_set_aside_older_paths import _net

pytestmark = pytest.mark.asyncio


async def _patch_item(client, auth, item: str, **changes):
    return await client.patch(f"/items/{item}", headers=auth["headers"], json={
        "fields_changed": {k: {"new": v} for k, v in changes.items()}})


async def _line_ids(client, auth, doc: str) -> list[str]:
    r = await client.get(f"/docs/{doc}", headers=auth["headers"])
    assert r.status_code == 200, r.text
    return [li["line_id"] for li in r.json()["line_items"]]


async def _revenue(session, auth) -> dict[str, float]:
    """Credit less debit on each revenue account over every posted entry."""
    return {code: -await _net(session, auth, code, prefix="je:") for code in ("4100", "4200", "4300", "4250")}


async def _finalize_entry(session, auth, doc: str, part: str = "fin") -> dict:
    session.expire_all()
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": f"je:auto:{doc}:{part}"})
    assert row is not None and row.state.get("status") == "posted"
    return row.state


async def test_income_account_validated_on_item_and_category_save(client, session, auth):
    await _account(client, auth, "1190", account_type="asset", parent=None)
    refused = {"9999": "not in the chart", "1190": "revenue", "4000": "header"}

    for code, why in refused.items():
        r = await client.post("/items", headers=auth["headers"], json={
            "name": "Workshop", "sell_by": "piece", "inventory_type": "service", "income_account": code})
        assert r.status_code == 422, (code, r.text)
        assert code in r.text and why in r.text.lower(), r.text
    item = await _item(client, auth, "Workshop", income_account="4200")
    session.expire_all()
    assert (await session.get(Projection, {"company_id": auth["company_id"], "entity_id": item})).state["income_account"] == "4200"

    for code in refused:
        r = await _patch_item(client, auth, item, income_account=code)
        assert r.status_code == 422, (code, r.text)
        assert code in r.text
    assert (await _patch_item(client, auth, item, income_account="4300")).status_code == 200
    assert (await _patch_item(client, auth, item, income_account="")).status_code == 200
    session.expire_all()
    assert "income_account" not in (await session.get(
        Projection, {"company_id": auth["company_id"], "entity_id": item})).state

    key = await _category(client, auth, "Workshops")
    for code in refused:
        r = await _set_category_account(client, auth, key, code)
        assert r.status_code == 422, (code, r.text)
        assert code in r.text
    assert (await _set_category_account(client, auth, "no_such_category", "4200")).status_code == 404
    for _ in range(2):  # set-to-state: a repeat is a no-op
        r = await _set_category_account(client, auth, key, "4200")
        assert r.status_code == 200, r.text
    schemas = (await client.get("/companies/me/category-income-accounts", headers=auth["headers"])).json()
    assert schemas == {key: "4200"}
    assert (await _set_category_account(client, auth, key, None)).status_code == 200
    assert (await client.get("/companies/me/category-income-accounts", headers=auth["headers"])).json() == {}


async def test_finalize_refuses_missing_or_non_revenue_income_account(client, session, auth):
    await _account(client, auth, "4250")
    await _account(client, auth, "4260")
    key = await _category(client, auth, "Workshops")
    own = await _item(client, auth, "Strategy day", income_account="4250")
    by_category = await _item(client, auth, "Coaching hour", category=key)
    assert (await _set_category_account(client, auth, key, "4260")).status_code == 200

    # Both accounts change after the items were saved: one stops being revenue, one is archived.
    r = await client.patch("/accounting/accounts/4250", headers=auth["headers"], json={"account_type": "expense"})
    assert r.status_code == 200, r.text
    r = await client.patch("/accounting/accounts/4260", headers=auth["headers"], json={"is_active": False})
    assert r.status_code == 200, r.text

    for item, name, code in ((own, "Strategy day", "4250"), (by_category, "Coaching hour", "4260")):
        doc = await _draft(client, auth, "invoice", [_line(item, name, 100.0)])
        before = await _revenue(session, auth)
        r = await _post(client, auth, f"/docs/{doc}/finalize")
        assert r.status_code == 422, r.text
        assert name in r.text and code in r.text, r.text
        assert await _revenue(session, auth) == before
        session.expire_all()
        state = (await session.get(Projection, {"company_id": auth["company_id"], "entity_id": doc})).state
        assert state["status"] == "draft"


async def test_account_delete_refused_while_items_reference_it(client, session, auth):
    from celerp_accounting.chart_rules import remove_account
    from fastapi import HTTPException

    await _account(client, auth, "4250")
    key = await _category(client, auth, "Workshops")
    await _item(client, auth, "Strategy day", income_account="4250")
    assert (await _set_category_account(client, auth, key, "4250")).status_code == 200

    with pytest.raises(HTTPException) as refused:
        await remove_account(session, auth["company_id"], "4250")
    assert refused.value.status_code == 409
    assert "Strategy day" in str(refused.value.detail) and "Workshops" in str(refused.value.detail)

    await session.rollback()
    await _account(client, auth, "4270")
    await remove_account(session, auth["company_id"], "4270")


async def _mixed_invoice(client, auth) -> tuple[str, str, str, list[str]]:
    """An invoice selling a 4200 item for 100.00, a 4300 item for 33.33 and a line with no item for 16.67."""
    a = await _item(client, auth, "Workshop", income_account="4200")
    b = await _item(client, auth, "Room hire", income_account="4300")
    doc = await _issued(client, auth, "invoice", [_line(a, "Workshop", 100.0), _line(b, "Room hire", 33.33),
                                                   _line(None, "Notes", 16.67)])
    return doc, a, b, await _line_ids(client, auth, doc)


async def test_mixed_income_accounts_split_exact(client, session, auth):
    doc, _, _, line_ids = await _mixed_invoice(client, auth)
    assert await _revenue(session, auth) == {"4100": 16.67, "4200": 100.0, "4300": 33.33, "4250": 0.0}
    entry = await _finalize_entry(session, auth, doc)
    credits = [e for e in entry["entries"] if e["account"] in ("4100", "4200", "4300")]
    assert len(credits) == 3 and round(sum(e["credit"] for e in credits), 2) == 150.0
    session.expire_all()
    created = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == f"je:auto:{doc}:fin",
        LedgerEntry.event_type == "acc.journal_entry.created"))).scalars().one()
    allocations = created.metadata_["line_allocations"]
    assert {a["line_id"]: a["account"] for a in allocations.values()} == dict(zip(line_ids, ("4200", "4300", "4100")))


@pytest.mark.parametrize("fields, taxed, expected", [
    # Prices holding their tax: 120 is 100 and 20% tax, 100 is zero-rated.
    ({}, {"taxes": [{"code": "S20", "rate": 20}]}, 100.0),
    ({}, {"tax_rate": 20}, 100.0),
    # 10% off: 108 is 90 and 18 of tax, 90 is zero-rated.
    ({"discount": 10, "discount_type": "percentage"}, {"taxes": [{"code": "S20", "rate": 20}]}, 90.0),
])
async def test_prices_holding_tax_split_by_each_lines_own_tax(client, session, auth, fields, taxed, expected):
    a = await _item(client, auth, "Workshop", income_account="4200")
    b = await _item(client, auth, "Room hire", income_account="4300")
    lines = [_line(a, "Workshop", 120.0, **taxed), _line(b, "Room hire", 100.0)]
    await _issued(client, auth, "invoice", lines, prices_include_tax=True, **fields)
    assert await _revenue(session, auth) == {"4100": 0.0, "4200": expected, "4300": expected, "4250": 0.0}

    for code in ("6120", "6130"):
        await _account(client, auth, code, account_type="expense", parent=None)
    bill = await _issued(client, auth, "bill", [{**line, "item_id": None, "account_code": code}
                                                for line, code in zip(lines, ("6120", "6130"))],
                         prices_include_tax=True, **fields)
    entry = await _finalize_entry(session, auth, bill, "bill")
    assert {e["account"]: e["debit"] for e in entry["entries"] if e["account"] in ("6120", "6130")} == {
        "6120": expected, "6130": expected}


async def test_credit_note_linked_line_reverses_posted_account(client, session, auth):
    doc, _, b, line_ids = await _mixed_invoice(client, auth)
    await _issued(client, auth, "credit_note", [_line(b, "Room hire", 33.33, source_line_id=line_ids[1])],
                  original_doc_id=doc)
    assert await _revenue(session, auth) == {"4100": 16.67, "4200": 100.0, "4300": 0.0, "4250": 0.0}


async def test_credit_note_unlinked_keeps_pro_rata(client, session, auth):
    doc, _, _, _ = await _mixed_invoice(client, auth)
    await _issued(client, auth, "credit_note", [_line(None, "Goodwill", 30.0)], original_doc_id=doc)
    # 30.00 over 100.00 : 33.33 : 16.67 of 150.00 = 20.00 : 6.67 : 3.33
    assert await _revenue(session, auth) == {"4100": 13.34, "4200": 80.0, "4300": 26.66, "4250": 0.0}


async def test_credit_note_crediting_no_invoice_takes_each_line_back_on_its_income_account(client, session, auth):
    """A credit note with no invoice to follow takes each line back on the account an invoice
    line of the same item credits, so a credited item's income account goes back down instead
    of sales revenue going negative."""
    doc, a, b, _ = await _mixed_invoice(client, auth)
    await _issued(client, auth, "credit_note", [_line(a, "Workshop", 40.0), _line(b, "Room hire", 13.33),
                                                _line(None, "Notes", 6.67)])
    assert await _revenue(session, auth) == {"4100": 10.0, "4200": 60.0, "4300": 20.0, "4250": 0.0}


async def test_reversal_reads_posted_not_current_setting(client, session, auth):
    doc, a, _, line_ids = await _mixed_invoice(client, auth)
    assert (await _patch_item(client, auth, a, income_account="4300")).status_code == 200
    await _issued(client, auth, "credit_note", [_line(a, "Workshop", 40.0, source_line_id=line_ids[0])],
                  original_doc_id=doc)
    assert await _revenue(session, auth) == {"4100": 16.67, "4200": 60.0, "4300": 33.33, "4250": 0.0}


_CHART = {"items": [
    {"code": "4000", "name": "Revenue", "account_type": "revenue", "is_active": True, "parent_code": None},
    {"code": "4100", "name": "Sales Revenue", "account_type": "revenue", "is_active": True, "parent_code": "4000"},
    {"code": "4300", "name": "Other Income", "account_type": "revenue", "is_active": True, "parent_code": "4000"},
    {"code": "4900", "name": "Old Income", "account_type": "revenue", "is_active": False, "parent_code": "4000"},
    {"code": "1120", "name": "Accounts Receivable", "account_type": "asset", "is_active": True, "parent_code": None},
]}
_ACCOUNTING = {"name": "Test Corp", "settings": {"modules": ["celerp-accounting"]}}


@pytest.fixture
async def ui_client():
    from httpx import ASGITransport, AsyncClient

    from test_helpers import make_test_token
    from ui.app import app as ui_app

    async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui", follow_redirects=False) as c:
        c.cookies.update({"celerp_token": make_test_token(role="owner")})
        yield c


def _ui_api(*, item: dict | None = None, mapping: dict | None = None, **more):
    """Patches for the API calls the income account cell makes."""
    from contextlib import ExitStack
    from unittest.mock import AsyncMock, patch

    calls = {"get_chart": _CHART, "get_category_income_accounts": mapping or {}, "get_company": _ACCOUNTING,
             "get_item": item or {}}
    stack = ExitStack()
    for name, value in calls.items():
        stack.enter_context(patch(f"ui.api_client.{name}", new=AsyncMock(return_value=value)))
    for name, mock in more.items():
        stack.enter_context(patch(f"ui.api_client.{name}", new=mock))
    return stack


async def test_income_account_cell_shows_own_inherited_or_none(ui_client):
    url = "/settings/accounting/income-account/display"
    with _ui_api(item={"category": "Gems"}, mapping={"Gems": "4300"}):
        inherited = (await ui_client.get(url, params={"kind": "item", "key": "it-1"})).text
    assert "4300 Other Income, from its category" in inherited
    assert 'hx-get="/settings/accounting/income-account/edit?kind=item&amp;key=it-1"' in inherited

    with _ui_api(item={"category": "Gems", "income_account": "4100"}, mapping={"Gems": "4300"}):
        own = (await ui_client.get(url, params={"kind": "item", "key": "it-1"})).text
    assert "4100 Sales Revenue" in own and "from its category" not in own

    with _ui_api():
        none = (await ui_client.get(url, params={"kind": "category", "key": "Gems"})).text
    assert ">--<" in none

    with _ui_api():
        assert (await ui_client.get(url, params={"kind": "invoice", "key": "x"})).status_code == 404
        assert (await ui_client.get("/settings/accounting/income-account/edit",
                                    params={"kind": "invoice", "key": "x"})).status_code == 404


async def test_income_account_picker_offers_only_usable_revenue_accounts(ui_client):
    with _ui_api(mapping={"Gems": "4300"}):
        r = await ui_client.get("/settings/accounting/income-account/edit", params={"kind": "category", "key": "Gems"})
    body = r.text
    assert "combobox" in body and "celerpCellKey" in body
    assert 'hx-patch="/settings/accounting/income-account?kind=category&amp;key=Gems"' in body
    assert "4100 Sales Revenue" in body and "4300 Other Income" in body
    assert "4000 Revenue" not in body and "4900" not in body and "1120" not in body


async def test_income_account_save_shows_cell_or_keeps_picker_with_reason(ui_client):
    from unittest.mock import AsyncMock

    from ui.api_client import APIError

    put = AsyncMock(return_value={})
    with _ui_api(mapping={"Gems": "4100"}, set_category_income_account=put):
        r = await ui_client.patch("/settings/accounting/income-account", params={"kind": "category", "key": "Gems"},
                                  data={"value": "4100"})
    assert put.await_args.args[1:] == ("Gems", "4100")
    assert "4100 Sales Revenue" in r.text and "combobox" not in r.text and "hx-redirect" not in r.headers

    cleared = AsyncMock(return_value={})
    with _ui_api(set_category_income_account=cleared):
        await ui_client.patch("/settings/accounting/income-account", params={"kind": "category", "key": "Gems"},
                              data={"value": ""})
    assert cleared.await_args.args[1:] == ("Gems", None)

    refused = AsyncMock(side_effect=APIError(422, "Account 1120 is not a revenue account."))
    with _ui_api(item={"category": None}, patch_item=refused):
        r = await ui_client.patch("/settings/accounting/income-account", params={"kind": "item", "key": "it-1"},
                                  data={"value": "1120"})
    assert refused.await_args.args[1:] == ("it-1", {"income_account": "1120"})
    assert r.status_code == 200
    assert "Account 1120 is not a revenue account." in r.text and "combobox" in r.text and "cell--error" in r.text


# ── One revenue budget for every note on an invoice (owner F2) ──────────────────────────────

async def _two_accounts(client, auth, fund_a: str | None = None) -> tuple[str, list[str], str, str]:
    a = await _item(client, auth, "Workshop", income_account="4200")
    b = await _item(client, auth, "Room hire", income_account="4300")
    doc = await _issued(client, auth, "invoice", [_line(a, "Workshop", 100.0, **({"fund_id": fund_a} if fund_a else {})),
                                                  _line(b, "Room hire", 100.0)])
    return doc, await _line_ids(client, auth, doc), a, b


async def _void(client, auth, doc: str, action: str) -> None:
    r = await _post(client, auth, f"/docs/{doc}/{action}")
    assert r.status_code == 200, r.text


async def test_f2_an_unlinked_credit_after_a_linked_one_takes_only_what_is_left(client, session, auth):
    """Owner F2: A 100, B 100; a note linked to A's line takes A back, and a later unlinked 100
    takes B back, never A again: both accounts end at 0.00."""
    doc, ids, a, _ = await _two_accounts(client, auth)
    await _issued(client, auth, "credit_note", [_line(a, "Workshop", 100.0, source_line_id=ids[0])], original_doc_id=doc)
    unlinked = await _issued(client, auth, "credit_note", [_line(None, "Goodwill", 100.0)], original_doc_id=doc)
    revenue = await _revenue(session, auth)
    assert (revenue["4200"], revenue["4300"]) == (0.0, 0.0), revenue
    # Void and restore of the unlinked note puts B back and takes it again, A untouched.
    await _void(client, auth, unlinked, "void")
    revenue = await _revenue(session, auth)
    assert (revenue["4200"], revenue["4300"]) == (0.0, 100.0), revenue
    await _void(client, auth, unlinked, "unvoid")
    revenue = await _revenue(session, auth)
    assert (revenue["4200"], revenue["4300"]) == (0.0, 0.0), revenue


async def test_f2_linked_and_unlinked_lines_of_one_note_share_the_budget(client, session, auth):
    """A note that links 60 to A's line and credits 140 unlinked takes A and B back exactly."""
    doc, ids, a, _ = await _two_accounts(client, auth)
    await _issued(client, auth, "credit_note", [_line(a, "Workshop", 60.0, source_line_id=ids[0]),
                                                _line(None, "Goodwill", 140.0)], original_doc_id=doc)
    revenue = await _revenue(session, auth)
    assert (revenue["4200"], revenue["4300"]) == (0.0, 0.0), revenue


async def test_f2_mixed_notes_with_void_and_restore_settle_each_account(client, session, auth):
    """Unlinked 100 (50 / 50), then A's line linked for its last 50, then unlinked 50 takes B's
    50; voiding and restoring the linked note and the last note in turn never moves revenue
    off the account it belongs to."""
    doc, ids, a, _ = await _two_accounts(client, auth)
    await _issued(client, auth, "credit_note", [_line(None, "Goodwill", 100.0)], original_doc_id=doc)
    await _issued(client, auth, "credit_note", [_line(a, "Workshop", 50.0, source_line_id=ids[0])], original_doc_id=doc)
    last = await _issued(client, auth, "credit_note", [_line(None, "Goodwill", 50.0)], original_doc_id=doc)
    revenue = await _revenue(session, auth)
    assert (revenue["4200"], revenue["4300"]) == (0.0, 0.0), revenue
    await _void(client, auth, last, "void")
    await _void(client, auth, last, "unvoid")
    revenue = await _revenue(session, auth)
    assert (revenue["4200"], revenue["4300"]) == (0.0, 0.0), revenue


async def test_a_linked_note_after_an_unlinked_one_never_takes_its_account_past_its_revenue(client, session, auth):
    """A 100, B 100; unlinked 100 takes 50 / 50, then a note linked to A's line for 100 finds A
    with 50 left: it takes that and B's 50, so both accounts end at 0.00 and A never goes below."""
    doc, ids, a, _ = await _two_accounts(client, auth)
    await _issued(client, auth, "credit_note", [_line(None, "Goodwill", 100.0)], original_doc_id=doc)
    revenue = await _revenue(session, auth)
    assert (revenue["4200"], revenue["4300"]) == (50.0, 50.0), revenue
    await _issued(client, auth, "credit_note", [_line(a, "Workshop", 100.0, source_line_id=ids[0])], original_doc_id=doc)
    revenue = await _revenue(session, auth)
    assert (revenue["4200"], revenue["4300"]) == (0.0, 0.0), revenue


async def test_a_linked_and_an_unlinked_note_leave_the_same_revenue_in_either_order(client, session, auth):
    """A 100, B 100; a note linked to A's line for 50 and an unlinked note of 50 (25 / 25 by the
    invoice's proportions) leave A 25 and B 75 whichever is issued first."""
    for linked_first in (True, False):
        before = await _revenue(session, auth)
        doc, ids, a, _ = await _two_accounts(client, auth)
        notes = [[_line(a, "Workshop", 50.0, source_line_id=ids[0])], [_line(None, "Goodwill", 50.0)]]
        for lines in notes if linked_first else notes[::-1]:
            await _issued(client, auth, "credit_note", lines, original_doc_id=doc)
        revenue = await _revenue(session, auth)
        left = {code: round(revenue[code] - before[code], 2) for code in ("4200", "4300")}
        assert left == {"4200": 25.0, "4300": 75.0}, (linked_first, left)


async def test_a_note_linked_to_a_restored_invoice_line_goes_back_on_that_line_s_account(client, session, auth):
    """A 100, B 100; the invoice voided and restored keeps its line allocations on the restored
    entry, so a note linked to B's line for 50 still takes it back from B alone."""
    doc, ids, _, b = await _two_accounts(client, auth)
    await _void(client, auth, doc, "void")
    await _void(client, auth, doc, "unvoid")
    before = await _revenue(session, auth)
    await _issued(client, auth, "credit_note", [_line(b, "Room hire", 50.0, source_line_id=ids[1])], original_doc_id=doc)
    after = await _revenue(session, auth)
    assert {code: round(after[code] - before[code], 2) for code in ("4200", "4300")} == {"4200": 0.0, "4300": -50.0}


async def _entry_metadata(session, auth, je_id: str) -> dict:
    session.expire_all()
    row = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == je_id,
        LedgerEntry.event_type == "acc.journal_entry.created"))).scalars().one()
    return row.metadata_ or {}


async def test_a_note_voided_and_restored_keeps_its_place_in_the_budget(client, session, auth):
    """A 1.00, B 1.00; an unlinked 0.01 takes A's cent. Voided and restored, the copy carries
    the note's record of what it credited and linked, so the next unlinked 0.01 takes B's cent
    as one note of 0.02 would, rather than reading the restored note as linked to A."""
    a = await _item(client, auth, "Workshop", income_account="4200")
    b = await _item(client, auth, "Room hire", income_account="4300")
    before = await _revenue(session, auth)
    doc = await _issued(client, auth, "invoice", [_line(a, "Workshop", 1.0), _line(b, "Room hire", 1.0)])
    first = await _issued(client, auth, "credit_note", [_line(None, "Goodwill", 0.01)], original_doc_id=doc)
    posted = await _entry_metadata(session, auth, f"je:auto:{first}:fin")
    await _void(client, auth, first, "void")
    await _void(client, auth, first, "unvoid")
    restored = await _entry_metadata(session, auth, f"je:auto:{first}:fin:unvoid:1")
    assert {k: restored.get(k) for k in ("revenue_spread", "revenue_linked")} == \
        {k: posted.get(k) for k in ("revenue_spread", "revenue_linked")}, restored
    await _issued(client, auth, "credit_note", [_line(None, "Goodwill", 0.01)], original_doc_id=doc)
    revenue = await _revenue(session, auth)
    left = {code: round(revenue[code] - before[code], 2) for code in ("4200", "4300")}
    assert left == {"4200": 0.99, "4300": 0.99}, left


async def test_voiding_an_earlier_note_leaves_a_later_one_as_it_was_posted(client, session, auth):
    """A 100, B 100; unlinked 100 (50 / 50), then a note linked to A's line for 100 finds A with
    50 left and takes A 50 / B 50. Voiding the first note takes back exactly its own lines: the
    linked note stays as posted (A 50 / B 50), never rewritten, though on its own it would have
    taken A's 100. Restoring the first puts every account back at 0.00."""
    before = await _revenue(session, auth)
    doc, ids, a, _ = await _two_accounts(client, auth)
    first = await _issued(client, auth, "credit_note", [_line(None, "Goodwill", 100.0)], original_doc_id=doc)
    await _issued(client, auth, "credit_note", [_line(a, "Workshop", 100.0, source_line_id=ids[0])], original_doc_id=doc)

    async def left() -> dict:
        revenue = await _revenue(session, auth)
        return {code: round(revenue[code] - before[code], 2) for code in ("4200", "4300")}

    assert await left() == {"4200": 0.0, "4300": 0.0}
    await _void(client, auth, first, "void")
    assert await left() == {"4200": 50.0, "4300": 50.0}
    await _void(client, auth, first, "unvoid")
    assert await left() == {"4200": 0.0, "4300": 0.0}


async def test_a_note_reverted_to_draft_and_issued_again_lands_where_it_was(client, session, auth):
    """A 100, B 100; unlinked 50 then a note linked to A's line for 50 leave A 25 / B 75. The
    first note back to draft returns its 25 / 25; issued again it takes them back."""
    before = await _revenue(session, auth)
    doc, ids, a, _ = await _two_accounts(client, auth)
    first = await _issued(client, auth, "credit_note", [_line(None, "Goodwill", 50.0)], original_doc_id=doc)
    await _issued(client, auth, "credit_note", [_line(a, "Workshop", 50.0, source_line_id=ids[0])], original_doc_id=doc)

    async def left() -> dict:
        revenue = await _revenue(session, auth)
        return {code: round(revenue[code] - before[code], 2) for code in ("4200", "4300")}

    assert await left() == {"4200": 25.0, "4300": 75.0}
    await _void(client, auth, first, "revert-to-draft")
    assert await left() == {"4200": 50.0, "4300": 100.0}
    await _void(client, auth, first, "finalize")
    assert await left() == {"4200": 25.0, "4300": 75.0}


@pytest.mark.parametrize("funds", [False, True])
async def test_owner_lifecycle_void_restore_revert_and_reissue_keep_every_account_within_its_revenue(
        client, session, auth, funds):
    """A 100, B 100. Every note posts what its account is short of the one-note target of the
    notes standing after it (links first, the rest by the invoice's proportions within the room
    left), never a negative credit, and posted entries are never rewritten:
    linked A 100 -> A 100 / B 0; unlinked 50 -> B 50; the linked note voided -> A 0 / B 50;
    unlinked 10: the target A 30 / B 30 cannot be reached without taking B's 50 back, so the 10
    goes to A, short of its 30 (A 10 / B 50); the linked note restored joins the budget as
    standing now (A 100 / B 60 is the target, A has 90 of room): A 90 / B 10, never A past its
    100; the 10 back to draft returns its own A 10 (A 90 / B 60); a posted note cannot be
    deleted; a new unlinked 10 tops A up to 100; the 50 back to draft and issued again returns
    and retakes B's 50. With funds on (A in the restricted Library fund, B in none) every step
    lands A's figure on (4200, Library) and B's on (4300, none), and each fund's receivable carries
    exactly its own revenue."""
    names: dict = {None: "none"}
    if funds:
        from test_fund_movements import _setup
        names[(await _setup(client, auth))["R"]] = "Library"
    library = next((fid for fid, name in names.items() if name == "Library"), None)
    doc, ids, a, _ = await _two_accounts(client, auth, library)
    before = await _revenue(session, auth)
    booked = await _books_cells(session, auth, names)

    async def credited() -> tuple[float, float]:
        revenue = await _revenue(session, auth)
        taken = tuple(round(before[code] - revenue[code], 2) for code in ("4200", "4300"))
        if funds:
            now = await _books_cells(session, auth, names)
            cells = {cell: round(now.get(cell, 0) - booked.get(cell, 0), 2) for cell in {*now, *booked}}
            want = {("4200", "Library"): taken[0], ("4300", "none"): taken[1],
                    ("1120", "Library"): -taken[0], ("1120", "none"): -taken[1]}
            assert {c: v for c, v in cells.items() if v} == {c: v for c, v in want.items() if v}, (taken, cells)
        return taken

    linked = await _issued(client, auth, "credit_note", [_line(a, "Workshop", 100.0, source_line_id=ids[0])],
                           original_doc_id=doc)
    assert await credited() == (100.0, 0.0)
    fifty = await _issued(client, auth, "credit_note", [_line(None, "Goodwill", 50.0)], original_doc_id=doc)
    assert await credited() == (100.0, 50.0)
    await _void(client, auth, linked, "void")
    assert await credited() == (0.0, 50.0)
    ten = await _issued(client, auth, "credit_note", [_line(None, "Goodwill", 10.0)], original_doc_id=doc)
    assert await credited() == (10.0, 50.0)
    await _void(client, auth, linked, "unvoid")
    assert await credited() == (100.0, 60.0)
    await _void(client, auth, ten, "revert-to-draft")
    assert await credited() == (90.0, 60.0)
    r = await client.delete(f"/docs/{ten}", headers=auth["headers"])
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "documents.err_delete_posted", r.text
    await _issued(client, auth, "credit_note", [_line(None, "Goodwill", 10.0)], original_doc_id=doc)
    assert await credited() == (100.0, 60.0)
    await _void(client, auth, fifty, "revert-to-draft")
    assert await credited() == (100.0, 10.0)
    await _void(client, auth, fifty, "finalize")
    assert await credited() == (100.0, 60.0)


async def test_f2_a_historical_note_without_a_recorded_spread_counts_by_its_entry(client, session, auth):
    """A note posted before notes recorded their spread and linked parts (its entry carries
    neither) is read from the revenue its standing entry moved per account, which stays there."""
    from sqlalchemy import update
    doc, ids, a, _ = await _two_accounts(client, auth)
    old = await _issued(client, auth, "credit_note", [_line(a, "Workshop", 100.0, source_line_id=ids[0])],
                        original_doc_id=doc)
    rows = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == f"je:auto:{old}:fin",
        LedgerEntry.event_type == "acc.journal_entry.created"))).scalars().all()
    for row in rows:
        await session.execute(update(LedgerEntry).where(LedgerEntry.id == row.id).values(
            metadata_={k: v for k, v in (row.metadata_ or {}).items() if k not in ("revenue_spread", "revenue_linked")}))
    await session.commit()
    await _issued(client, auth, "credit_note", [_line(None, "Goodwill", 100.0)], original_doc_id=doc)
    revenue = await _revenue(session, auth)
    assert (revenue["4200"], revenue["4300"]) == (0.0, 0.0), revenue


async def _gifts_credited(session, auth, notes: list[str]) -> float:
    """What the notes' entries took back from sales revenue as gifts (lines stamped gift)."""
    total = 0.0
    for note in notes:
        entries = (await _finalize_entry(session, auth, note)).get("entries") or []
        total += sum(e.get("debit") or 0.0 for e in entries if e.get("account") == "4100" and e.get("gift"))
    return round(total, 2)


async def test_unlinked_notes_take_gifts_back_the_same_in_pieces_or_whole(client, session, auth):
    """A gift 0.01 and a sale 0.02 both on sales revenue; three unlinked notes of 0.01 take the
    gift back as one note of 0.03 does: 0.01 of gifts in all, wherever the cents land."""
    from income_books import _books
    items = await _books(client, auth, gift_mapped=False)
    plain = await _item(client, auth, "Workshop")
    taken = []
    for pieces in ([0.03], [0.01, 0.01, 0.01]):
        doc = await _issued(client, auth, "invoice", [_line(items["gift"], "Gift", 0.01), _line(plain, "Workshop", 0.02)])
        notes = [await _issued(client, auth, "credit_note", [_line(None, "Goodwill", p)], original_doc_id=doc)
                 for p in pieces]
        taken.append(await _gifts_credited(session, auth, notes))
    assert taken == [0.01, 0.01], taken



_GIFT_ORDERS = [
    ("plain 100", "gift-linked 100"), ("plain 100", "plain-linked 100"),
    ("gift-linked 100", "plain 100"), ("plain-linked 100", "plain 100"),
    ("plain 50", "gift-linked 100", "plain 50"), ("plain-linked 50", "plain 100", "gift-linked 50"),
    ("plain 0.01", "gift-linked 99.99", "plain 99.99 + plain-linked 0.01")]


@pytest.mark.parametrize("shape,notes", [
    *((shape, notes) for shape in ("shared", "alone", "restricted") for notes in _GIFT_ORDERS),
    *(("restricted", notes) for notes in (("gift-linked 60", "plain 100", "Library 40"),
                                          ("Library 30", "plain-linked 70 + gift-linked 30", "plain 70"),
                                          ("plain 0.01", "gift-linked 99.99", "plain 99.99 + Library 0.01")))])
async def test_linked_and_unlinked_notes_take_back_exactly_the_gifts_the_invoice_booked(
        client, session, auth, shape, notes):
    """An invoice books a gift 100 and a sale 100: both on sales revenue ('shared'), the sale on its own
    account so the gift is alone on its account ('alone'), or the gift in the restricted Library fund
    so it is alone in its cell ('restricted'). Credit notes of 200 in all, unlinked ('plain', or with
    the Library fund chosen) or linked to the gift or the sale line, in any order or grouping: after
    each note every (account, fund, gift) cell stays within what the invoice booked there, and once
    the revenue is all credited each cell, the gifts and each fund's receivable included, is back at
    exactly what it booked."""
    from income_books import _books
    from test_fund_movements import _setup
    f = await _setup(client, auth)
    names = {f["R"]: "Library", None: "none"}
    items = await _books(client, auth, gift_mapped=False)
    plain = await _item(client, auth, "Workshop", **({"income_account": "4200"} if shape == "alone" else {}))
    gift_fund = {"fund_id": f["R"]} if shape == "restricted" else {}
    doc = await _issued(client, auth, "invoice", [_line(items["gift"], "Gift", 100.0, **gift_fund),
                                                  _line(plain, "Workshop", 100.0)])
    gift_line, plain_line = await _line_ids(client, auth, doc)
    booked = {cell: -amount for cell, amount in _cells(
        (await _finalize_entry(session, auth, doc))["entries"], {}, names, gifts=True).items()}

    def line(spec: str) -> dict:
        kind, amount = spec.split()
        if kind == "gift-linked":
            return _line(items["gift"], "Gift", float(amount), source_line_id=gift_line)
        if kind == "plain-linked":
            return _line(plain, "Workshop", float(amount), source_line_id=plain_line)
        return _line(None, "Goodwill", float(amount), **({"fund_id": f["R"]} if kind == "Library" else {}))

    total: dict = {}
    for spec in notes:
        note = await _issued(client, auth, "credit_note", [line(s) for s in spec.split(" + ")], original_doc_id=doc)
        _cells((await _finalize_entry(session, auth, note))["entries"], total, names, gifts=True)
        for cell, amount in total.items():
            if cell[0] != "1120":
                assert cell in booked and 0 <= amount <= booked[cell], (spec, cell, total, booked)
    assert total == booked, (notes, total, booked)


def _cells(entries: list[dict], into: dict, names: dict, *, gifts: bool = False) -> dict:
    """Debit less credit per (revenue account, fund) and per receivable fund, added into ``into``;
    with ``gifts`` per (account, fund, gift) over every revenue account."""
    for e in entries:
        if e["account"] in ("4200", "4300", "1120") or (gifts and e["account"].startswith("4")):
            cell = (e["account"], names.get(e.get("fund_id"), e.get("fund_id")), *((bool(e.get("gift")),) if gifts else ()))
            into[cell] = round(into.get(cell, 0) + (e.get("debit") or 0) - (e.get("credit") or 0), 2)
    return {cell: amount for cell, amount in into.items() if amount}


async def _books_cells(session, auth, names: dict) -> dict:
    """``_cells`` over every posted entry: the books per (revenue account, fund) and receivable fund."""
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
        Projection.entity_id.like("je:%")))).scalars().all()
    return _cells([e for p in rows if (p.state or {}).get("status") == "posted"
                   for e in p.state.get("entries", [])], {}, names)


@pytest.mark.parametrize("notes", [
    ("plain 100", "linked 100"), ("linked 100", "plain 100"), ("plain 100 + linked 100",),
    ("plain 40", "linked 100", "plain 60"),
    ("Building 100", "linked 100"), ("Library 100", "plain 100"), ("plain 100", "Library 100"),
    ("Library 100 + Building 100",)])
async def test_credit_notes_take_revenue_back_from_the_account_and_fund_the_invoice_booked_it_on(
        client, session, auth, notes):
    """Invoice: Workshop 100 on 4200 in the restricted Library fund, Room hire 100 on 4300 with no
    fund. Credit notes of 200 in any order or grouping, linked to the Workshop line or not, with no
    fund ('plain'), with the Library fund chosen, or with a fund the invoice booked nothing in
    (Building), land each (account, fund) cell where the invoice booked it: 4200 Library 100, 4300
    no fund 100. No note posts revenue on a cell the invoice never booked or past what it booked
    there; a chosen fund takes its own cells first and the rest spreads by booked proportion; each
    note's receivable is carried by the funds of the revenue it takes back."""
    from test_fund_movements import _setup

    f = await _setup(client, auth)
    names = {f["R"]: "Library", f["U2"]: "Building", None: "none"}
    a = await _item(client, auth, "Workshop", income_account="4200")
    b = await _item(client, auth, "Room hire", income_account="4300")
    inv = await _issued(client, auth, "invoice", [_line(a, "Workshop", 100.0, fund_id=f["R"]),
                                                  _line(b, "Room hire", 100.0)])
    workshop = (await _line_ids(client, auth, inv))[0]

    def line(spec: str) -> dict:
        kind, amount = spec.split()
        if kind == "linked":
            return _line(a, "Workshop", float(amount), source_line_id=workshop)
        fund = {"Library": f["R"], "Building": f["U2"]}.get(kind)
        return _line(None, "Goodwill", float(amount), **({"fund_id": fund} if fund else {}))

    total: dict = {}
    for note in notes:
        doc = await _issued(client, auth, "credit_note", [line(s) for s in note.split(" + ")], original_doc_id=inv)
        mine = _cells((await _finalize_entry(session, auth, doc))["entries"], {}, names)
        _cells((await _finalize_entry(session, auth, doc))["entries"], total, names)
        assert set(mine) <= {("4200", "Library"), ("4300", "none"), ("1120", "Library"), ("1120", "none")}, (note, mine)
        assert total.get(("4200", "Library"), 0) <= 100 and total.get(("4300", "none"), 0) <= 100, (note, total)
        for fund in ("Library", "none"):
            revenue = sum(v for (acct, fu), v in mine.items() if fu == fund and acct != "1120")
            assert mine.get(("1120", fund), 0) == -revenue, (note, mine)
    assert total == {("4200", "Library"): 100.0, ("4300", "none"): 100.0,
                     ("1120", "Library"): -100.0, ("1120", "none"): -100.0}, (notes, total)


@pytest.mark.parametrize("chosen,changed", [("Library", "Building"), ("Building", "Library")])
async def test_change_fund_on_an_imported_credit_note_lays_its_revenue_out_on_the_new_fund_through_the_budget(
        client, session, auth, chosen, changed):
    """Invoice: Workshop 100 on 4200 in the restricted Library fund, Room hire 100 on 4300 with no
    fund. An imported credit note of 100 on the invoice's date (Goodwill, no link) is laid out
    through the invoice's budget on the fund chosen for it and again on the fund Change fund
    gives: Library takes its own cell first (4200 Library 100); Building, which the invoice booked
    nothing in, spreads by booked proportion (50 from each booked cell). It never posts on a cell
    the invoice did not book, the import takes it without a choice for the funds it takes back,
    its receivable follows, and the note then applies to the invoice against each fund's open
    part."""
    from test_change_fund import _change_doc
    from test_credit_note_settlement_owned import _post
    from test_fund_movements import _setup

    f = await _setup(client, auth)
    names = {f["R"]: "Library", f["U2"]: "Building", None: "none"}
    fund = {"Library": f["R"], "Building": f["U2"]}
    laid_out = {"Library": {("4200", "Library"): 100.0, ("1120", "Library"): -100.0},
                "Building": {("4200", "Library"): 50.0, ("4300", "none"): 50.0,
                             ("1120", "Library"): -50.0, ("1120", "none"): -50.0}}
    a = await _item(client, auth, "Workshop", income_account="4200")
    b = await _item(client, auth, "Room hire", income_account="4300")
    inv = await _issued(client, auth, "invoice", [_line(a, "Workshop", 100.0, fund_id=f["R"]),
                                                  _line(b, "Room hire", 100.0)])
    note = f"doc:CNI-{uuid.uuid4().hex[:8]}"
    day = (await client.get(f"/docs/{inv}", headers=auth["headers"])).json()["issue_date"]
    r = await client.post("/docs/import/batch", headers=auth["headers"], json={
        "records": [{"entity_id": note, "event_type": "doc.created", "source": "csv",
                     "idempotency_key": uuid.uuid4().hex,
                     "data": {"doc_type": "credit_note", "status": "final", "original_doc_id": inv,
                              "ref_id": note.split(":")[1], "issue_date": day, "total": 100.0,
                              "subtotal": 100.0, "amount_paid": 0.0, "amount_outstanding": 100.0,
                              "import_treatment": "record_now",
                              "line_items": [_line(None, "Goodwill", 100.0)]}}],
        "fund_choices": {"records": {note: fund[chosen]}}})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    assert _cells((await _finalize_entry(session, auth, note))["entries"], {}, names) == laid_out[chosen]

    r = await _change_doc(client, session, auth, note, document=fund[changed])
    assert r.status_code == 200, r.text
    session.expire_all()
    copy = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": r.json()["copies"][f"je:auto:{note}:fin"]})
    assert _cells(copy.state["entries"], {}, names) == laid_out[changed]

    r = await _post(client, auth, f"/docs/{note}/apply-to-invoice", {"target_doc_id": inv, "amount": 100.0})
    assert r.status_code == 200, r.text


async def test_an_imported_credit_note_s_tax_still_needs_a_fund_choice_while_its_revenue_follows_the_invoice(
        client, session, auth):
    """Invoice: Workshop 100 on 4200 in the restricted Library fund, Room hire 100 on 4300 with no
    fund. An imported credit note of Goodwill 100 with 10 tax and no fund choice is refused: its
    revenue goes back on the cells the invoice booked (and the receivable that balances them), but
    its tax is not revenue the invoice booked, so it is carried by a fund only a choice gives, never
    silently by no fund. Chosen Building, the note imports: revenue 50 from each booked cell, the tax
    and its receivable on Building."""
    from test_fund_movements import _setup

    f = await _setup(client, auth)
    names = {f["R"]: "Library", f["U2"]: "Building", None: "none"}
    a = await _item(client, auth, "Workshop", income_account="4200")
    b = await _item(client, auth, "Room hire", income_account="4300")
    inv = await _issued(client, auth, "invoice", [_line(a, "Workshop", 100.0, fund_id=f["R"]),
                                                  _line(b, "Room hire", 100.0)])
    day = (await client.get(f"/docs/{inv}", headers=auth["headers"])).json()["issue_date"]

    async def imported(choices: dict | None):
        note = f"doc:CNI-{uuid.uuid4().hex[:8]}"
        r = await client.post("/docs/import/batch", headers=auth["headers"], json={
            "records": [{"entity_id": note, "event_type": "doc.created", "source": "csv",
                         "idempotency_key": uuid.uuid4().hex,
                         "data": {"doc_type": "credit_note", "status": "final", "original_doc_id": inv,
                                  "ref_id": note.split(":")[1], "issue_date": day, "subtotal": 100.0,
                                  "tax": 10.0, "total": 110.0, "amount_paid": 0.0, "amount_outstanding": 110.0,
                                  "import_treatment": "record_now",
                                  "line_items": [_line(None, "Goodwill", 100.0, taxes=[
                                      {"code": "VAT", "rate": 10, "amount": 10.0}])]}}],
            **({"fund_choices": {"records": {note: choices}}} if choices else {})})
        return note, r

    note, r = await imported(None)
    assert r.status_code == 200 and r.json()["created"] == 0, r.text
    assert r.json()["errors"][0]["params"]["refusal"]["message_key"] == "posting.fund.choice_needed", r.text

    note, r = await imported(f["U2"])
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    entries = (await _finalize_entry(session, auth, note))["entries"]
    assert _cells(entries, {}, names) == {("4200", "Library"): 50.0, ("4300", "none"): 50.0, ("1120", "Library"): -50.0,
                                          ("1120", "none"): -50.0, ("1120", "Building"): -10.0}
    assert {(e["account"], names.get(e.get("fund_id"))) for e in entries if e["account"] == "2120"} == {("2120", "Building")}
