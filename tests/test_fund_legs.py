# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A document's lines carry their fund into the entry it posts (attribution rule LG).

Initial conditions per test: a fresh company with the seeded chart, funds turned on, a
restricted fund and two board-designated (unrestricted) funds (test_fund_movements._setup),
service items made through POST /items. Documents are created with POST /docs and finalized
with POST /docs/{id}/finalize; the posted entry is read from its projection.
"""
from __future__ import annotations

import pytest
from celerp.models.projections import Projection
from test_fund_movements import _setup
from test_income_accounts import _finalize_entry, _issued, _item, _line

pytestmark = pytest.mark.asyncio


async def _bill_entry(session, auth, doc: str) -> dict:
    session.expire_all()
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": f"je:auto:{doc}:bill"})
    assert row is not None and row.state.get("status") == "posted"
    return row.state


def _by_fund(entries: list[dict], roles: str) -> dict:
    """Net debit per fund of the entry's lines serving ``roles``."""
    out: dict = {}
    for e in entries:
        if roles in (e.get("account_roles") or []):
            out[e.get("fund_id")] = round(out.get(e.get("fund_id"), 0) + (e.get("debit") or 0) - (e.get("credit") or 0), 2)
    return out


def _vat(rate: float, amount: float) -> list[dict]:
    return [{"code": "VAT", "rate": rate, "amount": amount}]


async def test_receivable_split_by_gross_line_contribution(client, session, auth):
    """The receivable of each fund is that fund's lines' net plus their own tax; revenue goes to
    each line's fund; every fund balances on its own."""
    f = await _setup(client, auth)
    gift, ticket = await _item(client, auth, "Gift"), await _item(client, auth, "Ticket")
    doc = await _issued(client, auth, "invoice", [
        _line(gift, "Gift", 100, fund_id=f["R"]), _line(ticket, "Ticket", 50, taxes=_vat(10, 5))],
        subtotal=150, tax=5, total=155)
    entries = (await _finalize_entry(session, auth, doc))["entries"]
    assert _by_fund(entries, "receivable") == {f["R"]: 100.0, None: 55.0}
    assert _by_fund(entries, "sales_revenue") == {f["R"]: -100.0, None: -50.0}
    for fund in (f["R"], None):
        assert round(sum((e.get("debit") or 0) - (e.get("credit") or 0) for e in entries if e.get("fund_id") == fund), 2) == 0
    assert sorted(n for e in entries if e.get("fund_id") == f["R"] for n in e.get("source_lines") or []) == [1, 1]


async def test_mixed_invoice_tax_follows_taxable_line_fund(client, session, auth):
    """An exempt restricted donation and a taxable ticket: all the tax is the ticket's fund's."""
    f = await _setup(client, auth)
    gift, ticket = await _item(client, auth, "Donation"), await _item(client, auth, "Gala ticket")
    doc = await _issued(client, auth, "invoice", [
        _line(gift, "Donation", 200, fund_id=f["R"]), _line(ticket, "Gala ticket", 80, fund_id=f["U1"], taxes=_vat(10, 8))],
        subtotal=280, tax=8, total=288)
    entries = (await _finalize_entry(session, auth, doc))["entries"]
    assert _by_fund(entries, "tax_output") == {f["U1"]: -8.0}
    assert _by_fund(entries, "receivable") == {f["R"]: 200.0, f["U1"]: 88.0}


async def test_expense_bill_fund_from_lines_unfunded_unrestricted(client, session, auth):
    """A bill's expense lines keep their fund and the payable splits with them; a line with no
    fund is the unrestricted group's. A bill split between a restricted fund and the
    unrestricted group posts (it moves nothing between them)."""
    f = await _setup(client, auth)
    doc = await _issued(client, auth, "bill", [
        {**_line(None, "Program supplies", 30), "receive_as": "expense", "fund_id": f["R"]},
        {**_line(None, "Office rent", 70), "receive_as": "expense"}])
    entries = (await _bill_entry(session, auth, doc))["entries"]
    assert _by_fund(entries, "payable") == {f["R"]: -30.0, None: -70.0}
    assert _by_fund(entries, "general_expense") == {f["R"]: 30.0, None: 70.0}



async def test_credit_note_refund_chargeback_keep_line_fund(client, session, auth):
    """A credit note line linked to an invoice line reverses that line's fund, its receivable
    with it. An unlinked line naming a fund the invoice booked no revenue in never posts on that
    fund: it takes back from the cells the invoice booked, by booked proportion within the room
    the link left (Gift R 60, Ticket none 50: 13.33 and 6.67). A supplier credit note linked to a
    bill line takes the bill line's fund off the payable."""
    from test_income_accounts import _line_ids

    f = await _setup(client, auth)
    gift, ticket = await _item(client, auth, "Gift"), await _item(client, auth, "Ticket")
    invoice = await _issued(client, auth, "invoice", [
        _line(gift, "Gift", 100, fund_id=f["R"]), _line(ticket, "Ticket", 50)], subtotal=150, total=150)
    line_ids = await _line_ids(client, auth, invoice)
    note = await _issued(client, auth, "credit_note", [
        _line(gift, "Gift", 40, source_line_id=line_ids[0]), _line(None, "Goodwill", 20, fund_id=f["U1"])],
        original_doc_id=invoice)
    entries = (await _finalize_entry(session, auth, note))["entries"]
    assert _by_fund(entries, "receivable") == {f["R"]: -53.33, None: -6.67}
    assert _by_fund(entries, "sales_revenue") == {f["R"]: 53.33, None: 6.67}

    bill = await _issued(client, auth, "bill", [
        {**_line(None, "Program supplies", 30), "receive_as": "expense", "fund_id": f["R"]},
        {**_line(None, "Office rent", 70), "receive_as": "expense"}], contact_id="supplier:1")
    bill_lines = await _line_ids(client, auth, bill)
    debit_note = await _issued(client, auth, "debit_note", [
        {**_line(None, "Program supplies", 10), "receive_as": "expense", "source_line_id": bill_lines[0]}],
        original_doc_id=bill, contact_id="supplier:1")
    entries = (await _finalize_entry(session, auth, debit_note))["entries"]
    assert _by_fund(entries, "payable") == {f["R"]: 10.0}


# ── Stock value keeps its fund on every account it passes through ───────────

async def _held_by_fund(session, auth, f: dict, *accounts: str) -> dict:
    """What each of ``accounts`` holds per fund (by its name in ``f``, None for no fund), zeros left out."""
    from sqlalchemy import select

    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry"))).scalars().all()
    names = {fund: name for name, fund in f.items()}
    out: dict = {}
    for row in rows:
        if (row.state or {}).get("status") != "posted":
            continue
        for e in row.state.get("entries") or []:
            if e["account"] in accounts:
                key = (e["account"], names.get(e.get("fund_id")))
                out[key] = round(out.get(key, 0) + (e.get("debit") or 0) - (e.get("credit") or 0), 2)
    return {k: v for k, v in out.items() if v}


