# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BSL-1.1
"""A bill's receipts draw its landed cost off the entry standing for the bill now, whichever
generation of it that is: the original, the copy an unvoid posted, or the copy Change fund
posted. Each receipt credits the clearing account the standing entry debited (never today's
default for the kind), and a draw past what that entry still holds is refused by name.

Initial conditions per test: a fresh company with the seeded chart (1130-FRT the freight
clearing account), a bill for 3 units with freight, finalized.
"""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from fastapi import HTTPException

from test_bill_money_to_the_cent import _goods
from test_cost_restatement import _state
from test_money_partition_oracle import _net
from test_money_stock_and_contact_invariants import _auth_company
from test_posting_roles_landed import _clearing_account, _remap_freight
from test_receipt_accounting import _doc, _finalize, _receive

pytestmark = pytest.mark.asyncio

FREIGHT = Decimal("100000000000000.10")


async def _bill(client, session, auth) -> tuple[str, str]:
    bill = await _doc(client, auth, "bill", [_goods(10.0, 3)], shipping=float(FREIGHT))
    await _finalize(client, auth, bill)
    return bill, (await _state(session, auth, bill))["line_items"][0]["sku"]


async def _void_unvoid(client, auth, bill: str) -> None:
    for step in ("void", "unvoid"):
        r = await client.post(f"/docs/{bill}/{step}", headers=auth["headers"], json={})
        assert r.status_code == 200, (step, r.text)


async def _receives_off_the_standing_entry(client, session, auth, bill: str, sku: str) -> None:
    """Receipts of 1 then 2 credit 1130-FRT and only it, all of the freight and no more, and
    a draw of one cent more is refused by name; a clearing account opened as the kind's new
    default since is never touched."""
    from celerp.services import auto_je
    from celerp.services.account_roles import current_settings

    other = await _clearing_account(client, auth)
    await _remap_freight(session, auth, other)
    before = await _net(session, auth["company_id"], "1130-FRT", other)
    for n in (1, 2):
        r = await _receive(client, auth, bill, {"po_line_index": 0, "sku": sku, "name": "Beads",
                                                "quantity_received": n})
        assert r.status_code == 200, r.text
    books = await _net(session, auth["company_id"], "1130-FRT", other)
    assert books["1130-FRT"] == before["1130-FRT"] - FREIGHT, books
    assert books[other] == before[other], books
    with pytest.raises(HTTPException) as refused:
        await auto_je._clearing_lines(session, auth["company_id"], bill,
                                      await current_settings(session, auth["company_id"]),
                                      {None: {"freight": Decimal("0.01")}}, "USD")
    assert refused.value.detail["message_key"] == "landed.err_clearing_overdrawn", refused.value.detail


async def test_a_bill_voided_and_restored_receives_off_its_restored_entry(client, session):
    from celerp.services.auto_je import current_entry

    auth = await _auth_company(session)
    bill, sku = await _bill(client, session, auth)
    await _void_unvoid(client, auth, bill)
    assert await current_entry(session, auth["company_id"], f"je:auto:{bill}:bill") == \
        f"je:auto:{bill}:bill:unvoid:1"
    await _void_unvoid(client, auth, bill)
    assert await current_entry(session, auth["company_id"], f"je:auto:{bill}:bill") == \
        f"je:auto:{bill}:bill:unvoid:2"
    await _receives_off_the_standing_entry(client, session, auth, bill, sku)


async def test_a_bill_receives_off_its_entry_after_the_clearing_default_changes(client, session):
    auth = await _auth_company(session)
    bill, sku = await _bill(client, session, auth)
    await _receives_off_the_standing_entry(client, session, auth, bill, sku)


async def test_a_bill_whose_fund_changed_receives_off_the_copy(client, session, auth):
    from income_books import _issued_import, _line
    from test_change_fund import _change_doc
    from test_fund_movements import _setup

    from celerp.services.auto_je import current_entry

    f = await _setup(client, auth)
    bill = f"doc:IMP-{uuid.uuid4().hex[:8]}"
    goods = _goods(10.0, 3)
    # The supplies line is what Change fund moves; the goods and their freight ride along.
    record = _issued_import(bill, [_line(None, "Beads", 30.0, sku=goods["sku"], quantity=3, unit_price=10.0),
                                   {**_line(None, "Supplies", 5.0), "receive_as": "expense"}])
    total = 35.0 + float(FREIGHT)
    record["data"].update(doc_type="bill", contact_id="supplier:1", shipping=float(FREIGHT), total=total,
                          amount_outstanding=total)
    r = await client.post("/docs/import/batch", headers=auth["headers"], json={
        "records": [record], "fund_choices": {"records": {bill: "unrestricted"}}})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    entry = f"je:auto:{bill}:bill"
    assert (await _state(session, auth, entry) or {}).get("status") == "posted"
    r = await _change_doc(client, session, auth, bill, document=f["U1"])
    assert r.status_code == 200, r.text
    assert await current_entry(session, auth["company_id"], entry) != entry
    await _receives_off_the_standing_entry(client, session, auth, bill, goods["sku"])
