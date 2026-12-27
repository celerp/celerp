# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Taxes that change what a document charges: prices that already include the tax, tax on the
shipping charge, reverse charge (the buyer books the tax both ways and pays the supplier only
the price) and perception (an extra charge collected for the tax authority)."""
from __future__ import annotations

import pytest

from tax_money_support import (_account_net, _moved, code, codes, company, doc, finalized, get, line, patch_doc, role_funds, roles)

pytestmark = pytest.mark.asyncio


async def test_inclusive_back_calculation_rounding(client, session):
    auth = await company(session)
    saved = await codes(client, auth, [code("VAT", 7), code("VAT 20", 20)])
    vat = saved["VAT"]["id"]
    pvat = (await codes(client, auth, [code("Input VAT", 7)], "purchase"))["Input VAT"]["id"]

    before = await roles(session, auth)
    one = await doc(client, auth, "invoice", [line(107.0, vat)], prices_include_tax=True)
    issued = await finalized(client, auth, one)
    assert (issued["subtotal"], issued["tax"], issued["total"]) == (100.0, 7.0, 107.0)
    [snap] = issued["line_items"][0]["taxes"]
    assert (snap["inclusive"], snap["base"], snap["amount"]) == (True, 100.0, 7.0)
    after = await roles(session, auth)
    assert _moved(before, after) == {"receivable": 107.0, "sales_revenue": -100.0, "tax_output": -7.0}

    # Each line is back-calculated and rounded on its own: 10.00 holds 0.65 of tax, three times.
    three = await get(client, auth, await doc(client, auth, "invoice", [line(10.0, vat)] * 3,
                                              prices_include_tax=True))
    assert (three["tax"], three["total"]) == (1.95, 30.0)

    # A line tax and a document tax are both charged on the net: 130.00 is 100.00, 20.00 and 10.00,
    # whether the line names a code or holds a bare rate. Half off beside a line without VAT leaves
    # 50.00, 10.00 and 5.00 of it, and 50.00 and 5.00 of the other line.
    levy = {"doc_taxes": [{"code": "Levy", "rate": 10.0}], "prices_include_tax": True}
    for taxed in (line(130.0, saved["VAT 20"]["id"]), {**line(130.0), "tax_rate": 20}):
        both = await get(client, auth, await doc(client, auth, "invoice", [taxed], **levy))
        assert (both["subtotal"], both["tax"], both["total"]) == (100.0, 30.0, 130.0)
        assert [(tax["base"], tax["amount"]) for tax in both["doc_taxes"]] == [(100.0, 10.0)]
    mixed = await get(client, auth, await doc(client, auth, "invoice", [taxed, line(110.0)], discount=120.0, **levy))
    assert (mixed["tax"], mixed["total"], mixed["doc_taxes"][0]["amount"]) == (20.0, 120.0, 10.0)

    bill = await doc(client, auth, "bill", [line(107.0, pvat)], prices_include_tax=True)
    await finalized(client, auth, bill)
    moved = _moved(after, await roles(session, auth))
    assert (moved["payable"], moved["tax_input"]) == (-107.0, 7.0)

    # A price list can hold the flag; a document on it starts with it.
    h = auth["headers"]
    lists = (await client.get("/companies/me/price-lists", headers=h)).json()
    gross = {"name": "Shop", "prices_include_tax": True}
    r = await client.patch("/companies/me/price-lists", headers=h, json={"price_lists": [*lists, gross]})
    assert r.status_code == 200, r.text
    on_list = await get(client, auth, await doc(client, auth, "invoice", [line(50.0, vat)], price_list="Shop"))
    assert on_list["prices_include_tax"] is True

    r = await client.patch("/companies/me/price-lists", headers=h,
                           json={"price_lists": [*lists, {**gross, "prices_include_tax": "yes"}]})
    assert r.status_code == 422, r.text
    r = await patch_doc(client, auth, on_list["id"], "prices_include_tax", "yes")
    assert r.status_code == 422, r.text
    assert (await get(client, auth, on_list["id"]))["prices_include_tax"] is True


async def test_a_customer_on_a_price_list_that_includes_tax_sets_the_flag_unless_chosen(client, session):
    """A customer whose price list holds prices that include tax turns the flag on for a document
    made out to them, unless the document says itself whether its prices include tax."""
    auth = await company(session)
    h = auth["headers"]
    vat = (await codes(client, auth, [code("VAT", 7)]))["VAT"]["id"]
    lists = (await client.get("/companies/me/price-lists", headers=h)).json()
    r = await client.patch("/companies/me/price-lists", headers=h,
                           json={"price_lists": [*lists, {"name": "Shop", "prices_include_tax": True}]})
    assert r.status_code == 200, r.text
    r = await client.post("/crm/contacts", headers=h,
                          json={"name": "Walk-in shop", "contact_type": "customer"})
    assert r.status_code in (200, 201), r.text
    shop = r.json()["id"]
    r = await client.patch(f"/crm/contacts/{shop}", headers=h,
                           json={"fields_changed": {"price_list": {"old": None, "new": "Shop"}}})
    assert r.status_code == 200, r.text

    follows = await get(client, auth, await doc(client, auth, "invoice", [line(107.0, vat)], contact_id=shop))
    assert (follows["price_list"], follows["prices_include_tax"]) == ("Shop", True)
    assert (follows["tax"], follows["total"]) == (7.0, 107.0)
    chosen = await get(client, auth, await doc(client, auth, "invoice", [line(107.0, vat)], contact_id=shop,
                                               prices_include_tax=False))
    assert (chosen["price_list"], chosen["prices_include_tax"]) == ("Shop", False)
    assert (chosen["tax"], chosen["total"]) == (7.49, 114.49)

async def test_inclusive_toggle_then_line_save(client, session):
    """Turning a draft's Prices include tax off and saving a line with the taxes the reloaded
    page holds is accepted, and the stored taxes follow the new flag."""
    auth = await company(session)
    vat = (await codes(client, auth, [code("VAT", 7)]))["VAT"]["id"]
    doc_id = await doc(client, auth, "invoice", [line(107.0, vat)], prices_include_tax=True)
    assert (await patch_doc(client, auth, doc_id, "prices_include_tax", False)).status_code == 200

    reloaded = await get(client, auth, doc_id)
    [snap] = reloaded["line_items"][0]["taxes"]
    assert snap["inclusive"] is False
    lines = [{**reloaded["line_items"][0], "description": "Consulting"}]
    r = await patch_doc(client, auth, doc_id, "line_items", lines)
    assert r.status_code == 200, r.text

    saved = await get(client, auth, doc_id)
    [snap] = saved["line_items"][0]["taxes"]
    assert (snap["inclusive"], snap["base"], snap["amount"]) == (False, 107.0, 7.49)
    assert (saved["subtotal"], saved["tax"], saved["total"]) == (107.0, 7.49, 114.49)


async def test_shipping_taxed_main_supply_code(client, session):
    auth = await company(session)
    saved = await codes(client, auth, [code("VAT", 7), code("Zero", 0, category="zero")])
    vat, zero = saved["VAT"]["id"], saved["Zero"]["id"]
    inv = await get(client, auth, await doc(client, auth, "invoice", [line(100.0, vat)], shipping=10.0))
    [ship] = inv["shipping_taxes"]
    assert (ship["code_id"], ship["rate"], ship["amount"]) == (vat, 7.0, 0.7)
    assert (inv["tax"], inv["total"]) == (7.7, 117.7)

    r = await patch_doc(client, auth, inv["id"], "shipping_taxes", [{"code_id": zero}])
    assert r.status_code == 200, r.text
    changed = await get(client, auth, inv["id"])
    assert (changed["tax"], changed["total"]) == (7.0, 117.0)

    chosen = await get(client, auth, await doc(client, auth, "invoice", [line(107.0, vat)], shipping=10.0,
                                               prices_include_tax=True, shipping_taxes=[{"code_id": zero}]))
    assert [(t["code_id"], t["amount"]) for t in chosen["shipping_taxes"]] == [(zero, 0.0)]
    assert (chosen["tax"], chosen["total"]) == (7.0, 117.0)

    r = await patch_doc(client, auth, inv["id"], "shipping_taxes", [{"code_id": vat}])
    assert r.status_code == 200, r.text
    before = await roles(session, auth)
    await finalized(client, auth, inv["id"])
    assert _moved(before, await roles(session, auth))["tax_output"] == -7.7


@pytest.mark.parametrize("inclusive, goods", [(False, 100.0), (True, 120.0)])
@pytest.mark.parametrize("shipping_code, tax, total", [(None, 20.0, 130.0), ("Zero", 20.0, 130.0), ("VAT", 22.0, 132.0)])
async def test_shipping_taxes_leave_the_header_rate_on_the_goods(client, session, inclusive, goods, shipping_code, tax, total):
    """Goods of 100 at a header rate of 20% charge 20 whatever the shipping of 10 is taxed at."""
    auth = await company(session)
    saved = await codes(client, auth, [code("VAT", 20), code("Zero", 0, category="zero")])
    taxes = [{"code_id": saved[shipping_code]["id"]}] if shipping_code else []
    inv = await get(client, auth, await doc(client, auth, "invoice", [line(goods)], shipping=10.0, tax_rate=20,
                                            prices_include_tax=inclusive, shipping_taxes=taxes))
    assert (inv["subtotal"], inv["tax"], inv["total"]) == (100.0, tax, total)
    r = await patch_doc(client, auth, inv["id"], "shipping", 20.0)
    assert r.status_code == 200, r.text
    again = await get(client, auth, inv["id"])
    assert (again["tax"], again["total"]) == ((24.0, 144.0) if shipping_code == "VAT" else (20.0, 140.0))


async def test_a_document_sent_with_its_totals_computes_each_coded_tax_from_its_line(client, session):
    """A tax named by its code carries no amount of its own: a document created with its totals, as
    a booked received document is, still has each such tax computed from its line, so the lines'
    taxes add up to the document's tax."""
    auth = await company(session)
    vat = (await codes(client, auth, [code("VAT", 7)]))["VAT"]["id"]
    bill = await get(client, auth, await doc(client, auth, "bill", [line(100.0, vat), line(50.0, vat)],
                                             subtotal=150.0, tax=10.5, total=160.5))
    assert [t["amount"] for li in bill["line_items"] for t in li["taxes"]] == [7.0, 3.5]
    assert (bill["tax"], bill["total"]) == (10.5, 160.5)