async def test_a_lot_moved_to_another_stock_account_takes_each_funds_value_with_it(client, session, auth):
    """A purchase on a named unrestricted fund adds 70 to a lot that held 100 on no fund. Moving
    the lot to another stock account moves each fund's part, so the account it left holds nothing
    in any fund, and the goods sent back afterwards leave the new account holding the 100."""
    from test_older_stock_placement import _move, _older_company, _startup
    from test_posting_roles_lots import _new_inventory_account
    from test_receipt_accounting import _doc, _finalize, _receive, _return

    f = await _setup(client, auth)
    [lot] = await _older_company(session, client, auth, [100.0])
    await _startup(session)
    doc = await _doc(client, auth, "purchase_order", [
        {"item_id": lot, "name": "Lot", "quantity": 5, "unit_price": 14.0, "fund_id": f["U1"]}])
    r = await _receive(client, auth, doc, {"po_line_index": 0, "item_id": lot, "name": "Lot", "quantity_received": 5})
    assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    r = await _move(client, auth, [lot], await _new_inventory_account(client, auth))
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, "1130-OB", "1131") == {("1131", "U1"): 70.0, ("1131", None): 100.0}
    r = await _return(client, auth, doc, lot, 5)
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, "1130-OB", "1131", "2110") == {("1131", None): 100.0}


async def test_change_fund_on_a_purchase_of_stock_moves_it_to_the_fund_chosen(client, session, auth):
    """An imported bill for stock on one named unrestricted fund is changed to another: the stock
    and what is owed for it stand on the fund chosen, as a bill entered on that fund books them."""
    import uuid

    from test_change_fund import _change_doc, _issued_import

    f = await _setup(client, auth)
    doc = f"doc:IMP-{uuid.uuid4().hex[:8]}"
    record = _issued_import(doc, [{**_line(None, "Beads", 120), "sku": f"F-{uuid.uuid4().hex[:6]}", "quantity": 10,
                                   "unit_price": 12.0, "receive_as": "stock"}])
    record["data"].update(doc_type="bill", contact_id="supplier:1")
    r = await client.post("/docs/import/batch", headers=auth["headers"], json={
        "records": [record], "fund_choices": {"records": {doc: f["U1"]}}})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    assert await _held_by_fund(session, auth, f, "1130-P", "2110") == {("1130-P", "U1"): 120.0, ("2110", "U1"): -120.0}
    r = await _change_doc(client, session, auth, doc, document=f["U2"])
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, "1130-P", "2110") == {("1130-P", "U2"): 120.0, ("2110", "U2"): -120.0}


@pytest.mark.parametrize("kind", ["purchase_order", "bill"])
async def test_shipping_on_a_purchase_keeps_each_lines_fund_into_stock_and_back_out(client, session, auth, kind):
    """Shipping of 7 on a purchase of 120 on a named unrestricted fund and 50 on no fund is shared
    4.94 and 2.06. Once the goods are in and billed, the landed cost account holds nothing in
    either fund and stock holds each fund's goods with its shipping. Once every unit went back,
    the shipping that stays spent is a cost of each fund, still owed by each."""
    import uuid

    from test_cost_restatement import _state
    from test_receipt_accounting import _doc, _finalize, _receive, _return

    f = await _setup(client, auth)
    beads, wire = f"A-{uuid.uuid4().hex[:6]}", f"B-{uuid.uuid4().hex[:6]}"
    doc = await _doc(client, auth, kind, [
        {"sku": beads, "name": "Beads", "quantity": 10, "unit_price": 12.0, "fund_id": f["U1"]},
        {"sku": wire, "name": "Wire", "quantity": 5, "unit_price": 10.0}], shipping=7.0)
    if kind == "bill":
        await _finalize(client, auth, doc)
    for index, sku, name, qty in ((0, beads, "Beads", 4), (0, beads, "Beads", 6), (1, wire, "Wire", 5)):
        r = await _receive(client, auth, doc, {"po_line_index": index, "sku": sku, "name": name, "quantity_received": qty})
        assert r.status_code == 200, r.text
    if kind != "bill":
        await _finalize(client, auth, doc)
    assert await _held_by_fund(session, auth, f, "1130-FRT", "1130-P", "2110") == {
        ("1130-P", "U1"): 124.94, ("1130-P", None): 52.06, ("2110", "U1"): -124.94, ("2110", None): -52.06}
    for parcel in (await _state(session, auth, doc))["received_item_ids"]:
        r = await _return(client, auth, doc, parcel, float((await _state(session, auth, parcel))["quantity"]))
        assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, "1130-FRT", "1130-P", "2110", "6970") == {
        ("6970", "U1"): 4.94, ("6970", None): 2.06, ("2110", "U1"): -4.94, ("2110", None): -2.06}


async def test_a_lot_move_undone_puts_each_funds_value_back(client, session, auth):
    """Undoing the move of a lot that holds 70 on a named unrestricted fund and 100 on no fund
    leaves each account holding in each fund what it held before the move."""
    from test_older_stock_placement import _move, _older_company, _startup
    from test_posting_roles_lots import _new_inventory_account
    from test_receipt_accounting import _doc, _finalize, _receive

    f = await _setup(client, auth)
    [lot] = await _older_company(session, client, auth, [100.0])
    await _startup(session)
    doc = await _doc(client, auth, "purchase_order", [
        {"item_id": lot, "name": "Lot", "quantity": 5, "unit_price": 14.0, "fund_id": f["U1"]}])
    r = await _receive(client, auth, doc, {"po_line_index": 0, "item_id": lot, "name": "Lot", "quantity_received": 5})
    assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    before = await _held_by_fund(session, auth, f, "1130-OB", "1131")
    assert before == {("1130-OB", "U1"): 70.0, ("1130-OB", None): 100.0}
    r = await _move(client, auth, [lot], await _new_inventory_account(client, auth))
    assert r.status_code == 200, r.text
    move = r.json()["result"]["move_id"]
    r = await client.post(f"/accounting/older-stock/moves/{move}/undo", headers=auth["headers"])
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, "1130-OB", "1131") == before


async def test_change_fund_waits_for_moved_stock_to_be_put_back(client, session, auth):
    """A purchase order from outside adds 50 on a named unrestricted fund to a lot that held 100
    on no fund, and the lot is moved to another stock account. Change fund is refused, changing
    nothing, while the stock stands moved; once the move is undone it moves the 50 to the fund chosen."""
    from test_change_fund import _change_doc, _key
    from test_credit_note_settlement_owned import _post
    import uuid

    from test_imported_document_cutover import _receive, _snapshot
    from test_older_stock_placement import _move, _older_company, _startup
    from test_outside_lines import _choose
    from test_posting_roles_lots import _new_inventory_account

    f = await _setup(client, auth)
    [lot] = await _older_company(session, client, auth, [100.0])
    await _startup(session)
    po = f"doc:{uuid.uuid4()}"
    r = await client.post("/docs/import", headers=auth["headers"], json={
        "entity_id": po, "event_type": "doc.created", "source": "test", "idempotency_key": uuid.uuid4().hex,
        "data": {**_snapshot(lot, "purchase_order", 5, 0), "status": "sent"}})
    assert r.status_code == 200, r.text
    assert (await _choose(client, auth, po, document=f["U1"])).status_code == 200
    r = await _post(client, auth, f"/docs/{po}/receive", **_receive(5, lot))
    assert r.status_code == 200, r.text
    r = await _post(client, auth, f"/docs/{po}/finalize")
    assert r.status_code == 200, r.text
    before = await _held_by_fund(session, auth, f, "1130-OB", "1131")
    assert set(before) == {("1130-OB", "U1"), ("1130-OB", None)}
    added = before["1130-OB", "U1"]
    r = await _move(client, auth, [lot], await _new_inventory_account(client, auth))
    assert r.status_code == 200, r.text
    move = r.json()["result"]["move_id"]
    moved = await _held_by_fund(session, auth, f, "1130-OB", "1131")
    assert moved == {("1131", "U1"): added, ("1131", None): 100.0}
    r = await _change_doc(client, session, auth, po, document=f["U2"])
    assert r.status_code == 422 and _key(r) == "posting.fund.change_stock_moved", r.text
    assert await _held_by_fund(session, auth, f, "1130-OB", "1131") == moved
    r = await client.post(f"/accounting/older-stock/moves/{move}/undo", headers=auth["headers"])
    assert r.status_code == 200, r.text
    r = await _change_doc(client, session, auth, po, document=f["U2"])
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, "1130-OB", "1131") == {("1130-OB", "U2"): added, ("1130-OB", None): 100.0}


