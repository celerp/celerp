# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Goods sent back to the supplier of a bill that withholds tax: the return takes off accounts
payable what the bill put there (its total less the tax withheld) and takes back the same share of
the withheld tax owed to the tax office. A bill of 140.00 with 12% input tax and 2% withheld puts
154.00 on accounts payable and 2.80 on withheld tax payable."""
import uuid

import pytest

from l10n_b_support import zz_company
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_money_support import SUPPLIER, code, codes, doc, finalized, get, ok, pay, post, roles, unbalanced_entries
from test_l10n_tax_returns import _box, _file, _issued, _prepare, day, end, line, period
from test_receipt_accounting import _receive, _return


@pytest.mark.parametrize("returned, payable, withheld", [(10, 0.0, 0.0), (5, -77.0, -1.4)])
async def test_a_return_to_a_supplier_settles_what_the_bill_put_on_payable(client, session, zz_modules, returned,
                                                                         payable, withheld):
    auth = await zz_company(client, session, "zzPH", "USD")
    buy = await codes(client, auth, [
        code("Input VAT 12", 12, "purchase", report_tags=["ph_input_vat"]),
        code("WHT buy 2", 2, "purchase", "withholding", withholding_point="document",
             report_tags=["ph_input_vat"])], "purchase")
    sku = f"RW-{uuid.uuid4().hex[:6]}"
    before = await roles(session, auth)

    def moved(now: dict, role: str) -> float:
        return round(now.get(role, 0) - before.get(role, 0), 2)

    bill = await _issued(client, auth, "bill", [{**line(140.0, buy["Input VAT 12"]["id"], buy["WHT buy 2"]["id"]),
                                                 "sku": sku, "name": "Beads", "quantity": 10, "unit_price": 14.0}],
                         day(0))
    issued = await roles(session, auth)
    assert (moved(issued, "payable"), moved(issued, "tax_withheld_payable")) == (-154.0, -2.8)
    ok(await _receive(client, auth, bill["id"], {"po_line_index": 0, "sku": sku, "name": "Beads",
                                                 "quantity_received": 10}))
    received = (await get(client, auth, bill["id"]))["received_item_ids"][0]
    ok(await _return(client, auth, bill["id"], received, returned))

    after = await roles(session, auth)
    assert (moved(after, "payable"), moved(after, "tax_withheld_payable")) == (payable, withheld)
    # The bill owes what is left on accounts payable, so a return never leaves the supplier owing
    # the withheld tax back.
    assert float((await get(client, auth, bill["id"]))["amount_outstanding"]) == -payable
    assert await unbalanced_entries(session, auth) == []


async def test_a_reverted_bill_takes_back_the_withheld_tax_its_return_took_off(client, session, zz_modules):
    """A bill going back to its purchase order takes its withheld tax off the books; what a return
    already took off withheld tax payable goes back with it, so the account holds nothing for it."""
    auth = await zz_company(client, session, "zzPH", "USD")
    buy = await codes(client, auth, [
        code("Input VAT 12", 12, "purchase", report_tags=["ph_input_vat"]),
        code("WHT buy 2", 2, "purchase", "withholding", withholding_point="document",
             report_tags=["ph_input_vat"])], "purchase")
    sku = f"RW-{uuid.uuid4().hex[:6]}"
    before = await roles(session, auth)
    order = await doc(client, auth, "purchase_order", [
        {**line(140.0, buy["Input VAT 12"]["id"], buy["WHT buy 2"]["id"]),
         "sku": sku, "name": "Beads", "quantity": 10, "unit_price": 14.0}], issue_date=day(0), contact_id=SUPPLIER)
    ok(await _receive(client, auth, order, {"po_line_index": 0, "sku": sku, "name": "Beads",
                                                  "quantity_received": 10}))
    bill = await finalized(client, auth, order)
    held = await roles(session, auth)
    assert round(held.get("tax_withheld_payable", 0) - before.get("tax_withheld_payable", 0), 2) == -2.8
    received = (await get(client, auth, bill["id"]))["received_item_ids"][0]
    ok(await _return(client, auth, bill["id"], received, 10))
    ok(await client.post(f"/docs/{bill['id']}/revert-to-draft", headers=auth["headers"], json={}))
    assert (await get(client, auth, bill["id"]))["doc_type"] == "purchase_order"

    after = await roles(session, auth)
    assert round(after.get("tax_withheld_payable", 0) - before.get("tax_withheld_payable", 0), 2) == 0.0
    assert round(after.get("tax_input", 0) - before.get("tax_input", 0), 2) == 0.0
    assert await unbalanced_entries(session, auth) == []


# Below: the tax return lists the withheld tax the books hold, whatever moved it. Box 45A holds
# input tax, 32A and 31A the withheld tax of the codes tagged for them.

_BOXES = {"32A": "ph_exempt", "31A": "ph_output_vat"}


async def _withholding(client, session, *names: str, side: str = "purchase", point: str = "document"):
    """A company with a 12% tax and a 2% withholding code per box named, in that box."""
    auth = await zz_company(client, session, "zzPH", "USD")
    saved = await codes(client, auth, [
        code("VAT 12", 12, side, report_tags=["ph_input_vat"]),
        *(code(f"WHT {box}", 2, side, "withholding", withholding_point=point, report_tags=[_BOXES[box]])
          for box in names)], side)
    return auth, {name.removeprefix("WHT "): row["id"] for name, row in saved.items()}


async def _received_bill(client, auth, on: str, *taxes: tuple[str, ...], order: bool = False, **fields):
    """A bill of ten units at 14.00 per line, each line under its own ``taxes``, all received; made
    from a purchase order with ``order``. Its id and its received items, by line."""
    skus = [f"RW-{uuid.uuid4().hex[:6]}" for _ in taxes]
    lines = [{**line(140.0, *ids), "sku": sku, "name": "Beads", "quantity": 10, "unit_price": 14.0}
             for sku, ids in zip(skus, taxes)]
    goods = [{"po_line_index": n, "sku": sku, "name": "Beads", "quantity_received": 10} for n, sku in enumerate(skus)]
    if order:
        bill = await doc(client, auth, "purchase_order", lines, issue_date=on, contact_id=SUPPLIER, **fields)
        ok(await _receive(client, auth, bill, *goods))
        await finalized(client, auth, bill)
    else:
        bill = (await _issued(client, auth, "bill", lines, on, **fields))["id"]
        ok(await _receive(client, auth, bill, *goods))
    return bill, (await get(client, auth, bill))["received_item_ids"]


async def _returns(client, session, auth, *boxes: str, role: str = "tax_withheld_payable") -> list[list[tuple[float, float]]]:
    """Each box of the last quarter's return and of this one's, as (base, tax). The tax of the
    boxes together is what the books moved on the withheld tax account in that quarter."""
    from celerp.services.account_roles import line_has_role
    from celerp.services.ledger_rows import journal_rows

    out = []
    for n in (-1, 0):
        ret = await _prepare(client, auth, "2550Q", period("zzPH", n))
        session.expire_all()
        rows = await journal_rows(session, auth["company_id"], days=(day(n, 0), end(n)))
        booked = sum(float(e.get("credit") or 0) - float(e.get("debit") or 0) for _, entry, _ in rows
                     for e in entry.get("entries") or [] if line_has_role({}, e, role))
        found = [_box(ret, box) for box in boxes]
        booked = booked if role == "tax_withheld_payable" else -booked
        assert round(sum(tax for _, tax in found), 2) == round(booked, 2), (n, found, booked)
        out.append(found)
    return out


@pytest.mark.parametrize("quarter", [0, -1], ids=["same quarter", "later quarter"])
@pytest.mark.parametrize("parts, base, tax", [((10,), 140.0, 2.8), ((5,), 70.0, 1.4), ((5, 5), 140.0, 2.8)],
                         ids=["full", "half", "two steps"])
async def test_supplier_return_reverses_document_withholding_in_tax_return(
        client, session, zz_modules, quarter, parts, base, tax):
    """Goods sent back take the bill's withheld tax off the return of the quarter they go back in,
    with the same share of its base; the bill stays listed in its own quarter."""
    auth, c = await _withholding(client, session, "32A")
    bill, [item] = await _received_bill(client, auth, day(quarter, 1), (c["VAT 12"], c["32A"]))
    for quantity in parts:
        ok(await _return(client, auth, bill, item, quantity))
    listed = await _returns(client, session, auth, "32A")
    if quarter == 0:
        assert listed == [[(0.0, 0.0)], [(round(140.0 - base, 2), round(2.8 - tax, 2))]]
    else:
        assert listed == [[(140.0, 2.8)], [(-base, -tax)]]


async def test_uneven_returns_of_a_foreign_bill_leave_no_withholding_behind(client, session, zz_modules):
    """At 1.16 the 2.80 withheld is 3.25. Three uneven returns take it off to the cent."""
    auth, c = await _withholding(client, session, "32A")
    bill, [item] = await _received_bill(client, auth, day(-1, 1), (c["VAT 12"], c["32A"]),
                                        currency="EUR", conversion_rate=1.16)
    for quantity in (3, 3, 4):
        ok(await _return(client, auth, bill, item, quantity))
    [[issued], [back]] = await _returns(client, session, auth, "32A")
    assert issued == (162.4, 3.25) and back == (-162.4, -3.25)


async def test_a_return_takes_withholding_back_from_every_code_that_withheld(client, session, zz_modules):
    """The books take back a share of what the whole bill withheld, so each code that withheld
    gives its share, whichever line the goods were on. A line under no withholding gives none."""
    auth, c = await _withholding(client, session, "32A", "31A")
    bill, items = await _received_bill(client, auth, day(-1, 1), (c["VAT 12"], c["32A"]), (c["VAT 12"], c["31A"]),
                                       (c["VAT 12"],))
    ok(await client.post(f"/docs/{bill}/return-items", headers=auth["headers"], json={
        "items": [{"item_id": item, "quantity_returned": 5} for item in items]}))
    assert await _returns(client, session, auth, "32A", "31A") == [
        [(140.0, 2.8), (140.0, 2.8)], [(-70.0, -1.4), (-70.0, -1.4)]]


async def test_a_return_on_a_bill_with_withholding_alone_is_in_the_tax_return(client, session, zz_modules):
    """A bill that charges no input tax still gives its withheld tax back in the return."""
    auth, c = await _withholding(client, session, "32A")
    bill, [item] = await _received_bill(client, auth, day(-1, 1), (c["32A"],))
    ok(await _return(client, auth, bill, item, 5))
    assert await _returns(client, session, auth, "32A") == [[(140.0, 2.8)], [(-70.0, -1.4)]]


async def test_a_supplier_return_undone_puts_the_withholding_back(client, session, zz_modules):
    auth, c = await _withholding(client, session, "32A")
    bill, [item] = await _received_bill(client, auth, day(-1, 1), (c["VAT 12"], c["32A"]))
    ok(await pay(client, auth, bill, 154.0, date=day(-1, 5)))
    back = ok(await _return(client, auth, bill, item, 5))
    assert await _returns(client, session, auth, "32A") == [[(140.0, 2.8)], [(-70.0, -1.4)]]
    ok(await post(client, auth, f"/docs/{back['supplier_credit_doc_id']}/void", {}))
    assert await _returns(client, session, auth, "32A") == [[(140.0, 2.8)], [(0.0, 0.0)]]


async def test_a_bill_back_to_its_order_leaves_no_withholding_in_the_returns(client, session, zz_modules):
    """A bill whose goods all went back returns to its purchase order, and neither quarter lists any
    of its withheld tax."""
    auth, c = await _withholding(client, session, "32A")
    bill, [item] = await _received_bill(client, auth, day(-1, 1), (c["VAT 12"], c["32A"]), order=True)
    ok(await _return(client, auth, bill, item, 10))
    ok(await client.post(f"/docs/{bill}/revert-to-draft", headers=auth["headers"], json={}))
    assert await _returns(client, session, auth, "32A") == [[(0.0, 0.0)], [(0.0, 0.0)]]


async def test_a_return_after_filing_leaves_the_filed_figures(client, session, zz_modules):
    auth, c = await _withholding(client, session, "32A")
    bill, [item] = await _received_bill(client, auth, day(-1, 1), (c["VAT 12"], c["32A"]))
    ret = await _prepare(client, auth, "2550Q", period("zzPH"))
    assert (await _file(client, auth, "2550Q", period("zzPH"), ret["digest"])).status_code == 200
    ok(await _return(client, auth, bill, item, 5))
    assert (await _prepare(client, auth, "2550Q", period("zzPH")))["digest"] == ret["digest"]
    assert await _returns(client, session, auth, "32A") == [[(140.0, 2.8)], [(-70.0, -1.4)]]


async def test_a_credit_note_takes_its_own_withholding_off_the_return(client, session, zz_modules):
    """On the sales side goods come back on a credit note, a document of its own: it lists the
    withheld tax its lines state, on its own day."""
    auth, c = await _withholding(client, session, "32A", side="sales")
    inv = await _issued(client, auth, "invoice", [line(140.0, c["VAT 12"], c["32A"])], day(-1, 1))
    await _issued(client, auth, "credit_note", [line(70.0, c["VAT 12"], c["32A"])], day(0, 1), original_doc_id=inv["id"])
    assert await _returns(client, session, auth, "32A", role="tax_withheld_credit") == [[(140.0, 2.8)], [(-70.0, -1.4)]]


async def test_a_return_leaves_the_tax_withheld_at_payment(client, session, zz_modules):
    """Tax withheld when a bill is paid belongs to the payment: goods sent back later give none of
    it back in the books, so the return keeps it too."""
    auth, c = await _withholding(client, session, "32A", point="payment")
    bill, [item] = await _received_bill(client, auth, day(-1, 1), (c["VAT 12"], c["32A"]))
    ok(await pay(client, auth, bill, 154.0, [{"code_id": c["32A"], "amount": 2.8}], date=day(-1, 5)))
    ok(await _return(client, auth, bill, item, 5))
    assert await _returns(client, session, auth, "32A") == [[(140.0, 2.8)], [(0.0, 0.0)]]