async def test_shipping_taxes_chosen_at_creation_keep_the_codes_order_and_compounding(client, session):
    """Shipping taxes named by code alone when a document is created take each code's saved
    calculation order and compounding, as a line's taxes do."""
    auth = await company(session)
    saved = await codes(client, auth, [code("VAT", 7), code("Surcharge", 2, is_compound=True, default_order=1)])
    vat, surcharge = saved["VAT"]["id"], saved["Surcharge"]["id"]
    inv = await get(client, auth, await doc(client, auth, "invoice", [line(100.0)], shipping=100.0,
                                            shipping_taxes=[{"code_id": vat}, {"code_id": surcharge}]))
    assert [(t["code_id"], t["order"], t["is_compound"], t["amount"]) for t in inv["shipping_taxes"]] == [
        (vat, 0, False, 7.0), (surcharge, 1, True, 2.14)]
    assert (inv["tax"], inv["total"]) == (9.14, 209.14)


async def test_reverse_charge_posts_output_and_input_balanced(client, session):
    auth = await company(session)
    rc = (await codes(client, auth, [code("Reverse charge", 7, "purchase", "reverse_charge")],
                      "purchase"))["Reverse charge"]["id"]
    before = await roles(session, auth)
    bill = await finalized(client, auth, await doc(client, auth, "bill", [line(100.0, rc)]))
    assert (bill["tax"], bill["total"]) == (0.0, 100.0)
    [snap] = bill["line_items"][0]["taxes"]
    assert (snap["category"], snap["amount"]) == ("reverse_charge", 7.0)
    moved = _moved(before, await roles(session, auth))
    assert (moved["payable"], moved["tax_input"], moved["tax_output"]) == (-100.0, 7.0, -7.0)

    sales_rc = (await codes(client, auth, [code("EU service", 0, "sales", "reverse_charge")]))["EU service"]["id"]
    before = await roles(session, auth)
    sale = await finalized(client, auth, await doc(client, auth, "invoice", [line(100.0, sales_rc)]))
    assert sale["total"] == 100.0
    moved = _moved(before, await roles(session, auth))
    assert moved["receivable"] == 100.0 and "tax_output" not in moved