async def test_a_moved_lot_takes_the_shipping_its_purchase_put_on_it_in_the_purchases_fund(client, session, auth):
    """A purchase on a named unrestricted fund adds 70 of goods and 7 of shipping to a lot that
    held 100 on no fund. Moving the lot moves the 77 in the fund and the 100 in none."""
    from test_older_stock_placement import _move, _older_company, _startup
    from test_posting_roles_lots import _new_inventory_account
    from test_receipt_accounting import _doc, _finalize, _receive

    f = await _setup(client, auth)
    [lot] = await _older_company(session, client, auth, [100.0])
    await _startup(session)
    doc = await _doc(client, auth, "purchase_order", [
        {"item_id": lot, "name": "Lot", "quantity": 5, "unit_price": 14.0, "fund_id": f["U1"]}], shipping=7.0)
    r = await _receive(client, auth, doc, {"po_line_index": 0, "item_id": lot, "name": "Lot", "quantity_received": 5})
    assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    assert await _held_by_fund(session, auth, f, "1130-FRT", "1130-OB", "1131") == {
        ("1130-OB", "U1"): 77.0, ("1130-OB", None): 100.0}
    r = await _move(client, auth, [lot], await _new_inventory_account(client, auth))
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, "1130-FRT", "1130-OB", "1131") == {
        ("1131", "U1"): 77.0, ("1131", None): 100.0}


async def test_a_receipt_undone_gives_shipping_back_to_the_fund_it_was_charged_to(client, session, auth):
    """A bill of 120 on a named unrestricted fund and 50 on no fund carries shipping of 7. A
    receipt of its goods undone leaves stock holding nothing and the shipping waiting, in each
    fund, as before the goods came in."""
    import uuid

    from test_landed_cost_structural import _undo
    from test_receipt_accounting import _doc, _finalize, _receive

    f = await _setup(client, auth)
    beads, wire = f"A-{uuid.uuid4().hex[:6]}", f"B-{uuid.uuid4().hex[:6]}"
    doc = await _doc(client, auth, "bill", [
        {"sku": beads, "name": "Beads", "quantity": 10, "unit_price": 12.0, "fund_id": f["U1"]},
        {"sku": wire, "name": "Wire", "quantity": 5, "unit_price": 10.0}], shipping=7.0)
    await _finalize(client, auth, doc)
    before = await _held_by_fund(session, auth, f, "1130-FRT", "1130-P", "2110")
    assert (before["1130-FRT", "U1"], before["1130-FRT", None]) == (4.94, 2.06)
    for index, sku, name, qty in ((0, beads, "Beads", 10), (1, wire, "Wire", 5)):
        r = await _receive(client, auth, doc, {"po_line_index": index, "sku": sku, "name": name, "quantity_received": qty})
        assert r.status_code == 200, r.text
        assert (await _undo(client, auth, doc)).status_code == 200
        assert await _held_by_fund(session, auth, f, "1130-FRT", "1130-P", "2110") == before


@pytest.mark.parametrize("kind", ["purchase_order", "bill"])
async def test_a_bill_taken_back_to_draft_after_its_goods_went_back_leaves_no_fund_holding_its_shipping(
        client, session, auth, kind):
    """A bill of 120 on a named unrestricted fund and 50 on no fund carries shipping of 7. Once
    every unit went back and the bill is a draft again, no account holds anything of it in any fund."""
    import uuid

    from test_cost_restatement import _state
    from test_receipt_accounting import _doc, _finalize, _receive, _return

    f = await _setup(client, auth)
    beads, wire = f"A-{uuid.uuid4().hex[:6]}", f"B-{uuid.uuid4().hex[:6]}"
    doc = await _doc(client, auth, kind, [
        {"sku": beads, "name": "Beads", "quantity": 10, "unit_price": 12.0, "fund_id": f["U1"]},
        {"sku": wire, "name": "Wire", "quantity": 5, "unit_price": 10.0}], shipping=7.0)
    if kind == "bill":
        await _finalize(client, auth, doc)
    for index, sku, name, qty in ((0, beads, "Beads", 10), (1, wire, "Wire", 5)):
        r = await _receive(client, auth, doc, {"po_line_index": index, "sku": sku, "name": name, "quantity_received": qty})
        assert r.status_code == 200, r.text
    if kind != "bill":
        await _finalize(client, auth, doc)
    for parcel in (await _state(session, auth, doc))["received_item_ids"]:
        r = await _return(client, auth, doc, parcel, float((await _state(session, auth, parcel))["quantity"]))
        assert r.status_code == 200, r.text
    r = await client.post(f"/docs/{doc}/revert-to-draft", headers=auth["headers"], json={})
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, "1130-FRT", "1130-P", "2110", "6970") == {}


