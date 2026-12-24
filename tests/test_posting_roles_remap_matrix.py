# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Remapping a posting role twice never disturbs what already happened.

Each role is exercised through a full state-transition matrix: recognize on
account A, remap the role to account B, settle or reverse the A-era object
(it must still use A), recognize a new object (it must use B), then remap
back to A and prove the B-era object's own settlement, reversal, or
consumption still uses B while anything recognized after the remap back uses
A again. A statement of account and a credit-note application are checked
the same way: history from every era adds up, and a reversal always returns
to the account its own object was recognized on.

Landed-cost clearing is covered by test_posting_roles_landed.py and is not
repeated here.
"""
from __future__ import annotations

import uuid

import pytest

from celerp.services.account_roles import set_role
from test_cost_restatement import _state
from test_money_stock_and_contact_invariants import _account_net
from test_posting_roles_lots import _credits, _lot, _new_inventory_account, _sell
from test_posting_roles_lots import _remap as _remap_inventory_opening


async def _account(client, auth, code: str, account_type: str, parent_code: str | None = None) -> None:
    body = {"code": code, "name": f"Account {code}", "account_type": account_type}
    if parent_code:
        body["parent_code"] = parent_code
    r = await client.post("/accounting/accounts", headers=auth["headers"], json=body)
    assert r.status_code == 200, r.text


async def _remap(session, auth, role: str, code: str) -> None:
    await set_role(session, auth["company_id"], role, code)
    await session.commit()


async def _invoice(client, auth, total: float, **extra) -> str:
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "line_items": [{"name": "Service", "quantity": 1, "unit_price": total}],
        "total": total, **extra,
    })
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    r = await client.post(f"/docs/{doc_id}/finalize", headers=auth["headers"])
    assert r.status_code == 200, r.text
    return doc_id


async def _bill(client, auth, total: float) -> str:
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "bill", "line_items": [{"name": "Rent", "quantity": 1, "unit_price": total,
                                            "receive_as": "expense"}], "total": total,
    })
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    r = await client.post(f"/docs/{doc_id}/finalize", headers=auth["headers"])
    assert r.status_code == 200, r.text
    return doc_id


async def _pay(client, auth, doc_id: str, amount: float, **extra):
    return await client.post(f"/docs/{doc_id}/payment", headers=auth["headers"], json={
        "amount": amount, "payment_date": "2026-03-02", "bank_account": "1111", **extra})


async def _void_payment(client, auth, doc_id: str, payment_index: int):
    r = await client.post(f"/docs/{doc_id}/void-payment", headers=auth["headers"], json={"payment_index": payment_index})
    assert r.status_code == 200, r.text


async def _void(client, auth, doc_id: str):
    r = await client.post(f"/docs/{doc_id}/void", headers=auth["headers"], json={"reason": "test"})
    assert r.status_code == 200, r.text


async def _contact(client, auth) -> str:
    r = await client.post("/crm/contacts", headers=auth["headers"], json={"name": "Cust", "contact_type": "customer"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _cogs_debit(je: dict) -> dict[str, float]:
    """The COGS debits of an entry, by account."""
    return {e["account"]: e["debit"] for e in je["entries"] if "cogs" in (e.get("account_roles") or [])}


@pytest.mark.asyncio
async def test_a_receivable_settles_and_resettles_on_each_eras_own_account_through_two_remaps(session, client, auth):
    cid = auth["company_id"]
    # 1. Recognize on A (the seeded receivable, 1120).
    inv_a = await _invoice(client, auth, 100.0)
    je = await _state(session, auth, f"je:auto:{inv_a}:fin")
    assert {e["account"] for e in je["entries"] if "receivable" in (e.get("account_roles") or [])} == {"1120"}

    # 2. Remap receivable to B.
    await _account(client, auth, "1121", "asset", "1100")
    await _remap(session, auth, "receivable", "1121")

    # 3. Settle, then reverse, the A-era invoice: it must still clear on A.
    assert (await _pay(client, auth, inv_a, 100.0)).status_code == 200
    assert await _account_net(session, cid, "1120") == 0.0
    assert await _account_net(session, cid, "1121") == 0.0
    await _void_payment(client, auth, inv_a, 0)
    assert await _account_net(session, cid, "1120") == 100.0
    assert await _account_net(session, cid, "1121") == 0.0

    # 4. A new invoice now recognizes on B.
    inv_b = await _invoice(client, auth, 40.0)
    je = await _state(session, auth, f"je:auto:{inv_b}:fin")
    assert {e["account"] for e in je["entries"] if "receivable" in (e.get("account_roles") or [])} == {"1121"}

    # 5. The split holds: the unpaid A-era invoice on A, the new one on B.
    assert await _account_net(session, cid, "1120") == 100.0
    assert await _account_net(session, cid, "1121") == 40.0

    # 6. Remap back to A. The B-era invoice still settles and reverses on B.
    await _remap(session, auth, "receivable", "1120")
    assert (await _pay(client, auth, inv_b, 40.0)).status_code == 200
    assert await _account_net(session, cid, "1121") == 0.0
    assert await _account_net(session, cid, "1120") == 100.0
    await _void_payment(client, auth, inv_b, 0)
    assert await _account_net(session, cid, "1121") == 40.0
    assert await _account_net(session, cid, "1120") == 100.0
    # A new invoice recognized after the remap back lands on A again.
    inv_c = await _invoice(client, auth, 25.0)
    je = await _state(session, auth, f"je:auto:{inv_c}:fin")
    assert {e["account"] for e in je["entries"] if "receivable" in (e.get("account_roles") or [])} == {"1120"}
    assert await _account_net(session, cid, "1120") == 125.0
    assert await _account_net(session, cid, "1121") == 40.0


@pytest.mark.asyncio
async def test_a_payable_settles_and_resettles_on_each_eras_own_account_through_two_remaps(session, client, auth):
    cid = auth["company_id"]
    # 1. Recognize on A (the seeded payable, 2110).
    bill_a = await _bill(client, auth, 100.0)
    je = await _state(session, auth, f"je:auto:{bill_a}:bill")
    assert {e["account"] for e in je["entries"] if "payable" in (e.get("account_roles") or [])} == {"2110"}

    # 2. Remap payable to B.
    await _account(client, auth, "2111", "liability", "2100")
    await _remap(session, auth, "payable", "2111")

    # 3. Settle, then reverse, the A-era bill: it must still clear on A.
    assert (await _pay(client, auth, bill_a, 100.0)).status_code == 200
    assert await _account_net(session, cid, "2110") == 0.0
    assert await _account_net(session, cid, "2111") == 0.0
    await _void_payment(client, auth, bill_a, 0)
    assert await _account_net(session, cid, "2110") == -100.0
    assert await _account_net(session, cid, "2111") == 0.0

    # 4. A new bill now recognizes on B.
    bill_b = await _bill(client, auth, 60.0)
    je = await _state(session, auth, f"je:auto:{bill_b}:bill")
    assert {e["account"] for e in je["entries"] if "payable" in (e.get("account_roles") or [])} == {"2111"}

    # 5. The split holds: the unpaid A-era bill on A, the new one on B.
    assert await _account_net(session, cid, "2110") == -100.0
    assert await _account_net(session, cid, "2111") == -60.0

    # 6. Remap back to A. The B-era bill still settles and reverses on B.
    await _remap(session, auth, "payable", "2110")
    assert (await _pay(client, auth, bill_b, 60.0)).status_code == 200
    assert await _account_net(session, cid, "2111") == 0.0
    assert await _account_net(session, cid, "2110") == -100.0
    await _void_payment(client, auth, bill_b, 0)
    assert await _account_net(session, cid, "2111") == -60.0
    assert await _account_net(session, cid, "2110") == -100.0
    # A new bill recognized after the remap back lands on A again.
    bill_c = await _bill(client, auth, 25.0)
    je = await _state(session, auth, f"je:auto:{bill_c}:bill")
    assert {e["account"] for e in je["entries"] if "payable" in (e.get("account_roles") or [])} == {"2110"}
    assert await _account_net(session, cid, "2110") == -125.0
    assert await _account_net(session, cid, "2111") == -60.0


@pytest.mark.asyncio
async def test_a_lot_relieves_and_rebuys_on_each_eras_own_inventory_account_through_two_remaps(session, client, auth):
    # 1. A lot entered on A (the seeded inventory_opening account, 1130-OB).
    lot_a = await _lot(client, auth, 30.0)
    assert (await _state(session, auth, lot_a))["inventory_account_code"] == "1130-OB"

    # 2. Remap inventory_opening to B.
    await _remap_inventory_opening(session, auth, await _new_inventory_account(client, auth, "1131"))

    # 3. Selling the A-era lot relieves it on A, not B.
    inv1 = await _sell(client, auth, (lot_a, 1))
    je1 = await _state(session, auth, f"je:auto:{inv1}:fin")
    assert _credits(je1) == {"1130-OB": 30.0}

    # 4. A new lot entered now is booked on B.
    lot_b = await _lot(client, auth, 12.0)
    assert (await _state(session, auth, lot_b))["inventory_account_code"] == "1131"

    # 5. Both eras' lots keep their own account.
    assert (await _state(session, auth, lot_a))["inventory_account_code"] == "1130-OB"
    assert (await _state(session, auth, lot_b))["inventory_account_code"] == "1131"

    # 6. Remap back to A. Selling the B-era lot still relieves it on B.
    await _remap_inventory_opening(session, auth, "1130-OB")
    inv2 = await _sell(client, auth, (lot_b, 1))
    je2 = await _state(session, auth, f"je:auto:{inv2}:fin")
    assert _credits(je2) == {"1131": 12.0}
    # A lot entered after the remap back is booked on A again.
    lot_c = await _lot(client, auth, 8.0)
    assert (await _state(session, auth, lot_c))["inventory_account_code"] == "1130-OB"


@pytest.mark.asyncio
async def test_an_invoices_cogs_stays_on_its_own_account_through_two_cogs_remaps(session, client, auth):
    cid = auth["company_id"]
    # 1. A sale recognizes COGS on A (the seeded cogs account, 5100).
    lot1 = await _lot(client, auth, 30.0)
    inv1 = await _sell(client, auth, (lot1, 1))
    je1 = await _state(session, auth, f"je:auto:{inv1}:fin")
    assert _cogs_debit(je1) == {"5100": 30.0}
    assert await _account_net(session, cid, "5100") == 30.0

    # 2. Remap cogs to B.
    await _account(client, auth, "5101", "cogs", "5000")
    await _remap(session, auth, "cogs", "5101")

    # 3. Voiding the A-era invoice leaves its COGS line naming A, unchanged.
    await _void(client, auth, inv1)
    je1 = await _state(session, auth, f"je:auto:{inv1}:fin")
    assert je1["status"] == "void"
    assert _cogs_debit(je1) == {"5100": 30.0}
    assert await _account_net(session, cid, "5100") == 0.0
    assert await _account_net(session, cid, "5101") == 0.0

    # 4. A new sale now recognizes COGS on B.
    lot2 = await _lot(client, auth, 20.0)
    inv2 = await _sell(client, auth, (lot2, 1))
    je2 = await _state(session, auth, f"je:auto:{inv2}:fin")
    assert _cogs_debit(je2) == {"5101": 20.0}
    assert await _account_net(session, cid, "5101") == 20.0
    assert await _account_net(session, cid, "5100") == 0.0

    # 5. The voided A-era invoice's own line still names A after the new B-era sale.
    je1 = await _state(session, auth, f"je:auto:{inv1}:fin")
    assert _cogs_debit(je1) == {"5100": 30.0}

    # 6. Remap back to A. Voiding the B-era invoice leaves its COGS line naming B.
    await _remap(session, auth, "cogs", "5100")
    await _void(client, auth, inv2)
    je2 = await _state(session, auth, f"je:auto:{inv2}:fin")
    assert je2["status"] == "void"
    assert _cogs_debit(je2) == {"5101": 20.0}
    assert await _account_net(session, cid, "5101") == 0.0
    assert await _account_net(session, cid, "5100") == 0.0
    # A sale recognized after the remap back posts COGS on A again.
    lot3 = await _lot(client, auth, 15.0)
    inv3 = await _sell(client, auth, (lot3, 1))
    je3 = await _state(session, auth, f"je:auto:{inv3}:fin")
    assert _cogs_debit(je3) == {"5100": 15.0}
    assert await _account_net(session, cid, "5100") == 15.0
    assert await _account_net(session, cid, "5101") == 0.0


@pytest.mark.asyncio
async def test_an_exchange_gain_reverses_on_its_own_account_through_two_fx_gain_remaps(session, client, auth):
    cid = auth["company_id"]
    # 1. An exchange gain on settlement posts on A.
    await _account(client, auth, "4910", "revenue")
    await _remap(session, auth, "fx_gain", "4910")
    inv1 = await _invoice(client, auth, 100.0, currency="EUR", conversion_rate=1.1)
    assert (await _pay(client, auth, inv1, 100.0, conversion_rate=1.2)).status_code == 200
    assert await _account_net(session, cid, "4910") == -10.0

    # 2. Remap fx_gain to B.
    await _account(client, auth, "4920", "revenue")
    await _remap(session, auth, "fx_gain", "4920")

    # 3. Voiding the A-era payment reverses the gain on A, not B.
    await _void_payment(client, auth, inv1, 0)
    assert await _account_net(session, cid, "4910") == 0.0
    assert await _account_net(session, cid, "4920") == 0.0

    # 4. A new settlement now posts its gain on B.
    inv2 = await _invoice(client, auth, 100.0, currency="EUR", conversion_rate=1.1)
    assert (await _pay(client, auth, inv2, 100.0, conversion_rate=1.2)).status_code == 200
    assert await _account_net(session, cid, "4920") == -10.0
    assert await _account_net(session, cid, "4910") == 0.0

    # 5. (verified above: each era's gain sits on its own account.)

    # 6. Remap back to A. Voiding the B-era payment reverses the gain on B.
    await _remap(session, auth, "fx_gain", "4910")
    await _void_payment(client, auth, inv2, 0)
    assert await _account_net(session, cid, "4920") == 0.0
    assert await _account_net(session, cid, "4910") == 0.0
    # A settlement after the remap back posts its gain on A again.
    inv3 = await _invoice(client, auth, 100.0, currency="EUR", conversion_rate=1.1)
    assert (await _pay(client, auth, inv3, 100.0, conversion_rate=1.2)).status_code == 200
    assert await _account_net(session, cid, "4910") == -10.0
    assert await _account_net(session, cid, "4920") == 0.0


@pytest.mark.asyncio
async def test_a_statement_of_account_totals_every_receivable_era_including_the_return_to_the_first(session, client, auth):
    await _account(client, auth, "1121", "asset", "1100")
    contact = await _contact(client, auth)
    await _invoice(client, auth, 100.0, contact_id=contact, issue_date="2026-01-05")
    await _remap(session, auth, "receivable", "1121")
    await _invoice(client, auth, 40.0, contact_id=contact, issue_date="2026-02-05")
    await _remap(session, auth, "receivable", "1120")
    await _invoice(client, auth, 25.0, contact_id=contact, issue_date="2026-03-05")

    r = await client.get(f"/accounting/soa/{contact}", headers=auth["headers"])
    assert r.status_code == 200, r.text
    soa = r.json()
    assert [row["debit"] for row in soa["rows"]] == ["100.00", "40.00", "25.00"]
    assert soa["closing_balance"] == "165.00"


@pytest.mark.asyncio
async def test_a_credit_note_application_and_its_unapply_clear_on_the_invoices_own_receivable_account(session, client, auth):
    cid = auth["company_id"]
    contact = await _contact(client, auth)
    inv = await _invoice(client, auth, 100.0, contact_id=contact)
    # The credit is held from an earlier sale the customer paid in full, so all of it is
    # left to apply.
    earlier = await _invoice(client, auth, 40.0, contact_id=contact)
    assert (await _pay(client, auth, earlier, 40.0)).status_code == 200

    # Remap receivable to B after the invoices are already recognized on A.
    await _account(client, auth, "1121", "asset", "1100")
    await _remap(session, auth, "receivable", "1121")

    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "credit_note", "original_doc_id": earlier, "contact_id": contact,
        "line_items": [{"name": "CN", "quantity": 1, "unit_price": 40.0, "line_total": 40.0}], "total": 40.0,
    })
    assert r.status_code == 200, r.text
    cn = r.json()["id"]
    r = await client.post(f"/docs/{cn}/finalize", headers=auth["headers"])
    assert r.status_code == 200, r.text

    r = await client.post(f"/docs/{cn}/apply-to-invoice", headers=auth["headers"], json={
        "target_doc_id": inv, "amount": 40.0, "date": "2026-02-01",
    })
    assert r.status_code == 200, r.text

    # The credit note credits the receivable its invoice was recognized on (1120), not
    # the account the role points at now. Both legs of the application land on that same
    # account, so the application nets to zero there and 1121 is never touched: 1120
    # carries the 60.00 still owed.
    je = await _state(session, auth, f"je:auto:{inv}:cnapply:{cn}:0")
    assert {(e["account"], e["debit"], e["credit"]) for e in je["entries"]} == {
        ("1120", 0.0, 40.0), ("1120", 40.0, 0.0),
    }
    assert await _account_net(session, cid, "1120") == 60.0
    assert await _account_net(session, cid, "1121") == 0.0
    doc = (await client.get(f"/docs/{inv}", headers=auth["headers"])).json()
    assert doc["amount_paid"] == 40.0
    assert doc["amount_outstanding"] == 60.0

    # Unapply: the reversal clears the same original account, even though receivable
    # now points at B.
    await _void_payment(client, auth, inv, 0)
    je = await _state(session, auth, f"je:auto:{inv}:cnapply:{cn}:0")
    assert je["status"] == "void"
    assert {(e["account"], e["debit"], e["credit"]) for e in je["entries"]} == {
        ("1120", 0.0, 40.0), ("1120", 40.0, 0.0),
    }
    # The credit note stays issued, unapplied: 1120 carries the invoice less the credit
    # the customer still holds.
    assert await _account_net(session, cid, "1120") == 60.0
    assert await _account_net(session, cid, "1121") == 0.0
    doc = (await client.get(f"/docs/{inv}", headers=auth["headers"])).json()
    assert doc["amount_paid"] == 0.0
    assert doc["amount_outstanding"] == 100.0


# ── A cost of sales reversal after a cogs remap ─────────────────────────────
# Every producer that trues up or takes back a cost of sales already posted puts it on the
# account that posting booked it on (rule V), never on what cogs maps to by then. Each case
# sets up the sale before the remap and returns the step after it, with the books it ends at.

async def _posted_gross(session, company_id, code: str) -> float:
    """Every debit and credit the posted entries put on account ``code``."""
    from sqlalchemy import select

    from celerp.models.projections import Projection

    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "journal_entry"))).scalars().all()
    return round(sum(float(e.get("debit") or 0) + float(e.get("credit") or 0)
                     for r in rows if (r.state or {}).get("status") == "posted"
                     for e in r.state.get("entries") or [] if e.get("account") == code), 2)


def test_an_amount_goes_over_the_accounts_it_was_booked_on_in_their_proportions_either_way():
    """The primitive every cost of sales reversal posts through: a true-up and a take back split
    over the booked accounts by what each holds, to the cent, and a single account takes it all."""
    from decimal import Decimal

    from celerp.services.auto_je import split_on_weights

    booked = {"5100": Decimal("30"), "5101": Decimal("10")}
    assert split_on_weights(booked, Decimal("4.01"), "USD") == [("5100", Decimal("3.01")), ("5101", Decimal("1.00"))]
    assert split_on_weights(booked, Decimal("-4.01"), "USD") == [("5100", Decimal("-3.01")), ("5101", Decimal("-1.00"))]
    assert split_on_weights(booked, Decimal("0.004"), "USD") == []
    assert split_on_weights({"5100": Decimal(1)}, Decimal("0.33"), "USD") == [("5100", Decimal("0.33"))]


async def _new_cogs(client, session, auth) -> None:
    await _account(client, auth, "5101", "cogs", "5000")
    await _remap(session, auth, "cogs", "5101")


async def _credit_note(client, auth, doc: str, sku: str, qty: float, unit_price: float) -> str:
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "credit_note", "original_doc_id": doc, "ref_id": f"CN-{uuid.uuid4().hex[:6]}",
        "line_items": [{"sku": sku, "name": "Lot", "quantity": qty, "unit_price": unit_price}],
        "total": qty * unit_price})
    assert r.status_code == 200, r.text
    cn = r.json()["id"]
    assert (await client.post(f"/docs/{cn}/finalize", headers=auth["headers"])).status_code == 200
    return cn


async def _receive_return(client, auth, cn: str, sku: str, lot: str, qty: float) -> None:
    r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
        "items": [{"sku": sku, "item_id": lot, "quantity": qty}], "idempotency_key": f"ret-{uuid.uuid4()}"})
    assert r.status_code == 200, r.text


async def _cost_restated(client, session, auth):
    """A sold lot's cost corrected: the sale's cost of sales is trued up (create_for_doc_cogs_adjustment)."""
    from test_cost_restatement import _item, _sell as _sell_shipped, _set_cost

    lot = await _item(client, auth, 30.0)
    await _sell_shipped(client, session, auth, lot)

    async def act():
        r = await _set_cost(client, auth, lot, 40.0)
        assert r.status_code == 200, r.text
    return act, {"5100": 40.0, "5101": 0.0}


async def _return_received(client, session, auth):
    """Goods a customer returns: their cost comes back off cost of sales (create_for_return_received)."""
    from test_cost_restatement import _item, _sell as _sell_shipped

    lot = await _item(client, auth, 30.0)
    doc = await _sell_shipped(client, session, auth, lot)
    sku = (await _state(session, auth, lot))["sku"]
    cn = await _credit_note(client, auth, doc, sku, 1, 500.0)

    async def act():
        await _receive_return(client, auth, cn, sku, lot, 1)
    return act, {"5100": 0.0, "5101": 0.0}


async def _cost_moved(client, session, auth):
    """A lot one invoice set aside shipped on another: its cost moves off the first (create_for_cost_moves)."""
    from test_cost_follows_goods import _invoice as _invoice_lots, _lots, _ship

    sku, [lot] = await _lots(client, auth, 40.0)
    await _invoice_lots(client, auth, [(lot, sku, 1)])

    async def act():
        other = await _invoice_lots(client, auth, [(lot, sku, 1)])
        await _ship(client, auth, other, lot)
    return act, {"5100": 0.0, "5101": 40.0}


async def _consigned_return_bought(client, session, auth):
    """Consigned goods a customer returned, then bought: the payable the return recognized is cleared
    against cost of sales (create_for_consigned_return_bought)."""
    from test_consignment_in_sale import _consign, _sell as _sell_consigned

    consignment, lot = await _consign(client, session, auth, cost_price=4.0)
    doc = await _sell_consigned(client, session, auth, lot)
    sku = (await _state(session, auth, lot))["sku"]
    cn = await _credit_note(client, auth, doc, sku, 2, 40.0)
    await _receive_return(client, auth, cn, sku, lot, 2)

    async def act():
        r = await client.post(f"/docs/{consignment}/convert", headers=auth["headers"])
        assert r.status_code == 200, r.text
    return act, {"5100": 0.0, "5101": 0.0}


async def _landed_left(client, session, auth):
    """An order's bill taken back after a sale and a return: the landed cost the sale expensed comes
    back off cost of sales (void_landed_capitalisation)."""
    from test_landed_cost_pools import _post
    from test_landed_cost_structural import _counted_lot
    from test_receipt_accounting import _return

    lot, doc, _ = await _counted_lot(client, session, auth)
    sale = await _sell(client, auth, (lot, 1))
    r = await client.post(f"/docs/{sale}/fulfill-lines", headers=auth["headers"], json={"line_entity_ids": [lot]})
    assert r.status_code == 200, r.text
    r = await _return(client, auth, doc, lot, 2)
    assert r.status_code == 200, r.text

    async def act():
        r = await _post(client, auth, doc, "revert-to-draft")
        assert r.status_code == 200, r.text
    return act, {"5100": 0.34, "5101": 0.0}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [_cost_restated, _return_received, _cost_moved, _consigned_return_bought,
                                  _landed_left], ids=lambda c: c.__name__.strip("_"))
async def test_a_cost_of_sales_taken_back_or_trued_up_after_a_cogs_remap_lands_where_the_sale_booked_it(
        session, client, auth, case):
    from stock_books import assert_settled

    act, books = await case(client, session, auth)
    await _new_cogs(client, session, auth)
    await act()
    cid = auth["company_id"]
    assert {code: await _account_net(session, cid, code) for code in books} == books
    # No residue on the new account: nothing lands there but a cost of sales first recognized after the remap.
    assert await _posted_gross(session, cid, "5101") == books["5101"]
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_goods_shipped_through_another_invoice_come_back_off_the_account_their_cost_moved_onto(
        session, client, auth):
    """One invoice set a lot aside and another shipped it, so its cost moved to the shipper on the
    cost of sales account of the day. After cost of sales moves to a new account the customer
    returns the lot: its cost comes back off the account the move put it on, and the new account
    is never touched."""
    from stock_books import assert_settled
    from test_cost_follows_goods import _invoice as _invoice_lots, _lots, _ship

    cid = auth["company_id"]
    sku, [lot] = await _lots(client, auth, 40.0)
    await _invoice_lots(client, auth, [(lot, sku, 1)])
    shipper = await _invoice_lots(client, auth, [(lot, sku, 1)])
    await _ship(client, auth, shipper, lot)
    assert await _account_net(session, cid, "5100") == 40.0
    await _new_cogs(client, session, auth)
    cn = await _credit_note(client, auth, shipper, sku, 1, 40.0)
    await _receive_return(client, auth, cn, sku, lot, 1)
    assert (await _account_net(session, cid, "5100"), await _posted_gross(session, cid, "5101")) == (0.0, 0.0)
    await assert_settled(client, session, auth)


@pytest.mark.parametrize("booked, piece", [
    ({"5100": "2.00", "5101": "1.00"}, "1.00"), ({"5100": "0.01", "5101": "0.01"}, "0.01"),
    ({"5100": "1.00", "5101": "1.00", "5102": "1.00"}, "0.50"), ({"5100": "0.67", "5101": "0.33"}, "0.25"),
])
def test_take_backs_in_pieces_return_each_booked_account_exactly_what_it_holds(booked, piece):
    """Cost of sales booked on several accounts and taken back in equal pieces, each piece split
    over what still stands: no account ever goes below nothing and the pieces together take
    back exactly what each held."""
    from decimal import Decimal

    from celerp.services.auto_je import split_on_weights

    standing = {code: Decimal(v) for code, v in booked.items()}
    for _ in range(int(sum(standing.values()) / Decimal(piece))):
        for code, share in split_on_weights({c: v for c, v in standing.items() if v > 0}, -Decimal(piece), "USD"):
            standing[code] += share
            assert standing[code] >= 0
    assert set(standing.values()) == {Decimal(0)}


@pytest.mark.asyncio
async def test_a_sales_cost_of_sales_stands_at_what_its_returns_left_of_it(session, client, auth):
    """An invoice ships two lots costing 40 each and a credit note receives one back: the
    invoice's cost of sales stands at 40, the return (posted under the note) counted, and at
    what it booked once everything is back, so a later amount still finds its account."""
    from decimal import Decimal

    from celerp.services.account_roles import AccountRole
    from celerp.services.auto_je import booked_role_weights, cogs_legs
    from test_cost_follows_goods import _invoice as _invoice_lots, _lots, _ship

    cid = auth["company_id"]
    sku, lots = await _lots(client, auth, 40.0, 40.0)
    invoice = await _invoice_lots(client, auth, [(lot, sku, 1) for lot in lots])
    for lot in lots:
        await _ship(client, auth, invoice, lot)

    async def standing():
        session.expire_all()
        return await booked_role_weights(session, cid, await cogs_legs(session, cid, [invoice]), AccountRole.COGS)

    assert await standing() == {"5100": Decimal("80")}
    cn = await _credit_note(client, auth, invoice, sku, 2, 40.0)
    await _receive_return(client, auth, cn, sku, lots[0], 1)
    assert await standing() == {"5100": Decimal("40")}
    await _receive_return(client, auth, cn, sku, lots[1], 1)
    assert await standing() == {"5100": Decimal("80")}
    assert await _account_net(session, cid, "5100") == 0.0


@pytest.mark.asyncio
async def test_landed_cost_two_sales_expensed_comes_back_off_each_sales_own_account_by_what_it_took(
        session, client, auth):
    """A lot of 4 carrying 1.00 of an order's freight (0.25 a unit) sells one unit on an invoice that
    also sells unrelated goods costing 1,000, and one unit on a second invoice after cost of sales
    moved to a new account. The order's bill is then taken back with its two units returned: the
    0.50 the sales expensed comes back 0.25 off each sale's account, whatever else the first
    invoice sold."""
    from test_landed_cost_pools import _post
    from test_landed_cost_structural import _po_into, _seed
    from test_receipt_accounting import _return

    cid = auth["company_id"]
    await _seed(session, auth)
    r = await client.post("/companies/me/locations", headers=auth["headers"],
                          json={"name": f"W-{uuid.uuid4().hex[:4]}", "type": "warehouse"})
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"LCS-{uuid.uuid4().hex[:6]}", "name": "Counted", "quantity": 2, "sell_by": "piece",
        "status": "available", "location_id": r.json()["id"], "cost_total": 1.0})
    assert r.status_code == 200, r.text
    lot = r.json()["id"]
    doc = await _po_into(client, auth, lot, 2, 0.25, shipping=1.0)
    unrelated = await _lot(client, auth, 1000.0)
    first = await _sell(client, auth, (lot, 1), (unrelated, 1))
    r = await client.post(f"/docs/{first}/fulfill-lines", headers=auth["headers"],
                          json={"line_entity_ids": [lot, unrelated]})
    assert r.status_code == 200, r.text
    await _new_cogs(client, session, auth)
    second = await _sell(client, auth, (lot, 1))
    r = await client.post(f"/docs/{second}/fulfill-lines", headers=auth["headers"], json={"line_entity_ids": [lot]})
    assert r.status_code == 200, r.text
    assert (await _account_net(session, cid, "5100"), await _account_net(session, cid, "5101")) == (1000.62, 0.63)
    r = await _return(client, auth, doc, lot, 2)
    assert r.status_code == 200, r.text
    r = await _post(client, auth, doc, "revert-to-draft")
    assert r.status_code == 200, r.text
    assert (await _account_net(session, cid, "5100"), await _account_net(session, cid, "5101")) == (1000.37, 0.38)


async def _landed_lot(client, auth, cost: float) -> str:
    """A counted lot of 2 units costing ``cost`` in all, at a warehouse."""
    r = await client.post("/companies/me/locations", headers=auth["headers"],
                          json={"name": f"W-{uuid.uuid4().hex[:4]}", "type": "warehouse"})
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"LCS-{uuid.uuid4().hex[:6]}", "name": "Counted", "quantity": 2, "sell_by": "piece",
        "status": "available", "location_id": r.json()["id"], "cost_total": cost})
    assert r.status_code == 200, r.text
    return r.json()["id"]


@pytest.mark.asyncio
async def test_landed_cost_the_sales_expensed_comes_back_by_what_each_lot_carried(session, client, auth):
    """An order's freight of 2.04 puts 2.00 on a lot of dear goods (0.50 a unit over its 4 units)
    and 0.04 on a lot of cheap goods (0.01 a unit). One dear unit ships on an invoice that also
    ships goods the order never touched, and one cheap unit ships on a second invoice after cost
    of sales moved to a new account. A third invoice, on a third account, holds a dear unit it has
    not shipped. With two units of each lot returned, the order's bill is taken back: the 0.51 the
    shipped units took comes back 0.50 off the first sale's account and 0.01 off the second's, as
    each lot carried it, and the invoice that shipped nothing gives none."""
    from test_landed_cost_pools import _post
    from test_landed_cost_structural import _seed
    from test_receipt_accounting import _doc, _finalize, _receive, _return

    cid = auth["company_id"]

    async def cost_of_sales() -> tuple[float, float, float]:
        return (await _account_net(session, cid, "5100"), await _account_net(session, cid, "5101"),
                await _account_net(session, cid, "5102"))

    await _seed(session, auth)
    dear, cheap = await _landed_lot(client, auth, 2.0), await _landed_lot(client, auth, 4.0)
    unrelated = await _landed_lot(client, auth, 60.0)
    doc = await _doc(client, auth, "purchase_order", [
        {"item_id": dear, "name": "Lot", "quantity": 2, "unit_price": 100.0},
        {"item_id": cheap, "name": "Lot", "quantity": 2, "unit_price": 2.0}], shipping=2.04)
    for index, lot in enumerate((dear, cheap)):
        r = await _receive(client, auth, doc, {"po_line_index": index, "item_id": lot, "name": "Lot", "quantity_received": 2})
        assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    first = await _sell(client, auth, (dear, 1), (unrelated, 1))
    r = await client.post(f"/docs/{first}/fulfill-lines", headers=auth["headers"], json={"line_entity_ids": [dear, unrelated]})
    assert r.status_code == 200, r.text
    await _new_cogs(client, session, auth)
    second = await _sell(client, auth, (cheap, 1))
    r = await client.post(f"/docs/{second}/fulfill-lines", headers=auth["headers"], json={"line_entity_ids": [cheap]})
    assert r.status_code == 200, r.text
    await _account(client, auth, "5102", "cogs", "5000")
    await _remap(session, auth, "cogs", "5102")
    await _sell(client, auth, (dear, 1))
    assert await cost_of_sales() == (81.0, 2.01, 51.0)
    for lot in (dear, cheap):
        r = await _return(client, auth, doc, lot, 2)
        assert r.status_code == 200, r.text
    held = await cost_of_sales()
    assert held[:2] == (81.0, 2.01)
    r = await _post(client, auth, doc, "revert-to-draft")
    assert r.status_code == 200, r.text
    assert await cost_of_sales() == (80.5, 2.0, held[2])


@pytest.mark.asyncio
@pytest.mark.parametrize("cost, role, old, new, kind, parts", [
    (150.0, "retained_earnings", "3200", "3201", "equity", (10,)),
    (150.0, "retained_earnings", "3200", "3201", "equity", (4, 6)),
    (90.0, "retained_earnings", "3200", "3201", "equity", (10,)),
    (90.0, "retained_earnings", "3200", "3201", "equity", (4, 6)),
])
async def test_goods_sent_back_take_a_cost_correction_back_off_the_account_it_was_booked_on(
        session, client, auth, cost, role, old, new, kind, parts):
    """A parcel billed at 120 had its cost corrected up or down (booked on the retained earnings
    account of the day, since the goods were still held). After that role moves to a new account every unit goes back to the supplier, whole or in
    parts: the correction comes back off the account it was booked on and the new account is never
    touched."""
    from test_supplier_return_settles_bill import _restated_bill, _send_back

    cid = auth["company_id"]
    doc, line_id, parcel = await _restated_bill(client, session, auth, from_order=False, cost=cost)
    assert abs(await _account_net(session, cid, old)) == 30.0
    await _account(client, auth, new, kind)
    await _remap(session, auth, role, new)
    # The role moves once more before any goods go back: no later account is touched either.
    await _account(client, auth, f"{new}9", kind)
    await _remap(session, auth, role, f"{new}9")
    for qty in parts:
        r = await _send_back(client, auth, doc, line_id, parcel, qty, "line")
        assert r.status_code == 200, r.text
    assert (await _account_net(session, cid, old), await _posted_gross(session, cid, new),
            await _posted_gross(session, cid, f"{new}9")) == (0.0, 0.0, 0.0)


# ── Tax taken back after a tax role remap ───────────────────────────────────
_VAT = {"doc_taxes": [{"code": "VAT", "rate": 7.0, "order": 1, "is_compound": False, "label": "VAT"}]}


async def _taxed_invoice_credited(client, session, auth):
    """An invoice of 100 plus 7 tax, credited in full after the output tax role moved."""
    inv = await _invoice(client, auth, 100.0, **_VAT)

    async def act():
        r = await client.post("/docs", headers=auth["headers"], json={
            "doc_type": "credit_note", "original_doc_id": inv, "ref_id": f"CN-{uuid.uuid4().hex[:6]}",
            "line_items": [{"name": "Service", "quantity": 1, "unit_price": 100.0}], "total": 107.0, **_VAT})
        assert r.status_code == 200, r.text
        r = await client.post(f"/docs/{r.json()['id']}/finalize", headers=auth["headers"])
        assert r.status_code == 200, r.text
    return "tax_output", "liability", act


async def _taxed_invoice_credited_in_two_parts(client, session, auth):
    """An invoice of 100 plus 7 tax, credited in two notes of 50 plus 3.50 after the output tax
    role moved."""
    inv = await _invoice(client, auth, 100.0, **_VAT)

    async def act():
        for _ in range(2):
            r = await client.post("/docs", headers=auth["headers"], json={
                "doc_type": "credit_note", "original_doc_id": inv, "ref_id": f"CN-{uuid.uuid4().hex[:6]}",
                "line_items": [{"name": "Service", "quantity": 1, "unit_price": 50.0}], "total": 53.5, **_VAT})
            assert r.status_code == 200, r.text
            r = await client.post(f"/docs/{r.json()['id']}/finalize", headers=auth["headers"])
            assert r.status_code == 200, r.text
    return "tax_output", "liability", act


async def _taxed_bill_credited(client, session, auth):
    """A bill of 100 plus 7 tax, credited in full by a supplier credit note after the input tax role moved."""
    from test_receipt_accounting import _doc, _finalize

    line = {"name": "Handling", "quantity": 1, "unit_price": 100.0}
    bill = await _doc(client, auth, "bill", [line], **_VAT)
    await _finalize(client, auth, bill)

    async def act():
        await _finalize(client, auth, await _doc(client, auth, "debit_note", [line], original_doc_id=bill, **_VAT))
    return "tax_input", "asset", act


def _bill_line_credited(role, kind, **line):
    """A bill for one line of 100 with no tax, credited in full by a supplier credit note whose
    line names the bill's line, after the role the line was booked for moved."""
    async def case(client, session, auth):
        from test_receipt_accounting import _doc, _finalize

        bill = await _doc(client, auth, "bill", [{"name": "Handling", "quantity": 1, "unit_price": 100.0, **line}])
        await _finalize(client, auth, bill)
        [billed] = (await _state(session, auth, bill))["line_items"]

        async def act():
            await _finalize(client, auth, await _doc(client, auth, "debit_note", [
                {"name": "Handling", "quantity": 1, "unit_price": 100.0, **line, "source_line_id": billed["line_id"]},
            ], original_doc_id=bill))
        return role, kind, act
    case.__name__ = f"_{role}_bill_line_credited"
    return case