async def test_reverse_charge_keeps_each_line_fund(client, session):
    """With funds on, a reverse charge bill books the tax both ways in the fund of the line it
    was charged on, and each fund's payable is that fund's lines alone."""
    from test_fund_movements import _setup

    auth = await company(session)
    f = await _setup(client, auth)
    rc = (await codes(client, auth, [code("Reverse charge", 7, "purchase", "reverse_charge")],
                      "purchase"))["Reverse charge"]["id"]
    await finalized(client, auth, await doc(client, auth, "bill", [
        {**line(1000.0, rc), "fund_id": f["R"]}, {**line(500.0, rc), "fund_id": f["U1"]}]))
    assert await role_funds(session, auth, "payable", "tax_input", "tax_output") == {
        ("payable", f["R"]): -1000.0, ("payable", f["U1"]): -500.0,
        ("tax_input", f["R"]): 70.0, ("tax_input", f["U1"]): 35.0,
        ("tax_output", f["R"]): -70.0, ("tax_output", f["U1"]): -35.0}


async def test_perception_added_charge(client, session):
    auth = await company(session)
    cid = auth["company_id"]
    sales = await codes(client, auth, [code("VAT", 7, "sales"),
                                       code("Perception", 3, "sales", "perception", output_account="2140")])
    inv = await finalized(client, auth, await doc(client, auth, "invoice", [
        line(100.0, sales["VAT"]["id"], sales["Perception"]["id"])]))
    assert (inv["tax"], inv["total"]) == (10.0, 110.0)
    assert await _account_net(session, cid, "2140") == -3.0
    moved = _moved({}, await roles(session, auth))
    assert (moved["receivable"], moved["tax_output"]) == (110.0, -7.0)

    purchase = await codes(client, auth, [code("Input VAT", 7, "purchase"),
                                          code("Perception paid", 3, "purchase", "perception", input_account="1140")],
                           "purchase")
    before = await roles(session, auth)
    await finalized(client, auth, await doc(client, auth, "bill", [
        line(100.0, purchase["Input VAT"]["id"], purchase["Perception paid"]["id"])]))
    assert await _account_net(session, cid, "1140") == 3.0
    assert _moved(before, await roles(session, auth))["payable"] == -110.0