async def test_change_fund_on_a_purchase_with_shipping_moves_the_shipping_with_the_goods(client, session, auth):
    """An imported bill for stock with shipping of 7, on one named unrestricted fund, is changed
    to another once its goods are in: every account holds on the fund chosen what it held on the first."""
    import uuid

    from test_change_fund import _change_doc, _issued_import
    from test_receipt_accounting import _receive

    f = await _setup(client, auth)
    doc, sku = f"doc:IMP-{uuid.uuid4().hex[:8]}", f"F-{uuid.uuid4().hex[:6]}"
    record = _issued_import(doc, [{**_line(None, "Beads", 120), "sku": sku, "quantity": 10,
                                   "unit_price": 12.0, "receive_as": "stock"}])
    record["data"].update(doc_type="bill", contact_id="supplier:1", shipping=7.0, total=127.0, amount_outstanding=127.0)
    r = await client.post("/docs/import/batch", headers=auth["headers"], json={
        "records": [record], "fund_choices": {"records": {doc: f["U1"]}}})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    accounts = ("1130-FRT", "1130-P", "2110")
    r = await _receive(client, auth, doc, {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": 10})
    assert r.status_code == 200, r.text
    before = await _held_by_fund(session, auth, f, *accounts)
    assert before == {("1130-P", "U1"): 127.0, ("2110", "U1"): -127.0}
    r = await _change_doc(client, session, auth, doc, document=f["U2"])
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, *accounts) == {("1130-P", "U2"): 127.0, ("2110", "U2"): -127.0}


async def test_change_fund_on_one_received_line_moves_all_of_its_shipping_and_none_of_its_neighbours(
        client, session, auth):
    """An imported bill for two lines of 120 on one named unrestricted fund, shipping of 8, has
    only its first line received, and then that line alone is changed to another fund: the
    line's goods and the whole 4 of shipping its receipt put into stock stand on the fund
    chosen, and the line still to come keeps its goods and its 4 of shipping on the first."""
    import uuid

    from test_change_fund import _change_doc, _issued_import, _state
    from test_receipt_accounting import _receive

    f = await _setup(client, auth)
    doc, beads, wire = f"doc:IMP-{uuid.uuid4().hex[:8]}", f"A-{uuid.uuid4().hex[:6]}", f"B-{uuid.uuid4().hex[:6]}"
    record = _issued_import(doc, [
        {**_line(None, name, 120), "sku": sku, "quantity": 10, "unit_price": 12.0, "receive_as": "stock"}
        for name, sku in (("Beads", beads), ("Wire", wire))])
    record["data"].update(doc_type="bill", contact_id="supplier:1", shipping=8.0, total=248.0, amount_outstanding=248.0)
    r = await client.post("/docs/import/batch", headers=auth["headers"], json={
        "records": [record], "fund_choices": {"records": {doc: f["U1"]}}})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    accounts = ("1130-FRT", "1130-P", "2110")
    r = await _receive(client, auth, doc, {"po_line_index": 0, "sku": beads, "name": "Beads", "quantity_received": 10})
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, *accounts) == {
        ("1130-FRT", "U1"): 4.0, ("1130-P", "U1"): 244.0, ("2110", "U1"): -248.0}
    first = (await _state(session, auth, doc))["line_items"][0]["line_id"]
    r = await _change_doc(client, session, auth, doc, lines={first: f["U2"]})
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, *accounts) == {
        ("1130-FRT", "U1"): 4.0, ("1130-P", "U1"): 120.0, ("1130-P", "U2"): 124.0,
        ("2110", "U1"): -124.0, ("2110", "U2"): -124.0}
    # The line still to come then takes its own shipping on its own fund.
    r = await _receive(client, auth, doc, {"po_line_index": 1, "sku": wire, "name": "Wire", "quantity_received": 10})
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, *accounts) == {
        ("1130-P", "U1"): 124.0, ("1130-P", "U2"): 124.0, ("2110", "U1"): -124.0, ("2110", "U2"): -124.0}


async def _order_onto_two_stock_accounts(client, session, auth, goods: list[dict], *more: dict,
                                         shipping: float) -> tuple[str, list[dict]]:
    """A purchase order whose two ``goods`` lines each add to an older lot, the first kept on
    1130-OB and the second on 1131, with the lines ``more`` after them: the order and the lots."""
    from test_older_stock_placement import _move, _older_company, _startup
    from test_posting_roles_lots import _new_inventory_account
    from test_receipt_accounting import _doc

    lots = [{"item_id": lot} for lot in await _older_company(session, client, auth, [100.0, 100.0])]
    await _startup(session)
    r = await _move(client, auth, [lots[1]["item_id"]], await _new_inventory_account(client, auth, "1131"))
    assert r.status_code == 200, r.text
    return await _doc(client, auth, "purchase_order", [
        *({**lot, "name": "Goods", **line} for lot, line in zip(lots, goods)), *more], shipping=shipping), lots


async def _shipping_into_stock(session, auth, f: dict, doc: str) -> list[tuple]:
    """Every line of the posted entries that put the purchase ``doc``'s shipping into stock:
    account, fund (by its name in ``f``), the purchase lines it is booked for, debit less credit."""
    from sqlalchemy import select

    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
        Projection.entity_id.startswith(f"je:auto:{doc}:landed-cap:")))).scalars().all()
    names = {fund: name for name, fund in f.items()}
    return [(e["account"], names.get(e.get("fund_id")), tuple(e["source_lines"]), (e.get("debit") or 0) - (e.get("credit") or 0))
            for row in rows if row.state.get("status") == "posted" for e in row.state["entries"]]


def _summed(parts) -> dict:
    """``parts`` (key..., amount) added up by key, zeros left out."""
    out: dict = {}
    for *key, amount in parts:
        out[tuple(key)] = round(out.get(tuple(key), 0) + amount, 2)
    return {k: v for k, v in out.items() if v}


@pytest.mark.parametrize("accounts, changed, changes", [
    ("one stock account", 0, 1), ("one stock account", 1, 1), ("one stock account", 0, 3),
    ("one stock account", 1, 3), ("two stock accounts", None, 0)])
async def test_change_fund_on_one_of_two_lines_received_unevenly_together_moves_what_that_line_took(
        client, session, auth, changed, accounts, changes):
    """A bill for two lines of 120 on one named unrestricted fund, shipping of 8 (4 a line).
    One receipt takes all 10 of the first line and 5 of the 10 of the second, so 4 and 2 of the
    shipping go into stock and 2 still wait for the second line. Change fund on either line
    then moves the shipping that line's own goods took and the shipping it still waits for,
    and nothing of the other line's, the same when the line is changed there, back and there
    again (back, each line holds on the first fund what it took, as before the change); the rest
    of the second line then takes its last 2 on the fund the line stands on. On two stock accounts (an order finalized after that receipt, each
    line adding to a lot kept on its own account, where a line's fund is set on the line and
    not by Change fund) each account holds what its own line took, booked for that line alone."""
    import uuid

    from test_change_fund import _change_doc, _issued_import, _state
    from test_receipt_accounting import _finalize, _receive

    f = await _setup(client, auth)
    if accounts == "one stock account":
        doc, first, second = f"doc:IMP-{uuid.uuid4().hex[:8]}", "1130-P", "1130-P"
        lots = [{"sku": f"{c}-{uuid.uuid4().hex[:6]}"} for c in "AB"]
        record = _issued_import(doc, [{**_line(None, "Goods", 120), **lot, "quantity": 10, "unit_price": 12.0,
                                       "receive_as": "stock"} for lot in lots])
        record["data"].update(doc_type="bill", contact_id="supplier:1", shipping=8.0, total=248.0, amount_outstanding=248.0)
        r = await client.post("/docs/import/batch", headers=auth["headers"], json={
            "records": [record], "fund_choices": {"records": {doc: f["U1"]}}})
        assert r.status_code == 200 and r.json()["created"] == 1, r.text
    else:
        first, second = "1130-OB", "1131"
        doc, lots = await _order_onto_two_stock_accounts(
            client, session, auth, [{"quantity": 10, "unit_price": 12.0, "fund_id": f["U1"]}] * 2, shipping=8.0)

    async def took() -> tuple[dict, dict]:
        """What the entries that put the bill's shipping into stock hold by account and fund,
        and what still waits on the shipping account by fund."""
        waits = await _held_by_fund(session, auth, f, "1130-FRT")
        lines = await _shipping_into_stock(session, auth, f, doc)
        booked[:] = [(account, source, amount) for account, _, source, amount in lines]
        return cells(*((account, fund, amount) for account, fund, _, amount in lines)), waits

    booked: list[tuple] = []  # the same entries' lines: account, the bill lines each is booked for, amount

    def cells(*parts: tuple) -> dict:
        return {(account, fund): v for (account, fund), v in _summed(parts).items()}

    r = await _receive(client, auth, doc, {"po_line_index": 0, **lots[0], "name": "Goods", "quantity_received": 10},
                       {"po_line_index": 1, **lots[1], "name": "Goods", "quantity_received": 5})
    assert r.status_code == 200, r.text
    if accounts == "two stock accounts":
        await _finalize(client, auth, doc)
    together = (cells(("1130-FRT", "U1", -6.0), (first, "U1", 4.0), (second, "U1", 2.0)), {("1130-FRT", "U1"): 2.0})
    by_line = [("1130-FRT", (1,), -4.0), ("1130-FRT", (2,), -2.0), (first, (1,), 4.0), (second, (2,), 2.0)]
    assert await took() == together and sorted(booked) == by_line
    if changed is None:
        return
    line = (await _state(session, auth, doc))["line_items"][changed]["line_id"]
    one, two = ("U2", "U1") if changed == 0 else ("U1", "U2")
    apart = (cells(("1130-FRT", one, -4.0), (first, one, 4.0), ("1130-FRT", two, -2.0), (second, two, 2.0)),
             {("1130-FRT", two): 2.0})
    for fund in ("U2", "U1", "U2")[:changes]:
        r = await _change_doc(client, session, auth, doc, lines={line: f[fund]})
        assert r.status_code == 200, r.text
        assert await took() == (apart if fund == "U2" else together) and sorted(booked) == by_line
    r = await _receive(client, auth, doc, {"po_line_index": 1, **lots[1], "name": "Goods", "quantity_received": 5})
    assert r.status_code == 200, r.text
    assert await took() == (cells(("1130-FRT", one, -4.0), (first, one, 4.0), ("1130-FRT", two, -4.0),
                                  (second, two, 4.0)), {})