async def _taxed_goods_sent_back(client, session, auth):
    """Goods billed at 120 plus tax, every unit sent back to the supplier after the input tax role moved."""
    from test_receipt_accounting import _doc, _finalize, _receive, _return

    sku = f"TAX-{uuid.uuid4().hex[:6]}"
    bill = await _doc(client, auth, "bill", [{"sku": sku, "name": "Beads", "quantity": 10, "unit_price": 12.0}], **_VAT)
    await _finalize(client, auth, bill)
    r = await _receive(client, auth, bill, {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": 10})
    assert r.status_code == 200, r.text
    [parcel] = (await _state(session, auth, bill))["received_item_ids"]

    async def act():
        for qty in (4, 6):
            r = await _return(client, auth, bill, parcel, qty)
            assert r.status_code == 200, r.text
    return "tax_input", "asset", act


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [_taxed_invoice_credited, _taxed_invoice_credited_in_two_parts,
                                  _taxed_bill_credited, _taxed_goods_sent_back,
                                  _bill_line_credited("general_expense", "expense", receive_as="expense"),
                                  _bill_line_credited("fixed_assets", "asset", receive_as="asset")],
                         ids=lambda case: case.__name__.strip("_"))
async def test_tax_taken_back_after_a_tax_role_remap_comes_off_the_account_it_was_booked_on(
        session, client, auth, case):
    """A document's tax is booked on the account the tax role named that day. A credit note, a
    supplier credit note or goods sent back after the role moved take the tax back off that
    account, and the account the role names now is never touched."""
    from celerp.services.account_roles import resolve

    cid = auth["company_id"]
    role, kind, act = await case(client, session, auth)
    old = await resolve(session, cid, role)
    assert await _account_net(session, cid, old) != 0.0
    await _account(client, auth, "9871", kind)
    await _remap(session, auth, role, "9871")
    await act()
    assert (await _account_net(session, cid, old), await _posted_gross(session, cid, "9871")) == (0.0, 0.0)