@pytest.mark.parametrize("second, into_stock, waits", [
    (20, {("1130-OB", "U1", (1,)): 6.0, ("1130-OB", "U3", (3,)): 1.0, ("1130-OB", "U3", (4,)): 1.0,
          ("1131", "U2", (2,)): 6.0, ("1131", "U3", (4,)): 2.0}, {}),
    (5, {("1130-OB", "U1", (1,)): 6.0, ("1130-OB", "U2", (2,)): 1.0, ("1130-OB", "U3", (3,)): 1.0,
         ("1131", "U2", (2,)): 2.0}, {("1130-FRT", "U2"): 3.0, ("1130-FRT", "U3"): 3.0}),
], ids=["all of both", "all of the first and part of the second"])
async def test_shipping_other_funds_give_for_two_lines_received_together_goes_where_each_line_drew_it(
        client, session, auth, second, into_stock, waits):
    """An order for goods of 120 on one fund and 120 (20 at 6) on a second, each line's lot on
    its own stock account, and services of 20 and 60 on a third fund, shipping of 16: the bill
    parks 6, 6, 1 and 3 for the four lines and only the goods take shipping into stock, 8 a
    line in full. Received together in full, each goods line takes its own 6 and 2 of the 4 on
    the services' fund: the first line the 1 of the first service and 1 of the second, the
    second line the 2 then left of the second service, and nothing waits. With only 5 of the
    second line's 20 received (2 of its 8), the first line still takes 8: its own 6, and the 2
    its fund cannot give come by what the other funds have left after the lines' own draws (4
    and 4), 1 of the second line's and 1 of the first service's; the second line takes 2 of its
    own, and 3 wait on each of the other two funds. Every part is on the stock account of the
    line that drew it, in the fund that gave it, booked for the line that parked it."""
    import uuid

    from test_receipt_accounting import _finalize, _receive

    f = await _setup(client, auth)
    r = await client.post("/accounting/funds", headers=auth["headers"], json={
        "request_key": uuid.uuid4().hex, "name": "Equipment reserve", "restricted": False, "purpose": None})
    assert r.status_code == 200, r.text
    f["U3"] = r.json()["id"]
    doc, lots = await _order_onto_two_stock_accounts(
        client, session, auth,
        [{"quantity": 10, "unit_price": 12.0, "fund_id": f["U1"]}, {"quantity": 20, "unit_price": 6.0, "fund_id": f["U2"]}],
        {"name": "Handling service", "quantity": 1, "unit_price": 20.0, "fund_id": f["U3"]},
        {"name": "Inspection service", "quantity": 1, "unit_price": 60.0, "fund_id": f["U3"]}, shipping=16.0)
    r = await _receive(client, auth, doc, {"po_line_index": 0, **lots[0], "name": "Goods", "quantity_received": 10},
                       {"po_line_index": 1, **lots[1], "name": "Goods", "quantity_received": second})
    assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    lines = await _shipping_into_stock(session, auth, f, doc)
    assert _summed(line for line in lines if line[0] != "1130-FRT") == into_stock
    # The shipping account gives up, per fund and line, exactly what went into stock for them.
    assert _summed((fund, source, -amount) for account, fund, source, amount in lines if account == "1130-FRT") == _summed(
        (fund, source, amount) for (_, fund, source), amount in into_stock.items())
    assert await _held_by_fund(session, auth, f, "1130-FRT") == waits


async def test_shipping_a_line_drew_with_no_stock_of_its_own_to_take_it_stays_in_the_fund_that_gave_it(
        client, session, auth):
    """A bill for two lines of 120, one on each of two funds, shipping of 8 (4 parked for each).
    Where the stock that keeps the shipping is told for one line only (one lot both lines fed,
    the first line's share of what it keeps rounding to nothing), the first line's 0.01 still
    leaves the shipping account in its own fund and reaches stock in that fund, beside the
    second line's 3.99 in the other: each fund's two sides are equal."""
    import uuid

    from celerp.services import auto_je
    from test_receipt_accounting import _doc, _finalize

    f = await _setup(client, auth)
    doc = await _doc(client, auth, "bill", [
        {"sku": f"{c}-{uuid.uuid4().hex[:6]}", "name": "Beads", "quantity": 10, "unit_price": 12.0, "fund_id": f[fund]}
        for c, fund in (("A", "U1"), ("B", "U2"))], shipping=8.0)
    await _finalize(client, auth, doc)
    await auto_je.create_for_landed_capitalisation(
        session, company_id=auth["company_id"], user_id=auth["user_id"], doc_id=doc,
        landed_by_line={0: {"freight": 0.01}, 1: {"freight": 3.99}}, kept_by_line={1: {"1130-P": 4.0}},
        receive_suffix="one-lot")
    await session.commit()
    assert _summed((account, fund, amount) for account, fund, _, amount in await _shipping_into_stock(session, auth, f, doc)) == {
        ("1130-FRT", "U1"): -0.01, ("1130-FRT", "U2"): -3.99, ("1130-P", "U1"): 0.01, ("1130-P", "U2"): 3.99}


async def test_change_fund_on_one_returned_line_moves_the_shipping_its_return_left_spent(client, session, auth):
    """Two lines of 120 on one named unrestricted fund, shipping of 8, both received; the first
    line's goods go back, leaving its 4 of shipping spent, and then that line alone is changed
    to another fund: the whole 4 spent stands on the fund chosen, the other line untouched."""
    import uuid

    from test_change_fund import _change_doc, _issued_import, _state
    from test_receipt_accounting import _receive, _return

    f = await _setup(client, auth)
    doc, beads, wire = f"doc:IMP-{uuid.uuid4().hex[:8]}", f"A-{uuid.uuid4().hex[:6]}", f"B-{uuid.uuid4().hex[:6]}"
    record = _issued_import(doc, [
        {**_line(None, name, 120), "sku": sku, "quantity": 10, "unit_price": 12.0, "receive_as": "stock"}
        for name, sku in (("Beads", beads), ("Wire", wire))])
    record["data"].update(doc_type="bill", contact_id="supplier:1", shipping=8.0, total=248.0, amount_outstanding=248.0)
    r = await client.post("/docs/import/batch", headers=auth["headers"], json={
        "records": [record], "fund_choices": {"records": {doc: f["U1"]}}})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    for index, sku, name in ((0, beads, "Beads"), (1, wire, "Wire")):
        r = await _receive(client, auth, doc, {"po_line_index": index, "sku": sku, "name": name, "quantity_received": 10})
        assert r.status_code == 200, r.text
    state = await _state(session, auth, doc)
    parcel = [lot for lot in state["received_item_ids"] if (await _state(session, auth, lot))["sku"] == beads][0]
    r = await _return(client, auth, doc, parcel, 10)
    assert r.status_code == 200, r.text
    accounts = ("1130-FRT", "1130-P", "6970")
    assert await _held_by_fund(session, auth, f, *accounts) == {("1130-P", "U1"): 124.0, ("6970", "U1"): 4.0}
    r = await _change_doc(client, session, auth, doc, lines={state["line_items"][0]["line_id"]: f["U2"]})
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, *accounts) == {("1130-P", "U1"): 124.0, ("6970", "U2"): 4.0}


@pytest.mark.parametrize("together", [True, False])
@pytest.mark.parametrize("shipping", [8.0, 0.0])
async def test_change_fund_after_two_lines_go_back_unevenly_moves_what_each_line_left(
        client, session, auth, shipping, together):
    """Two lines of 120 on one named unrestricted fund, shipping of 8 (4 a line), both received.
    All 10 of the first line and 5 of the 10 of the second go back, in one return or in two:
    the second line keeps 60 of goods and 2 of shipping in stock, and 4 and 2 of shipping are
    spent. Change fund on the first line then moves the 4 its own goods left spent and nothing
    of the second line's; with no shipping the first line holds nothing, so nothing moves."""
    import uuid

    from test_change_fund import _change_doc, _issued_import, _state
    from test_receipt_accounting import _receive

    f = await _setup(client, auth)
    doc, beads, wire = f"doc:IMP-{uuid.uuid4().hex[:8]}", f"A-{uuid.uuid4().hex[:6]}", f"B-{uuid.uuid4().hex[:6]}"
    record = _issued_import(doc, [
        {**_line(None, name, 120), "sku": sku, "quantity": 10, "unit_price": 12.0, "receive_as": "stock"}
        for name, sku in (("Beads", beads), ("Wire", wire))])
    record["data"].update(doc_type="bill", contact_id="supplier:1", shipping=shipping, total=240.0 + shipping,
                          amount_outstanding=240.0 + shipping)
    r = await client.post("/docs/import/batch", headers=auth["headers"], json={
        "records": [record], "fund_choices": {"records": {doc: f["U1"]}}})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    for index, sku, name in ((0, beads, "Beads"), (1, wire, "Wire")):
        r = await _receive(client, auth, doc, {"po_line_index": index, "sku": sku, "name": name, "quantity_received": 10})
        assert r.status_code == 200, r.text
    state = await _state(session, auth, doc)
    lots = {(await _state(session, auth, lot))["sku"]: lot for lot in state["received_item_ids"]}
    back = [{"item_id": lots[beads], "quantity_returned": 10}, {"item_id": lots[wire], "quantity_returned": 5}]
    for items in ([back] if together else [[item] for item in back]):
        r = await client.post(f"/docs/{doc}/return-items", headers=auth["headers"], json={"items": items})
        assert r.status_code == 200, r.text
    accounts = ("1130-FRT", "1130-P", "6970")
    held = {("1130-P", "U1"): 62.0, ("6970", "U1"): 6.0} if shipping else {("1130-P", "U1"): 60.0}
    assert await _held_by_fund(session, auth, f, *accounts) == held
    r = await _change_doc(client, session, auth, doc, lines={state["line_items"][0]["line_id"]: f["U2"]})
    if shipping:
        assert r.status_code == 200, r.text
        held = {("1130-P", "U1"): 62.0, ("6970", "U1"): 2.0, ("6970", "U2"): 4.0}
    else:
        assert r.status_code == 422 and r.json()["detail"]["message_key"] == "posting.fund.change_moves_nothing", r.text
    assert await _held_by_fund(session, auth, f, *accounts) == held


async def test_a_part_receipt_takes_its_own_lines_shipping_out_of_its_own_fund(client, session, auth):
    """Shipping of 7 on a bill of 120 on a named unrestricted fund and 50 on no fund is shared
    4.94 and 2.06. Receiving 4 of the 10 funded units takes 1.98 of the fund's shipping into
    the fund's stock and leaves the shipping of the line on no fund where it was; the rest of
    the funded line takes the fund's other 2.96; the line on no fund then takes its own 2.06."""
    import uuid

    from test_cost_restatement import _state
    from test_landed_cost_structural import _undo
    from test_receipt_accounting import _doc, _finalize, _receive, _return

    f = await _setup(client, auth)
    beads, wire = f"A-{uuid.uuid4().hex[:6]}", f"B-{uuid.uuid4().hex[:6]}"
    doc = await _doc(client, auth, "bill", [
        {"sku": beads, "name": "Beads", "quantity": 10, "unit_price": 12.0, "fund_id": f["U1"]},
        {"sku": wire, "name": "Wire", "quantity": 5, "unit_price": 10.0}], shipping=7.0)
    await _finalize(client, auth, doc)
    steps = (
        (0, beads, "Beads", 4, {("1130-FRT", "U1"): 2.96, ("1130-FRT", None): 2.06,
                                ("1130-P", "U1"): 121.98, ("1130-P", None): 50.0}),
        (0, beads, "Beads", 6, {("1130-FRT", None): 2.06, ("1130-P", "U1"): 124.94, ("1130-P", None): 50.0}),
        (1, wire, "Wire", 5, {("1130-P", "U1"): 124.94, ("1130-P", None): 52.06}),
    )
    for index, sku, name, qty, held in steps:
        r = await _receive(client, auth, doc, {"po_line_index": index, "sku": sku, "name": name, "quantity_received": qty})
        assert r.status_code == 200, r.text
        assert await _held_by_fund(session, auth, f, "1130-FRT", "1130-P") == held, (name, qty)
    # The receipts undone put each line's shipping back where it waited, in its own fund, and
    # the goods received again take it as before.
    assert (await _undo(client, auth, doc)).status_code == 200
    assert await _held_by_fund(session, auth, f, "1130-FRT", "1130-P") == {
        ("1130-FRT", "U1"): 4.94, ("1130-FRT", None): 2.06, ("1130-P", "U1"): 120.0, ("1130-P", None): 50.0}
    for index, sku, name, qty, held in steps:
        r = await _receive(client, auth, doc, {"po_line_index": index, "sku": sku, "name": name, "quantity_received": qty})
        assert r.status_code == 200, r.text
        assert await _held_by_fund(session, auth, f, "1130-FRT", "1130-P") == held, (name, qty)
    # Each parcel sent back takes its own line's shipping off stock in its own line's fund.
    parcels = {}
    for lot in (await _state(session, auth, doc))["received_item_ids"]:
        parcels.setdefault((await _state(session, auth, lot))["sku"], lot)
    held = {("1130-P", "U1"): 124.94, ("1130-P", None): 52.06}
    for lot, qty, change in ((parcels[beads], 4, {("1130-P", "U1"): 74.96, ("6970", "U1"): 1.98}),
                             (parcels[wire], 5, {("1130-P", None): 0, ("6970", None): 2.06})):
        r = await _return(client, auth, doc, lot, qty)
        assert r.status_code == 200, r.text
        held = {k: v for k, v in {**held, **change}.items() if v}
        assert await _held_by_fund(session, auth, f, "1130-FRT", "1130-P", "6970") == held, qty


async def test_shipping_parked_on_a_service_lines_fund_goes_into_stock_on_that_fund(client, session, auth):
    """A bill for 10 at 12 on one fund and a service of 80 on another, shipping of 10. The bill
    parks the shipping by fund (6 and 4) and only the goods can take it into stock. Receiving 4
    units takes 4 from the goods' own fund; receiving the other 6 takes that fund's last 2 and
    the 4 parked on the service's fund, which goes into stock on the service's fund. Nothing
    waits on either fund and each fund still owes the supplier what the bill charged it. The
    goods sent back take the shipping off stock in the fund that holds it there."""
    import uuid

    from test_cost_restatement import _state
    from test_receipt_accounting import _doc, _finalize, _receive, _return

    f = await _setup(client, auth)
    beads = f"A-{uuid.uuid4().hex[:6]}"
    doc = await _doc(client, auth, "bill", [
        {"sku": beads, "name": "Beads", "quantity": 10, "unit_price": 12.0, "fund_id": f["U1"]},
        {"name": "Handling service", "quantity": 1, "unit_price": 80.0, "fund_id": f["U2"]}], shipping=10.0)
    await _finalize(client, auth, doc)
    accounts = ("1130-FRT", "1130-P", "2110")
    owed = {("2110", "U1"): -126.0, ("2110", "U2"): -84.0}
    assert await _held_by_fund(session, auth, f, *accounts) == {
        ("1130-FRT", "U1"): 6.0, ("1130-FRT", "U2"): 4.0, ("1130-P", "U1"): 120.0, **owed}
    for qty, held in (
        (4, {("1130-FRT", "U1"): 2.0, ("1130-FRT", "U2"): 4.0, ("1130-P", "U1"): 124.0}),
        (6, {("1130-P", "U1"): 126.0, ("1130-P", "U2"): 4.0}),
    ):
        r = await _receive(client, auth, doc, {"po_line_index": 0, "sku": beads, "name": "Beads",
                                               "quantity_received": qty})
        assert r.status_code == 200, r.text
        assert await _held_by_fund(session, auth, f, *accounts) == {**held, **owed}
    for lot in (await _state(session, auth, doc))["received_item_ids"]:
        r = await _return(client, auth, doc, lot, float((await _state(session, auth, lot))["quantity"]))
        assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, "1130-FRT", "1130-P", "6970") == {
        ("6970", "U1"): 6.0, ("6970", "U2"): 4.0}


@pytest.mark.parametrize("changed", [0, 1])
async def test_change_fund_after_a_receipt_moves_each_lines_parked_shipping_with_what_drew_it(
        client, session, auth, changed):
    """An imported bill on one fund for 10 at 12 and a service of 80, shipping of 10: the bill
    parks 6 of it for the goods and 4 for the service, and the receipt of the goods takes all
    10 into stock. Change fund on either line afterwards moves that line's parked shipping
    together with the part of the receipt that used it: nothing waits on either fund, the 4
    the service parked is in stock on the service's fund (as when the funds differ before the
    receipt) and each fund owes the supplier what the bill charged its line."""
    import uuid

    from test_change_fund import _change_doc, _issued_import, _state
    from test_receipt_accounting import _receive

    f = await _setup(client, auth)
    doc, beads = f"doc:IMP-{uuid.uuid4().hex[:8]}", f"A-{uuid.uuid4().hex[:6]}"
    record = _issued_import(doc, [
        {**_line(None, "Beads", 120), "sku": beads, "quantity": 10, "unit_price": 12.0, "receive_as": "stock"},
        {**_line(None, "Handling service", 80), "quantity": 1, "unit_price": 80.0}])
    record["data"].update(doc_type="bill", contact_id="supplier:1", shipping=10.0, total=210.0, amount_outstanding=210.0)
    r = await client.post("/docs/import/batch", headers=auth["headers"], json={
        "records": [record], "fund_choices": {"records": {doc: f["U1"]}}})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    accounts = ("1130-FRT", "1130-P", "2110")
    r = await _receive(client, auth, doc, {"po_line_index": 0, "sku": beads, "name": "Beads", "quantity_received": 10})
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, *accounts) == {("1130-P", "U1"): 130.0, ("2110", "U1"): -210.0}
    line = (await _state(session, auth, doc))["line_items"][changed]["line_id"]
    r = await _change_doc(client, session, auth, doc, lines={line: f["U2"]})
    assert r.status_code == 200, r.text
    goods, service = ("U2", "U1") if changed == 0 else ("U1", "U2")
    assert await _held_by_fund(session, auth, f, *accounts) == {
        ("1130-P", goods): 126.0, ("1130-P", service): 4.0, ("2110", goods): -126.0, ("2110", service): -84.0}


async def test_a_moved_lot_takes_its_own_lines_shipping_in_its_own_lines_fund(client, session, auth):
    """An order adds 70 on a named unrestricted fund to one lot and 30 on no fund to another, with
    shipping of 7 shared 4.90 and 2.10. Finalized after its goods came in, each lot's shipping
    stands in its own line's fund, and moving the fund's lot moves its 74.90 in the fund and
    nothing of the other line's."""
    from test_older_stock_placement import _move, _older_company, _startup
    from test_posting_roles_lots import _new_inventory_account
    from test_receipt_accounting import _doc, _finalize, _receive

    f = await _setup(client, auth)
    funded, plain = await _older_company(session, client, auth, [100.0, 100.0])
    await _startup(session)
    doc = await _doc(client, auth, "purchase_order", [
        {"item_id": funded, "name": "Lot", "quantity": 5, "unit_price": 14.0, "fund_id": f["U1"]},
        {"item_id": plain, "name": "Lot", "quantity": 5, "unit_price": 6.0}], shipping=7.0)
    for index, lot in enumerate((funded, plain)):
        r = await _receive(client, auth, doc, {"po_line_index": index, "item_id": lot, "name": "Lot", "quantity_received": 5})
        assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    assert await _held_by_fund(session, auth, f, "1130-FRT", "1130-OB", "1131") == {
        ("1130-OB", "U1"): 74.9, ("1130-OB", None): 232.1}
    r = await _move(client, auth, [funded], await _new_inventory_account(client, auth))
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, "1130-FRT", "1130-OB", "1131") == {
        ("1131", "U1"): 74.9, ("1131", None): 100.0, ("1130-OB", None): 132.1}


async def test_a_migrated_invoice_taxed_on_two_accounts_holds_all_its_tax_on_one_fund(client, session):
    """A migrated invoice can hold tax on two tax accounts, but never on two funds: Change fund
    on one of its lines moves nothing and is refused, Change fund on the document moves both
    tax accounts together, and a linked credit note takes tax back inside that fund."""
    import uuid
    from decimal import Decimal

    from test_helpers import make_authed_token
    from test_posting_roles_migration_sinks import _PROVENANCE, _SOURCE_CHART, _import_chart, _staged_context, _via

    from celerp.importers.schema import CIFContact, CIFDocument, CIFLineItem, CIFLineTax
    from celerp.models.projections import Projection
    from celerp.services.account_roles import current_settings, role_map
    from celerp.services.posting_readiness import apply_choices, readiness
    from migration_support import posting_choices_from

    context = await _staged_context(session)
    await _import_chart(context, [*_SOURCE_CHART, ("pst-out", "221", "PST payable", "liability", "tax")])
    contact = CIFContact(**_PROVENANCE, source_type="Customer", source_external_id="party-1", name="Harbor", roles=["customer"])
    assert (await _via(context, "contacts", [contact])).errors == []
    doc = CIFDocument(
        **_PROVENANCE, source_type="SalesInvoice", source_external_id="inv-1", doc_type="invoice",
        status="awaiting_payment", contact_external_id="party-1", ref="INV-1", issue_date="2026-01-04",
        total=Decimal("220"), amount_paid=Decimal("0"), amount_outstanding=Decimal("220"),
        line_items=[
            CIFLineItem(description="a", account_external_id="sales", quantity=Decimal("1"), unit_price=Decimal("100"),
                        total_price=Decimal("100"), taxes=[CIFLineTax(tax_account_external_id="vat-out", amount=Decimal("10"))]),
            CIFLineItem(description="b", account_external_id="sales", quantity=Decimal("1"), unit_price=Decimal("100"),
                        total_price=Decimal("100"), taxes=[CIFLineTax(tax_account_external_id="pst-out", amount=Decimal("10"))])])
    result = await _via(context, "documents", [doc])
    assert result.errors == [], result.errors
    if not role_map(await current_settings(session, context.company_id)):
        await apply_choices(session, context.company_id, posting_choices_from(await readiness(session, context.company_id) or []))
    from celerp.models.company import Company
    company = await session.get(Company, context.company_id)
    company.is_migration_staged, company.is_active = False, True  # the move finished
    await session.commit()
    inv = result.mappings[0].target_entity_id
    token = await make_authed_token(session, str(context.user_id), str(context.company_id), "admin")
    auth = {"headers": {"Authorization": f"Bearer {token}"}, "company_id": context.company_id, "user_id": context.user_id}
    from celerp.services.account_roles import set_role
    r = await client.post("/accounting/accounts", headers=auth["headers"], json={"code": "330", "name": "Restricted", "account_type": "equity"})
    assert r.status_code == 200, r.text
    await set_role(session, context.company_id, "restricted_net_assets", "330")
    await session.commit()
    f = await _setup(client, auth)
    state = (await session.get(Projection, (context.company_id, inv), populate_existing=True)).state
    r = await client.get(f"/docs/{inv}", headers=auth["headers"])
    assert r.status_code == 200, r.text
    line_ids = [li.get("line_id") for li in state["line_items"]]
    r = await client.post(f"/docs/{inv}/change-fund", headers=auth["headers"], json={
        "expected_version": r.json().get("version"), "request_key": uuid.uuid4().hex, "reason": "Grant",
        "lines": {line_ids[0]: f["U1"]}})
    assert r.status_code == 422 and "posting.fund.change_moves_nothing" in r.text
    v = (await client.get(f"/docs/{inv}", headers=auth["headers"])).json().get("version")
    r = await client.post(f"/docs/{inv}/change-fund", headers=auth["headers"], json={
        "expected_version": v, "request_key": uuid.uuid4().hex, "reason": "Grant", "document": f["U1"]})
    assert r.status_code == 200, r.text
    cells = await _held_by_fund(session, auth, f, "220", "221")
    assert cells == {("220", "U1"): -10.0, ("221", "U1"): -10.0}
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "credit_note", "original_doc_id": inv, "ref_id": "CN-1",
        "line_items": [{"name": "back", "quantity": 1, "unit_price": 50.0, "source_line_id": line_ids[0]}],
        "subtotal": 50.0, "tax": 5.0, "total": 55.0})
    assert r.status_code == 200, r.text
    r = await client.post(f"/docs/{r.json()['id']}/finalize", headers=auth["headers"])
    assert r.status_code == 200, r.text
    cells = await _held_by_fund(session, auth, f, "220", "221")
    assert {fund for _, fund in cells} == {"U1"} and sum(cells.values()) == -15.0


async def test_a_funded_purchase_with_shipping_sold_in_full_leaves_stock_at_zero_and_no_shipping_waiting(
        client, session, auth):
    """A bill for 10 at 12 on a named unrestricted fund and 5 at 10 on no fund, shipping of 7. The
    bill books the goods and parks the shipping by fund (4.94 and 2.06). Receiving the line on no fund first takes
    its 2.06 from no fund and leaves the fund's 4.94 waiting; receiving the funded line takes
    that, so nothing waits on any fund and each fund's stock holds its goods with their
    shipping. Selling every unit takes the stock account to zero and leaves no shipping waiting
    on any fund."""
    import uuid

    from test_cost_restatement import _state
    from test_posting_roles_merge import _sell
    from test_receipt_accounting import _doc, _finalize, _receive

    f = await _setup(client, auth)
    beads, wire = f"A-{uuid.uuid4().hex[:6]}", f"B-{uuid.uuid4().hex[:6]}"
    doc = await _doc(client, auth, "bill", [
        {"sku": beads, "name": "Beads", "quantity": 10, "unit_price": 12.0, "fund_id": f["U1"]},
        {"sku": wire, "name": "Wire", "quantity": 5, "unit_price": 10.0}], shipping=7.0)
    await _finalize(client, auth, doc)
    accounts = ("1130-FRT", "1130-P", "2110")
    owed = {("2110", "U1"): -124.94, ("2110", None): -52.06}
    r = await _receive(client, auth, doc, {"po_line_index": 1, "sku": wire, "name": "Wire", "quantity_received": 5})
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, *accounts) == {
        ("1130-FRT", "U1"): 4.94, ("1130-P", "U1"): 120.0, ("1130-P", None): 52.06, **owed}
    r = await _receive(client, auth, doc, {"po_line_index": 0, "sku": beads, "name": "Beads", "quantity_received": 10})
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, *accounts) == {
        ("1130-P", "U1"): 124.94, ("1130-P", None): 52.06, **owed}
    for lot in (await _state(session, auth, doc))["received_item_ids"]:
        await _sell(client, auth, lot, (await _state(session, auth, lot))["quantity"])
    held = await _held_by_fund(session, auth, f, *accounts)
    assert not [cell for cell in held if cell[0] == "1130-FRT"]
    assert round(sum(amount for (account, _), amount in held.items() if account == "1130-P"), 2) == 0
    assert {cell: amount for cell, amount in held.items() if cell[0] == "2110"} == owed
