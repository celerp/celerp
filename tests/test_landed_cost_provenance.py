# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BSL-1.1
"""Landed cost leaves stock on the fund that paid for it, as its capitalisation booked it,
never on the fund of the goods line it was spread onto."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select
from test_fund_legs import _held_by_fund, _order_onto_two_stock_accounts, _shipping_into_stock, _summed
from test_fund_movements import _setup
from test_income_accounts import _line

ACCOUNTS = ("1130-FRT", "1130-P", "6970")


async def _bill(client, auth, f: dict, **lines: str) -> tuple[str, str]:
    """An imported bill on fund U1 for 10 at 12 and a service of 80, with shipping of 10;
    ``lines`` gives a line its own choice (``line2="unrestricted"``)."""
    from test_change_fund import _issued_import

    doc, beads = f"doc:IMP-{uuid.uuid4().hex[:8]}", f"A-{uuid.uuid4().hex[:6]}"
    record = _issued_import(doc, [
        {**_line(None, "Beads", 120), "sku": beads, "quantity": 10, "unit_price": 12.0, "receive_as": "stock"},
        {**_line(None, "Handling service", 80), "quantity": 1, "unit_price": 80.0}])
    record["data"].update(doc_type="bill", contact_id="supplier:1", shipping=10.0, total=210.0, amount_outstanding=210.0)
    r = await client.post("/docs/import/batch", headers=auth["headers"], json={
        "records": [record], "fund_choices": {"records": {doc: f["U1"]},
                                              "lines": {f"{doc}:{key[4:]}": choice for key, choice in lines.items()}}})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    return doc, beads


async def _receive_all(client, auth, doc: str, beads: str, quantity: float = 10) -> None:
    from test_receipt_accounting import _receive

    r = await _receive(client, auth, doc, {"po_line_index": 0, "sku": beads, "name": "Beads", "quantity_received": quantity})
    assert r.status_code == 200, r.text


async def _send_back(client, session, auth, doc: str, quantity: float | None = None) -> None:
    from test_change_fund import _state
    from test_receipt_accounting import _return

    for lot in (await _state(session, auth, doc))["received_item_ids"]:
        r = await _return(client, auth, doc, lot, quantity or float((await _state(session, auth, lot))["quantity"]))
        assert r.status_code == 200, r.text


async def _change(client, session, auth, doc: str, index: int, fund: str):
    from test_change_fund import _change_doc, _state

    line = (await _state(session, auth, doc))["line_items"][index]["line_id"]
    r = await _change_doc(client, session, auth, doc, lines={line: fund})
    assert r.status_code == 200, r.text


async def test_shipping_sent_back_follows_the_line_that_paid_for_it_when_that_lines_fund_changes(client, session, auth):
    """120 of goods and a service of 80 on one fund, shipping of 10: the goods take all 10 into
    stock, 6 their own line paid and 4 the service's. All received, all sent back, then only
    the service changes fund: the 6 stays spent on the first fund, the 4 on the fund chosen,
    and neither fund holds anything in stock."""
    f = await _setup(client, auth)
    doc, beads = await _bill(client, auth, f)
    await _receive_all(client, auth, doc, beads)
    await _send_back(client, session, auth, doc)
    assert await _held_by_fund(session, auth, f, *ACCOUNTS) == {("6970", "U1"): 10.0}
    await _change(client, session, auth, doc, 1, f["U2"])
    assert await _held_by_fund(session, auth, f, *ACCOUNTS) == {("6970", "U1"): 6.0, ("6970", "U2"): 4.0}


@pytest.mark.parametrize("when", ["before_receipt", "before_return", "after_return"])
async def test_shipping_sent_back_is_spent_on_the_funds_that_paid_whenever_the_service_changed_fund(
        client, session, auth, when):
    """The same bill with the service moved to another fund before the receipt, between the
    receipt and the return, or after the return: each time 6 is spent on the goods' fund and 4
    on the service's, nothing in stock and nothing waiting. Changing the service back puts all
    10 on the first fund again, and changing it once more the 4 on the other."""
    f = await _setup(client, auth)
    doc, beads = await _bill(client, auth, f)
    steps = {"before_receipt": ("change", "receive", "return"), "before_return": ("receive", "change", "return"),
             "after_return": ("receive", "return", "change")}[when]
    for step in steps:
        if step == "change":
            await _change(client, session, auth, doc, 1, f["U2"])
        elif step == "receive":
            await _receive_all(client, auth, doc, beads)
        else:
            await _send_back(client, session, auth, doc)
    apart = {("6970", "U1"): 6.0, ("6970", "U2"): 4.0}
    assert await _held_by_fund(session, auth, f, *ACCOUNTS) == apart
    await _change(client, session, auth, doc, 1, f["U1"])
    assert await _held_by_fund(session, auth, f, *ACCOUNTS) == {("6970", "U1"): 10.0}
    await _change(client, session, auth, doc, 1, f["U2"])
    assert await _held_by_fund(session, auth, f, *ACCOUNTS) == apart


async def test_half_the_goods_sent_back_take_half_of_what_each_line_paid_for_their_shipping(client, session, auth):
    """Half the goods go back: 3 of the goods line's 6 and 2 of the service's 4 are spent, the
    rest stays in stock, and changing the service's fund moves its 2 spent and its 2 in stock.
    The other half going back leaves 6 and 4 spent and nothing in stock on either fund."""
    f = await _setup(client, auth)
    doc, beads = await _bill(client, auth, f)
    await _receive_all(client, auth, doc, beads)
    await _send_back(client, session, auth, doc, 5)
    assert await _held_by_fund(session, auth, f, *ACCOUNTS) == {("1130-P", "U1"): 65.0, ("6970", "U1"): 5.0}
    await _change(client, session, auth, doc, 1, f["U2"])
    assert await _held_by_fund(session, auth, f, *ACCOUNTS) == {
        ("1130-P", "U1"): 63.0, ("1130-P", "U2"): 2.0, ("6970", "U1"): 3.0, ("6970", "U2"): 2.0}
    await _send_back(client, session, auth, doc, 5)
    assert await _held_by_fund(session, auth, f, *ACCOUNTS) == {("6970", "U1"): 6.0, ("6970", "U2"): 4.0}


@pytest.mark.parametrize("first", [0, 1])
async def test_each_parcel_sent_back_takes_the_shipping_its_own_receipt_took(client, session, auth, first):
    """The goods line pays 6 of the shipping on one fund and the service 4 on another. Four of
    the ten come in and take 4, all of it the goods line's; the other six take the goods line's
    last 2 and the service's 4. Either parcel going back spends what its own receipt took, on
    the funds that paid for it, and leaves the other parcel's in stock as it was."""
    from test_change_fund import _state
    from test_receipt_accounting import _return

    f = await _setup(client, auth)
    doc, beads = await _bill(client, auth, f)
    await _change(client, session, auth, doc, 1, f["U2"])
    await _receive_all(client, auth, doc, beads, 4)
    assert await _held_by_fund(session, auth, f, *ACCOUNTS) == {
        ("1130-FRT", "U1"): 2.0, ("1130-FRT", "U2"): 4.0, ("1130-P", "U1"): 124.0}
    await _receive_all(client, auth, doc, beads, 6)
    assert await _held_by_fund(session, auth, f, *ACCOUNTS) == {("1130-P", "U1"): 126.0, ("1130-P", "U2"): 4.0}
    parcels = (await _state(session, auth, doc))["received_item_ids"]
    assert [float((await _state(session, auth, lot))["quantity"]) for lot in parcels] == [4.0, 6.0]
    after = [{("1130-P", "U1"): 74.0, ("1130-P", "U2"): 4.0, ("6970", "U1"): 4.0},
             {("1130-P", "U1"): 52.0, ("6970", "U1"): 2.0, ("6970", "U2"): 4.0}]
    for lot, quantity, held in ((parcels[n], (4, 6)[n], expected) for n, expected in (
            (first, after[first]), (1 - first, {("6970", "U1"): 6.0, ("6970", "U2"): 4.0}))):
        r = await _return(client, auth, doc, lot, quantity)
        assert r.status_code == 200, r.text
        assert await _held_by_fund(session, auth, f, *ACCOUNTS) == held


async def test_older_stock_moved_to_another_account_keeps_shipping_on_the_fund_that_paid_for_it(client, session, auth):
    """An order adds 70 on one fund to a lot that held 100 on no fund, with a service of 30 on
    another fund and shipping of 10: the lot's shipping is 7 the goods' fund paid and 3 the
    service's. Moving the lot to another stock account moves each fund's part with it, and the
    goods sent back from there leave 7 and 3 spent on the funds that paid and the 100 in place."""
    from test_older_stock_placement import _move, _older_company, _startup
    from test_posting_roles_lots import _new_inventory_account
    from test_receipt_accounting import _doc, _finalize, _receive, _return

    f = await _setup(client, auth)
    [lot] = await _older_company(session, client, auth, [100.0])
    await _startup(session)
    doc = await _doc(client, auth, "purchase_order", [
        {"item_id": lot, "name": "Lot", "quantity": 5, "unit_price": 14.0, "fund_id": f["U1"]},
        {"name": "Handling service", "quantity": 1, "unit_price": 30.0, "fund_id": f["U2"]}], shipping=10.0)
    r = await _receive(client, auth, doc, {"po_line_index": 0, "item_id": lot, "name": "Lot", "quantity_received": 5})
    assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    accounts = ("1130-FRT", "1130-OB", "1131", "6970")
    assert await _held_by_fund(session, auth, f, *accounts) == {
        ("1130-OB", "U1"): 77.0, ("1130-OB", "U2"): 3.0, ("1130-OB", None): 100.0}
    r = await _move(client, auth, [lot], await _new_inventory_account(client, auth))
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, *accounts) == {
        ("1131", "U1"): 77.0, ("1131", "U2"): 3.0, ("1131", None): 100.0}
    r = await _return(client, auth, doc, lot, 5)
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, *accounts) == {
        ("1131", None): 100.0, ("6970", "U1"): 7.0, ("6970", "U2"): 3.0}


async def test_a_bill_taken_back_to_draft_after_its_goods_went_back_starts_over_on_the_funds_that_pay(client, session, auth):
    """All received and sent back, the bill goes back to draft and nothing of its shipping is
    left anywhere. Finalized, received and sent back again, the shipping is spent as the lines
    pay for it now, and the service changing fund and changing back moves its 4 each time."""
    from test_receipt_accounting import _finalize

    f = await _setup(client, auth)
    doc, beads = await _bill(client, auth, f)
    await _receive_all(client, auth, doc, beads)
    await _send_back(client, session, auth, doc)
    r = await client.post(f"/docs/{doc}/revert-to-draft", headers=auth["headers"], json={})
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, *ACCOUNTS) == {}
    await _finalize(client, auth, doc)
    await _receive_all(client, auth, doc, beads)
    await _send_back(client, session, auth, doc)
    assert await _held_by_fund(session, auth, f, *ACCOUNTS) == {("6970", "U1"): 10.0}
    await _change(client, session, auth, doc, 1, f["U2"])
    assert await _held_by_fund(session, auth, f, *ACCOUNTS) == {("6970", "U1"): 6.0, ("6970", "U2"): 4.0}
    await _change(client, session, auth, doc, 1, f["U1"])
    assert await _held_by_fund(session, auth, f, *ACCOUNTS) == {("6970", "U1"): 10.0}
    await _change(client, session, auth, doc, 1, f["U2"])
    assert await _held_by_fund(session, auth, f, *ACCOUNTS) == {("6970", "U1"): 6.0, ("6970", "U2"): 4.0}


async def test_goods_on_two_stock_accounts_each_send_back_the_shipping_their_own_account_took(client, session, auth):
    """Two goods lines of 120 on one fund, kept on two stock accounts, and a service of 60 on
    another fund, shipping of 10: each account takes 4 its goods line paid and 1 the service
    paid. The first line's goods going back spend its 4 and 1 on the funds that paid and leave
    the other account as it was; the second's going back leaves nothing of either fund in stock."""
    from test_receipt_accounting import _finalize, _receive, _return

    f = await _setup(client, auth)
    doc, lots = await _order_onto_two_stock_accounts(
        client, session, auth, [{"quantity": 10, "unit_price": 12.0, "fund_id": f["U1"]}] * 2,
        {"name": "Handling service", "quantity": 1, "unit_price": 60.0, "fund_id": f["U2"]}, shipping=10.0)
    r = await _receive(client, auth, doc, *({"po_line_index": n, **lot, "name": "Goods", "quantity_received": 10}
                                           for n, lot in enumerate(lots)))
    assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    took = {("1130-OB", "U1", (1,)): 4.0, ("1130-OB", "U2", (3,)): 1.0, ("1131", "U1", (2,)): 4.0, ("1131", "U2", (3,)): 1.0}
    assert _summed(line for line in await _shipping_into_stock(session, auth, f, doc) if line[0] != "1130-FRT") == took
    r = await _return(client, auth, doc, lots[0]["item_id"], 10)
    assert r.status_code == 200, r.text
    first = {("1130-OB", "U1", (1,)): -4.0, ("1130-OB", "U2", (3,)): -1.0, ("6970", "U1", (1,)): 4.0, ("6970", "U2", (3,)): 1.0}
    assert _summed(await _shipping_into_stock(session, auth, f, doc, "landed-rtn")) == first
    r = await _return(client, auth, doc, lots[1]["item_id"], 10)
    assert r.status_code == 200, r.text
    assert _summed(await _shipping_into_stock(session, auth, f, doc, "landed-rtn")) == {
        **first, ("1131", "U1", (2,)): -4.0, ("1131", "U2", (3,)): -1.0, ("6970", "U1", (2,)): 4.0, ("6970", "U2", (3,)): 2.0}
    assert await _held_by_fund(session, auth, f, "1130-FRT", "6970") == {("6970", "U1"): 8.0, ("6970", "U2"): 2.0}

async def test_shipping_on_two_stock_accounts_goes_back_and_is_spent_again_on_each_accounts_own_funds(
        client, session, auth):
    """Goods of 120 on one fund kept on one stock account, goods of 120 on a second fund kept
    on another, and a service of 60 on the first fund, shipping of 10: each account takes 4 on
    its goods line's fund and 1 on the service's. The goods sent back spend each account's own 4
    and 1; the bill going back to its order takes exactly those back onto the account and fund
    they left, so nothing of the shipping stands anywhere; finalized again with the goods
    gone, each line's part is spent on its own fund."""
    from test_receipt_accounting import _finalize, _receive, _return

    f = await _setup(client, auth)
    doc, lots = await _order_onto_two_stock_accounts(
        client, session, auth, [{"quantity": 10, "unit_price": 12.0, "fund_id": f["U1"]},
                                {"quantity": 10, "unit_price": 12.0, "fund_id": f["U2"]}],
        {"name": "Handling service", "quantity": 1, "unit_price": 60.0, "fund_id": f["U1"]}, shipping=10.0)
    r = await _receive(client, auth, doc, *({"po_line_index": n, **lot, "name": "Goods", "quantity_received": 10}
                                           for n, lot in enumerate(lots)))
    assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)

    async def booked(*kinds: str) -> dict:
        return _summed([line for kind in kinds for line in await _shipping_into_stock(session, auth, f, doc, kind)
                        if line[0] != "1130-FRT"])

    took = {("1130-OB", "U1", (1,)): 4.0, ("1130-OB", "U1", (3,)): 1.0, ("1131", "U2", (2,)): 4.0, ("1131", "U1", (3,)): 1.0}
    spent = {("6970", "U1", (1,)): 4.0, ("6970", "U2", (2,)): 4.0, ("6970", "U1", (3,)): 2.0}
    assert await booked("landed-cap") == took
    for lot in lots:
        r = await _return(client, auth, doc, lot["item_id"], 10)
        assert r.status_code == 200, r.text
    assert await booked("landed-rtn") == {**{cell: -amount for cell, amount in took.items()}, **spent}
    assert await booked("landed-cap", "landed-rtn") == spent
    r = await client.post(f"/docs/{doc}/revert-to-draft", headers=auth["headers"], json={})
    assert r.status_code == 200, r.text
    assert await booked("landed-left") == {**took, **{cell: -amount for cell, amount in spent.items()}}
    assert await booked("landed-cap", "landed-rtn", "landed-left") == {}
    assert await _held_by_fund(session, auth, f, "1130-FRT", "6970") == {}
    await _finalize(client, auth, doc)
    assert await booked("landed-cap", "landed-rtn", "landed-left") == spent
    assert await _held_by_fund(session, auth, f, "1130-FRT", "6970") == {
        ("6970", "U1"): 6.0, ("6970", "U2"): 4.0}


@pytest.mark.parametrize("stock", ["1130-OB", "1131"])
async def test_a_bill_going_back_to_its_order_puts_sent_back_shipping_back_for_the_lines_that_paid(
        client, session, auth, stock):
    """An order's goods of 70 and a service of 30 on one fund, shipping of 10: received,
    billed and sent back, the 7 the goods line paid and the 3 the service paid are spent. The
    bill going back to its order takes each back for the line that paid it, and finalized
    again with the goods gone, each is spent again for that line. The same where the goods
    are kept on a stock account of the company's own."""
    from test_older_stock_placement import _move, _older_company, _startup
    from test_posting_roles_lots import _new_inventory_account
    from test_receipt_accounting import _doc, _finalize, _receive, _return

    f = await _setup(client, auth)
    [lot] = await _older_company(session, client, auth, [100.0])
    await _startup(session)
    if stock != "1130-OB":
        r = await _move(client, auth, [lot], await _new_inventory_account(client, auth, stock))
        assert r.status_code == 200, r.text
    doc = await _doc(client, auth, "purchase_order", [
        {"item_id": lot, "name": "Lot", "quantity": 5, "unit_price": 14.0, "fund_id": f["U1"]},
        {"name": "Handling service", "quantity": 1, "unit_price": 30.0, "fund_id": f["U1"]}], shipping=10.0)
    r = await _receive(client, auth, doc, {"po_line_index": 0, "item_id": lot, "name": "Lot", "quantity_received": 5})
    assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    r = await _return(client, auth, doc, lot, 5)
    assert r.status_code == 200, r.text
    spent = [(stock, "U1", (1,), -7.0), (stock, "U1", (2,), -3.0), ("6970", "U1", (1,), 7.0), ("6970", "U1", (2,), 3.0)]
    assert sorted(await _shipping_into_stock(session, auth, f, doc, "landed-rtn")) == spent
    r = await client.post(f"/docs/{doc}/revert-to-draft", headers=auth["headers"], json={})
    assert r.status_code == 200, r.text
    assert sorted(await _shipping_into_stock(session, auth, f, doc, "landed-left")) == [
        (account, fund, lines, -amount) for account, fund, lines, amount in spent]
    assert await _held_by_fund(session, auth, f, "1130-FRT", "6970") == {}
    await _finalize(client, auth, doc)
    assert await _held_by_fund(session, auth, f, "1130-FRT", "6970") == {("6970", "U1"): 10.0}
    assert sorted(line for line in await _shipping_into_stock(session, auth, f, doc) if line[0] == "6970") == spent[2:]


async def _booked_as_an_earlier_release_did(session, auth, doc: str) -> None:
    """The shipping the purchase ``doc``'s goods have taken into stock so far, left the way
    every release before this one booked it: on no fund, naming neither who paid nor whose
    goods or which parcel took it."""
    from sqlalchemy import select
    from sqlalchemy.orm.attributes import flag_modified

    from celerp.models.projections import Projection

    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
        Projection.entity_id.startswith(f"je:auto:{doc}:landed-cap:")))).scalars().all()
    for row in rows:
        row.state = {**row.state, "entries": [
            {k: v for k, v in e.items() if k not in ("fund_id", "source_lines", "goods_lines", "goods_lot")}
            for e in row.state["entries"]]}
        flag_modified(row, "state")
    await session.commit()


@pytest.mark.parametrize("returns", ["in one return", "one after the other"])
async def test_goods_whose_shipping_an_earlier_release_booked_go_back_off_the_account_and_fund_it_stands_on(
        client, session, auth, returns):
    """Two goods lines of 120, each on its own fund and stock account, shipping of 10. An
    earlier release put 5 on each stock account on no fund. Both lines going back, in one
    return or the second line's first, take each account's 5 off that account on no fund and
    spend it on no fund: no fund is left holding shipping in stock, above or below nothing."""
    from test_receipt_accounting import _finalize, _receive

    f = await _setup(client, auth)
    doc, lots = await _order_onto_two_stock_accounts(
        client, session, auth, [{"quantity": 10, "unit_price": 12.0, "fund_id": f[fund]} for fund in ("U1", "U2")],
        shipping=10.0)
    r = await _receive(client, auth, doc, *({"po_line_index": n, **lot, "name": "Goods", "quantity_received": 10}
                                           for n, lot in enumerate(lots)))
    assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    await _booked_as_an_earlier_release_did(session, auth, doc)
    async def shipping() -> dict:
        """What each stock account holds on no fund, and what each fund has spent on shipping sent back."""
        held = await _held_by_fund(session, auth, f, "1130-OB", "1130-P", "1131", "6970")
        return {key: v for key, v in held.items() if key[1] is None or key[0] == "6970"}

    assert await shipping() == {("1130-OB", None): 105.0, ("1131", None): 105.0}
    back = [{"item_id": lot["item_id"], "quantity_returned": 10} for lot in reversed(lots)]
    steps = [(back, {("1130-OB", None): 100.0, ("1131", None): 100.0, ("6970", None): 10.0})]
    if returns != "in one return":
        steps = [(back[:1], {("1130-OB", None): 105.0, ("1131", None): 100.0, ("6970", None): 5.0}), (back[1:], steps[0][1])]
    for items, held in steps:
        r = await client.post(f"/docs/{doc}/return-items", headers=auth["headers"], json={"items": items})
        assert r.status_code == 200, r.text
        assert await shipping() == held


@pytest.mark.parametrize("first", [0, 1])
async def test_a_parcel_an_earlier_release_booked_goes_back_without_touching_the_funds_of_a_later_parcel(
        client, session, auth, first):
    """Four of ten come in and an earlier release put their 4 of shipping into stock on no
    fund; the other six come in now and take 6 on the goods line's fund. The first parcel going
    back spends its 4 on no fund, the second its 6 on the fund its receipt booked, whichever
    goes first, and neither takes from what the other left in stock."""
    from test_change_fund import _state
    from test_receipt_accounting import _doc, _finalize, _return

    f = await _setup(client, auth)
    beads = f"A-{uuid.uuid4().hex[:6]}"
    doc = await _doc(client, auth, "bill", [
        {"sku": beads, "name": "Beads", "quantity": 10, "unit_price": 12.0, "fund_id": f["U1"]},
        {"name": "Handling service", "quantity": 1, "unit_price": 80.0, "fund_id": f["U2"]}], shipping=10.0)
    await _finalize(client, auth, doc)
    await _receive_all(client, auth, doc, beads, 4)
    await _booked_as_an_earlier_release_did(session, auth, doc)
    earlier = await _held_by_fund(session, auth, f, "1130-P")
    assert earlier == {("1130-P", "U1"): 120.0, ("1130-P", None): 4.0}
    await _receive_all(client, auth, doc, beads, 6)
    assert await _held_by_fund(session, auth, f, "1130-P") == {("1130-P", "U1"): 126.0, ("1130-P", None): 4.0}
    parcels = (await _state(session, auth, doc))["received_item_ids"]
    gone = [{("1130-P", "U1"): 48.0, ("1130-P", None): 4.0, ("6970", None): -4.0},
            {("1130-P", "U1"): 78.0, ("6970", "U1"): -6.0}]
    held = {("1130-P", "U1"): 126.0, ("1130-P", None): 4.0}
    for n in (first, 1 - first):
        r = await _return(client, auth, doc, parcels[n], (4, 6)[n])
        assert r.status_code == 200, r.text
        held = _summed([*((*key, v) for key, v in held.items()), *((*key, -v) for key, v in gone[n].items())])
        assert await _held_by_fund(session, auth, f, "1130-P", "6970") == held


async def test_older_stock_whose_shipping_an_earlier_release_booked_moves_and_goes_back_on_no_fund(
        client, session, auth):
    """An order adds 70 on one fund to a lot that held 100 on no fund, with a service of 30 on
    another fund and shipping of 10, which an earlier release put into stock on no fund. Moving
    the lot to another stock account moves the 10 on no fund, and the goods sent back from
    there spend it on no fund: neither fund is given shipping it never held in stock."""
    from test_older_stock_placement import _move, _older_company, _startup
    from test_posting_roles_lots import _new_inventory_account
    from test_receipt_accounting import _doc, _finalize, _receive, _return

    f = await _setup(client, auth)
    [lot] = await _older_company(session, client, auth, [100.0])
    await _startup(session)
    doc = await _doc(client, auth, "purchase_order", [
        {"item_id": lot, "name": "Lot", "quantity": 5, "unit_price": 14.0, "fund_id": f["U1"]},
        {"name": "Handling service", "quantity": 1, "unit_price": 30.0, "fund_id": f["U2"]}], shipping=10.0)
    r = await _receive(client, auth, doc, {"po_line_index": 0, "item_id": lot, "name": "Lot", "quantity_received": 5})
    assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    await _booked_as_an_earlier_release_did(session, auth, doc)
    accounts = ("1130-OB", "1131", "6970")
    assert await _held_by_fund(session, auth, f, *accounts) == {("1130-OB", "U1"): 70.0, ("1130-OB", None): 110.0}
    r = await _move(client, auth, [lot], await _new_inventory_account(client, auth))
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, *accounts) == {("1131", "U1"): 70.0, ("1131", None): 110.0}
    r = await _return(client, auth, doc, lot, 5)
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, *accounts) == {("1131", None): 100.0, ("6970", None): 10.0}


async def _landed_cells(session, auth, f: dict, doc: str) -> dict:
    """What the purchase ``doc``'s landed-cost entries hold on stock and shrinkage, cell by
    cell: (account, fund by its name in ``f``, the purchase lines it is booked for or None
    where the line names none, the purchase line whose goods took it or None where the line
    names none, the parcel it names) -> debit less credit, zeros left out."""
    from sqlalchemy import select

    from celerp.models.projections import Projection

    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
        Projection.entity_id.startswith(f"je:auto:{doc}:landed-")))).scalars().all()
    names = {fund: name for name, fund in f.items()}
    return _summed(
        (e["account"], names.get(e.get("fund_id")), tuple(e["source_lines"]) if "source_lines" in e else None,
         (e.get("goods_lines") or [None])[0], e.get("goods_lot"), (e.get("debit") or 0) - (e.get("credit") or 0))
        for row in rows if row.state.get("status") == "posted" for e in row.state["entries"]
        if not e["account"].startswith("1130-FRT"))


async def _recorded(session, auth, f: dict, doc: str) -> dict:
    """What the purchase ``doc`` is recorded to hold of its landed cost in stock, as every
    later movement of it reads that: (parcel, the purchase line whose goods took it, fund by
    its name in ``f``, the purchase lines that paid) -> amount."""
    from celerp.services.account_roles import current_settings
    from celerp.services.auto_je import _landed_cell, _landed_on_lots

    session.expire_all()
    names = {fund: name for name, fund in f.items()}
    held = await _landed_on_lots(session, auth["company_id"], doc, await current_settings(session, auth["company_id"]),
                                 cell=_landed_cell)
    return {(lot, line or None, names.get(fund), lines): float(v) for (lot, line, fund, lines), v in held.items()}


async def test_shipping_an_earlier_release_booked_for_no_line_never_follows_a_line_on_no_fund(client, session, auth):
    """Goods of 120 on a fund and a service of 80 kept on no fund, shipping of 10 that an
    earlier release put into stock on no fund and for no line. The goods go back, the service
    then changes fund and changes back: at every step the 10 stands on no fund and for no
    line, in stock and where it was spent, and only the service's own 80 follows its line."""
    from test_change_fund import _state

    f = await _setup(client, auth)
    doc, beads = await _bill(client, auth, f, line2="unrestricted")
    await _receive_all(client, auth, doc, beads)
    await _booked_as_an_earlier_release_did(session, auth, doc)
    [parcel] = (await _state(session, auth, doc))["received_item_ids"]
    booked = {("1130-P", None, None, None, None): 10.0}
    assert await _landed_cells(session, auth, f, doc) == booked
    await _send_back(client, session, auth, doc)
    back = {**booked, ("1130-P", None, None, 1, parcel): -10.0, ("6970", None, None, 1, parcel): 10.0}
    assert await _landed_cells(session, auth, f, doc) == back
    for fund, service in ((f["U2"], "U2"), ("unrestricted", None), (f["U2"], "U2")):
        await _change(client, session, auth, doc, 1, fund)
        assert await _landed_cells(session, auth, f, doc) == back
        assert await _held_by_fund(session, auth, f, "1130-P", "6970", "6950") == {
            ("6970", None): 10.0, ("6950", service): 80.0}


async def test_goods_two_lines_on_different_funds_put_into_one_lot_go_back_on_the_funds_that_paid(client, session, auth):
    """Two order lines add to one older lot, 2 at 14 on one fund and 8 at 14 on another, shipping
    of 10: the lot takes 2 for the first line and 8 for the second, each on its line's
    fund. The lot's goods sent back together spend each part on the fund that paid for it and
    leave nothing of it in stock; the order taken back to draft puts each part back where it left."""
    from test_older_stock_placement import _older_company, _startup
    from test_receipt_accounting import _doc, _finalize, _receive, _return

    f = await _setup(client, auth)
    [lot] = await _older_company(session, client, auth, [100.0])
    await _startup(session)
    doc = await _doc(client, auth, "purchase_order", [
        {"item_id": lot, "name": "Lot", "quantity": 2, "unit_price": 14.0, "fund_id": f["U1"]},
        {"item_id": lot, "name": "Lot", "quantity": 8, "unit_price": 14.0, "fund_id": f["U2"]}], shipping=10.0)
    for n, quantity in enumerate((2, 8)):
        r = await _receive(client, auth, doc, {"po_line_index": n, "item_id": lot, "name": "Lot", "quantity_received": quantity})
        assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    took = {("1130-OB", "U1", (1,), 1, lot): 2.0, ("1130-OB", "U2", (2,), 2, lot): 8.0}
    assert await _landed_cells(session, auth, f, doc) == took
    r = await _return(client, auth, doc, lot, 10)
    assert r.status_code == 200, r.text
    spent = {("6970", "U1", (1,), 1, lot): 2.0, ("6970", "U2", (2,), 2, lot): 8.0}
    assert await _landed_cells(session, auth, f, doc) == spent
    assert await _held_by_fund(session, auth, f, "1130-FRT", "6970") == {("6970", "U1"): 2.0, ("6970", "U2"): 8.0}
    r = await client.post(f"/docs/{doc}/revert-to-draft", headers=auth["headers"], json={})
    assert r.status_code == 200, r.text
    assert await _landed_cells(session, auth, f, doc) == {}
    assert await _held_by_fund(session, auth, f, "1130-FRT", "6970") == {}


@pytest.mark.parametrize("first, second", [
    ("lot", "lot"), ("line 1", "line 2"), ("lot", "line 2"), ("line 1", "lot"), ("line 2", "lot")])
async def test_one_of_two_goods_sent_back_at_a_time_each_take_one_lines_cent_of_shipping_whole(
        client, session, auth, first, second):
    """Two order lines add one unit each to one older lot at the same price, one on each of
    two funds, shipping of two cents: a cent for each line, on its fund. The two units go back
    one at a time, named by the lot or by a line (a unit named by the lot counts as the first
    line's, so that line has none left to name after it). A cent cannot be shared, so the first takes
    one line's cent whole, off stock and spent on that line's fund and for that line's goods,
    and the other line's cent stands as it was booked; the second takes the other. Nothing of
    the shipping is then recorded in stock, and each cent is spent where it was paid."""
    from test_change_fund import _state
    from test_older_stock_placement import _older_company, _startup
    from test_receipt_accounting import _doc, _finalize, _receive

    f = await _setup(client, auth)
    [lot] = await _older_company(session, client, auth, [100.0])
    await _startup(session)
    doc = await _doc(client, auth, "purchase_order", [
        {"item_id": lot, "name": "Lot", "quantity": 1, "unit_price": 14.0, "fund_id": f["U1"]},
        {"item_id": lot, "name": "Lot", "quantity": 1, "unit_price": 14.0, "fund_id": f["U2"]}], shipping=0.02)
    for n in range(2):
        r = await _receive(client, auth, doc, {"po_line_index": n, "item_id": lot, "name": "Lot", "quantity_received": 1})
        assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    cents = {1: "U1", 2: "U2"}

    def held(*lines: int) -> dict:
        return {(lot, n, cents[n], (n,)): 0.01 for n in lines}

    def booked(*in_stock: int) -> dict:
        return {("1130-OB" if n in in_stock else "6970", cents[n], (n,), n, lot): 0.01 for n in cents}

    assert await _recorded(session, auth, f, doc) == held(1, 2)
    assert await _landed_cells(session, auth, f, doc) == booked(1, 2)

    async def send_back(how: str) -> None:
        body = {"items": [{"item_id": lot, "quantity_returned": 1}]} if how == "lot" else {"lines": [{
            "line_id": (await _state(session, auth, doc))["line_items"][int(how[-1]) - 1]["line_id"], "quantity_returned": 1}]}
        r = await client.post(f"/docs/{doc}/return-items", headers=auth["headers"], json=body)
        assert r.status_code == 200, r.text

    await send_back(first)
    left = await _recorded(session, auth, f, doc)
    assert len(left) == 1, left
    [(_, kept, _, _)] = left
    assert left == held(kept) and kept == (2 if first == "lot" else 3 - int(first[-1]))
    assert await _landed_cells(session, auth, f, doc) == booked(kept)
    assert await _held_by_fund(session, auth, f, "6970") == {("6970", cents[3 - kept]): 0.01}
    await send_back(second)
    assert await _recorded(session, auth, f, doc) == {}
    assert await _landed_cells(session, auth, f, doc) == booked()
    assert await _held_by_fund(session, auth, f, "6970") == {("6970", "U1"): 0.01, ("6970", "U2"): 0.01}


@pytest.mark.parametrize("came", [(1, 3), (2, 2)])
async def test_goods_sent_back_by_their_lot_take_shipping_off_the_line_their_units_count_against(
        client, session, auth, came):
    """Two order lines add to one older lot at the same price, one on each of two funds, a
    cent of shipping for each unit, on its line's fund. The lot's goods go back named by the
    lot only: one unit, then two, then the last. Units named by the lot count against the
    lines in line order, so each takes its cent off the line it counts against: after every
    return each fund has spent a cent for each of its own line's units gone and holds a cent in
    stock for each still there, never a cent of the other line's goods."""
    from test_older_stock_placement import _older_company, _startup
    from test_receipt_accounting import _doc, _finalize, _receive, _return

    f = await _setup(client, auth)
    [lot] = await _older_company(session, client, auth, [100.0])
    await _startup(session)
    funds = {1: "U1", 2: "U2"}
    doc = await _doc(client, auth, "purchase_order", [
        {"item_id": lot, "name": "Lot", "quantity": units, "unit_price": 14.0, "fund_id": f[funds[n]]}
        for n, units in enumerate(came, 1)], shipping=0.04)
    for n, units in enumerate(came):
        r = await _receive(client, auth, doc, {"po_line_index": n, "item_id": lot, "name": "Lot", "quantity_received": units})
        assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    there = dict(enumerate(came, 1))

    def cells() -> dict:
        return {(account, funds[n], (n,), n, lot): round(units / 100, 2)
                for n in funds for account, units in (("1130-OB", there[n]), ("6970", came[n - 1] - there[n])) if units}

    assert await _landed_cells(session, auth, f, doc) == cells()
    for going in (1, 2, 1):
        r = await _return(client, auth, doc, lot, going)
        assert r.status_code == 200, r.text
        for n in funds:
            off = min(going, there[n])
            there[n], going = there[n] - off, going - off
        assert await _landed_cells(session, auth, f, doc) == cells(), there
        assert await _recorded(session, auth, f, doc) == {
            (lot, n, funds[n], (n,)): round(units / 100, 2) for n, units in there.items() if units}, there
        assert await _held_by_fund(session, auth, f, "6970") == {
            ("6970", funds[n]): round((came[n - 1] - there[n]) / 100, 2) for n in funds if came[n - 1] - there[n]}, there
    assert there == {1: 0, 2: 0}


async def test_goods_sent_back_by_their_lot_for_a_line_that_paid_no_cent_take_the_lots_cent_as_it_was_booked(
        client, session, auth):
    """Two order lines add to one older lot at the same price, one unit on one fund and two
    on another, shipping of one cent: the second line's, on its fund; the first line paid
    none. A unit named by the lot counts against the first line and takes the cent the lot
    gives up for it: the only one there is, written as the second line's on the fund that paid
    for it, never on no fund. Nothing is then recorded in stock, and the rest going back
    changes nothing."""
    from test_older_stock_placement import _older_company, _startup
    from test_receipt_accounting import _doc, _finalize, _receive, _return

    f = await _setup(client, auth)
    [lot] = await _older_company(session, client, auth, [100.0])
    await _startup(session)
    doc = await _doc(client, auth, "purchase_order", [
        {"item_id": lot, "name": "Lot", "quantity": 1, "unit_price": 14.0, "fund_id": f["U1"]},
        {"item_id": lot, "name": "Lot", "quantity": 2, "unit_price": 14.0, "fund_id": f["U2"]}], shipping=0.01)
    for n, units in enumerate((1, 2)):
        r = await _receive(client, auth, doc, {"po_line_index": n, "item_id": lot, "name": "Lot", "quantity_received": units})
        assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    assert await _landed_cells(session, auth, f, doc) == {("1130-OB", "U2", (2,), 2, lot): 0.01}
    assert await _recorded(session, auth, f, doc) == {(lot, 2, "U2", (2,)): 0.01}
    for going in (1, 2):
        r = await _return(client, auth, doc, lot, going)
        assert r.status_code == 200, r.text
        assert await _landed_cells(session, auth, f, doc) == {("6970", "U2", (2,), 2, lot): 0.01}
        assert await _recorded(session, auth, f, doc) == {}
        assert await _held_by_fund(session, auth, f, "6970") == {("6970", "U2"): 0.01}


async def test_lines_sent_back_together_never_take_a_cent_another_of_them_took_in_the_same_return(
        client, session, auth, monkeypatch):
    """Three order lines add 1, 3 and 2 units to one older lot at the same price, shipping of
    six cents: one, three and two cents, each on its line's fund. All three lines go back in
    one return. Where the first line's goods take a cent more than was booked for them and the
    third's a cent less (no return was found to do so, so the amounts are handed to the posting
    here), the first takes the cent it is short off the second line's, the second then takes
    the cent it is short off the third's, and each cent leaves stock once: nothing is recorded
    in stock afterwards and every cent is spent as the line and fund it was booked for."""
    from decimal import Decimal

    from test_change_fund import _state
    from test_older_stock_placement import _older_company, _startup
    from test_receipt_accounting import _doc, _finalize, _receive

    from celerp.services import auto_je

    f = await _setup(client, auth)
    [lot] = await _older_company(session, client, auth, [100.0])
    await _startup(session)
    came, funds = (1, 3, 2), ("U1", "U2", "U1")
    doc = await _doc(client, auth, "purchase_order", [
        {"item_id": lot, "name": "Lot", "quantity": units, "unit_price": 14.0, "fund_id": f[fund]}
        for units, fund in zip(came, funds)], shipping=0.06)
    for n, units in enumerate(came):
        r = await _receive(client, auth, doc, {"po_line_index": n, "item_id": lot, "name": "Lot", "quantity_received": units})
        assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)

    def cells(account: str) -> dict:
        return {(account, fund, (n,), n, lot): round(units / 100, 2) for n, (units, fund) in enumerate(zip(came, funds), 1)}

    assert await _landed_cells(session, auth, f, doc) == cells("1130-OB")
    posting = auto_je.create_for_supplier_return

    async def a_cent_across(*args, landed_lines, **rest):
        assert landed_lines == {(n, lot): {"1130-OB": Decimal(units) / 100} for n, units in enumerate(came)}
        return await posting(*args, **rest, landed_lines={
            (n, lot): {"1130-OB": Decimal(cents) / 100} for n, cents in enumerate((2, 3, 1))})

    monkeypatch.setattr(auto_je, "create_for_supplier_return", a_cent_across)
    lines = (await _state(session, auth, doc))["line_items"]
    r = await client.post(f"/docs/{doc}/return-items", headers=auth["headers"], json={"lines": [
        {"line_id": line["line_id"], "quantity_returned": units} for line, units in zip(lines, came)]})
    assert r.status_code == 200, r.text
    assert await _recorded(session, auth, f, doc) == {}
    assert await _landed_cells(session, auth, f, doc) == cells("6970")
    assert await _held_by_fund(session, auth, f, "6970") == {("6970", "U1"): 0.03, ("6970", "U2"): 0.03}


async def test_a_lot_holding_shipping_of_both_bookings_moves_only_what_a_fund_is_recorded_to_hold(client, session, auth):
    """An order adds 10 at 12 on a fund to an older lot that held 100 on no fund, shipping of
    10, of which the books hold 6 on the fund for this lot and 4 on no fund for no lot (the way
    an earlier release booked shipping). Moving the lot to another stock account moves the 6
    on the fund and the 4 on no fund: the fund is never given shipping it is not recorded to hold."""
    from sqlalchemy.orm.attributes import flag_modified
    from test_older_stock_placement import _move, _older_company, _startup
    from test_posting_roles_lots import _new_inventory_account
    from test_receipt_accounting import _doc, _finalize, _receive

    from celerp.models.projections import Projection

    f = await _setup(client, auth)
    [lot] = await _older_company(session, client, auth, [100.0])
    await _startup(session)
    doc = await _doc(client, auth, "purchase_order", [
        {"item_id": lot, "name": "Lot", "quantity": 10, "unit_price": 12.0, "fund_id": f["U1"]}], shipping=10.0)
    r = await _receive(client, auth, doc, {"po_line_index": 0, "item_id": lot, "name": "Lot", "quantity_received": 10})
    assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    assert await _landed_cells(session, auth, f, doc) == {("1130-OB", "U1", (1,), 1, lot): 10.0}
    [cap] = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_id.startswith(f"je:auto:{doc}:landed-cap:")))).scalars()
    marks = ("fund_id", "source_lines", "goods_lines", "goods_lot")
    cap.state = {**cap.state, "entries": [part for e in cap.state["entries"] for part in (
        [{**{k: v for k, v in e.items() if k not in marks}, "debit": 4.0}, {**e, "debit": 6.0}]
        if e.get("goods_lot") else [e])]}
    flag_modified(cap, "state")
    await session.commit()
    assert await _landed_cells(session, auth, f, doc) == {("1130-OB", None, None, None, None): 4.0, ("1130-OB", "U1", (1,), 1, lot): 6.0}
    accounts = ("1130-OB", "1131")
    assert await _held_by_fund(session, auth, f, *accounts) == {("1130-OB", "U1"): 126.0, ("1130-OB", None): 104.0}
    r = await _move(client, auth, [lot], await _new_inventory_account(client, auth))
    assert r.status_code == 200, r.text
    assert await _held_by_fund(session, auth, f, *accounts) == {("1131", "U1"): 126.0, ("1131", None): 104.0}


async def test_a_receipt_undone_after_its_lot_moved_takes_shipping_off_the_account_and_fund_that_hold_it(
        client, session, auth):
    """An order adds 5 at 14 to each of two older lots, the first line on one fund and the
    second on another, shipping of 10: each lot takes 5 its own line paid. The first lot moves
    to another stock account and its 5 moves with it on its fund. The receipt undone, that 5
    leaves the account it stands on now, on its fund, the other lot's 5 leaves where it was
    booked on the other fund, and all 10 are back in clearing on the funds that paid."""
    from test_older_stock_placement import _move, _older_company, _startup
    from test_posting_roles_lots import _new_inventory_account
    from test_receipt_accounting import _doc, _finalize, _receive

    f = await _setup(client, auth)
    lots = await _older_company(session, client, auth, [100.0, 100.0])
    await _startup(session)
    doc = await _doc(client, auth, "purchase_order", [
        {"item_id": lot, "name": "Lot", "quantity": 5, "unit_price": 14.0, "fund_id": f[fund]}
        for lot, fund in zip(lots, ("U1", "U2"))], shipping=10.0)
    r = await _receive(client, auth, doc, *({"po_line_index": n, "item_id": lot, "name": "Lot", "quantity_received": 5}
                                           for n, lot in enumerate(lots)))
    assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    accounts = ("1130-FRT", "1130-OB", "1131")
    put = {("1130-OB", "U1", (1,), 1, lots[0]): 5.0, ("1130-OB", "U2", (2,), 2, lots[1]): 5.0}
    assert await _landed_cells(session, auth, f, doc) == put
    r = await _move(client, auth, [lots[0]], await _new_inventory_account(client, auth))
    assert r.status_code == 200, r.text
    assert await _landed_cells(session, auth, f, doc) == put
    assert await _held_by_fund(session, auth, f, *accounts) == {
        ("1131", "U1"): 75.0, ("1131", None): 100.0, ("1130-OB", "U2"): 75.0, ("1130-OB", None): 100.0}
    r = await client.delete(f"/docs/{doc}/receive", headers=auth["headers"])
    assert r.status_code == 200, r.text
    assert await _landed_cells(session, auth, f, doc) == {
        ("1130-OB", "U1", (1,), 1, lots[0]): 5.0, ("1131", "U1", (1,), 1, lots[0]): -5.0}
    assert await _held_by_fund(session, auth, f, *accounts) == {
        ("1130-FRT", "U1"): 5.0, ("1130-FRT", "U2"): 5.0, ("1131", None): 100.0, ("1130-OB", None): 100.0}


async def test_goods_sent_back_keep_their_shipping_on_its_fund_when_another_account_takes_a_cent_back(
        client, session, auth, monkeypatch):
    """Goods on two stock accounts, each line on its own fund, go back in one return. Where one
    account's lot gives up a cent less than its goods were billed (no return was found to do
    so, so the amounts are handed to the posting here), that cent goes back onto that account on
    no fund and for no line, and the other account's shipping still leaves on the fund and for
    the line that paid for it."""
    from decimal import Decimal

    from test_receipt_accounting import _finalize, _receive

    from celerp.services import auto_je

    f = await _setup(client, auth)
    doc, lots = await _order_onto_two_stock_accounts(
        client, session, auth, [{"quantity": 10, "unit_price": 12.0, "fund_id": f["U1"]},
                                {"quantity": 10, "unit_price": 12.0, "fund_id": f["U2"]}], shipping=10.0)
    first, second = (lot["item_id"] for lot in lots)
    r = await _receive(client, auth, doc, *({"po_line_index": n, **lot, "name": "Goods", "quantity_received": 10}
                                           for n, lot in enumerate(lots)))
    assert r.status_code == 200, r.text
    await _finalize(client, auth, doc)
    put = {("1130-OB", "U1", (1,), 1, first): 5.0, ("1131", "U2", (2,), 2, second): 5.0}
    assert await _landed_cells(session, auth, f, doc) == put
    posting = auto_je.create_for_supplier_return

    async def a_cent_short(*args, landed_by_account, landed_lines, **rest):
        assert landed_by_account == {"1130-OB": 5, "1131": 5}
        return await posting(*args, **rest, landed_by_account={**landed_by_account, "1130-OB": Decimal("-0.01")},
                             landed_lines={**landed_lines, (0, first): {"1130-OB": Decimal("-0.01")}})

    monkeypatch.setattr(auto_je, "create_for_supplier_return", a_cent_short)
    r = await client.post(f"/docs/{doc}/return-items", headers=auth["headers"], json={
        "items": [{"item_id": lot, "quantity_returned": 10} for lot in (first, second)]})
    assert r.status_code == 200, r.text
    assert await _landed_cells(session, auth, f, doc) == {
        ("1130-OB", "U1", (1,), 1, first): 5.0, ("1130-OB", None, None, None, None): 0.01, ("6970", None, None, None, None): -0.01,
        ("6970", "U2", (2,), 2, second): 5.0}


@pytest.mark.parametrize("sold", [0, 1], ids=["nothing sold", "one sold first"])
async def test_goods_sent_back_before_a_bill_went_back_to_its_order_take_nothing_off_what_it_receives_after(
        client, session, auth, sold):
    """An order for 10 on one fund with a service on another and shipping of 10: 4 received
    into older stock, billed and sent back, the bill goes back to its order and nothing of
    its shipping is left anywhere. The other 6 received into the same lot and billed again,
    the lot holds the 4.20 and 1.80 the two lines paid for them, and that is what the bill
    is recorded to hold there. Sent back, each fund's part leaves stock and is spent on that
    fund, and the bill going back to its order once more takes all of it back.

    One of the lot's 7 sold before the 6 go back costs 21.14 (148.00 over 7) and takes 0.86 of
    the shipping with it (6.00 over 7), whatever went back before the first time the bill went
    back to its order. The 6 sent back then spend only what the lot still holds, 3.60 and 1.54
    on the funds that paid, and the rest of the lot's value leaves with them on no fund. The
    bill going back to its order takes the 3.60 and 1.54 back off what was spent on each fund
    and the 0.86 back off the cost of the sale, so no fund is left holding stock or spending."""
    from test_older_stock_placement import _older_company, _startup
    from test_posting_roles_merge import _sell
    from test_receipt_accounting import _doc, _finalize, _receive, _return

    f = await _setup(client, auth)
    [lot] = await _older_company(session, client, auth, [100.0])
    await _startup(session)
    doc = await _doc(client, auth, "purchase_order", [
        {"item_id": lot, "name": "Lot", "quantity": 10, "unit_price": 7.0, "fund_id": f["U1"]},
        {"name": "Handling service", "quantity": 1, "unit_price": 30.0, "fund_id": f["U2"]}], shipping=10.0)

    async def step(quantity: float, send_back: bool = True) -> None:
        r = await _receive(client, auth, doc, {"po_line_index": 0, "item_id": lot, "name": "Lot",
                                               "quantity_received": quantity})
        assert r.status_code == 200, r.text
        await _finalize(client, auth, doc)
        if send_back:
            r = await _return(client, auth, doc, lot, quantity)
            assert r.status_code == 200, r.text

    async def to_order(left: dict) -> None:
        r = await client.post(f"/docs/{doc}/revert-to-draft", headers=auth["headers"], json={})
        assert r.status_code == 200, r.text
        assert await _held_by_fund(session, auth, f, "1130-OB", "1130-FRT", "6970", "5100") == left

    async def spent() -> dict:
        """The bill's shipping spent on goods sent back from the lot, by fund, the lines that paid and the parcel."""
        return {cell: v for cell, v in (await _landed_cells(session, auth, f, doc)).items()
                if cell[0] == "6970" and cell[4] == lot}

    await step(4)
    await to_order({("1130-OB", None): 100.0})
    await step(6, send_back=False)
    on_stock = {("1130-OB", "U1", (1,), 1, lot): 4.2, ("1130-OB", "U2", (2,), 1, lot): 1.8}
    assert {cell: v for cell, v in (await _landed_cells(session, auth, f, doc)).items() if cell[0] == "1130-OB"} == on_stock
    assert await _recorded(session, auth, f, doc) == {
        (of, goods, fund, lines): v for (_, fund, lines, goods, of), v in on_stock.items()}
    # What the first 4, gone before this bill, were billed of the shipping is spent at billing.
    at_billing = {("6970", "U1"): 2.8, ("6970", "U2"): 1.2}
    assert await _held_by_fund(session, auth, f, "6970", "5100") == at_billing
    sale = {("5100", None): 21.14} if sold else {}
    if sold:
        await _sell(client, auth, lot, sold)
        assert await _held_by_fund(session, auth, f, "6970", "5100") == {**at_billing, **sale}
        assert {cell: v for cell, v in (await _landed_cells(session, auth, f, doc)).items() if cell[0] == "1130-OB"} == on_stock
        assert await spent() == {}
    r = await _return(client, auth, doc, lot, 6)
    assert r.status_code == 200, r.text
    took = {"U1": 3.6, "U2": 1.54} if sold else {"U1": 4.2, "U2": 1.8}
    first = [("1130-OB", "U1", (1,), -4.0), ("6970", "U1", (1,), 4.0)]
    assert sorted(await _shipping_into_stock(session, auth, f, doc, "landed-rtn")) == sorted([
        *first, ("1130-OB", "U1", (1,), -took["U1"]), ("1130-OB", "U2", (2,), -took["U2"]),
        ("6970", "U1", (1,), took["U1"]), ("6970", "U2", (2,), took["U2"])])
    assert await spent() == {("6970", "U1", (1,), 1, lot): took["U1"], ("6970", "U2", (2,), 1, lot): took["U2"]}
    # The lot went back whole: what it held beyond the goods' price and their shipping leaves with it.
    whole_lot = {("6970", None): 79.72} if sold else {}
    assert await _held_by_fund(session, auth, f, "6970", "5100") == {
        ("6970", "U1"): round(2.8 + took["U1"], 2), ("6970", "U2"): round(1.2 + took["U2"], 2), **whole_lot, **sale}
    await to_order({**whole_lot, ("5100", None): 20.28} if sold else {("1130-OB", None): 100.0})
    assert await spent() == {}
    assert {cell: v for cell, v in (await _landed_cells(session, auth, f, doc)).items() if cell[0] == "5100"} == (
        {("5100", None, None, None, None): -0.86} if sold else {})


@pytest.mark.parametrize("replaced_by", ["a fund change while they are in stock", "a fund change after they went back", "a void refused"])
async def test_shipping_received_after_entries_were_replaced_is_not_taken_by_goods_sent_back_before(
        client, session, auth, replaced_by):
    """An imported order for 10 into older stock, shipping of 10, a unit each. 4 received, billed
    and sent back, and the bill goes back to its order: nothing of the shipping is left. 3 more
    received and billed hold their own 3, whatever was sent back before, also once the line
    changes fund and the bill's entries are written again on the new fund: all of them, the
    ones of the goods sent back before and what took their shipping back included. The bill
    cannot be voided (the order booked its receipts), so nothing is written again that way.
    Sent back and back to its order, nothing is left again, and the last 3 received and
    billed hold their 3 on the fund the line has now."""
    from test_change_fund import _change_doc, _issued_import, _state
    from test_older_stock_placement import _older_company, _startup
    from test_receipt_accounting import _finalize, _receive, _return

    f = await _setup(client, auth)
    [lot] = await _older_company(session, client, auth, [100.0])
    await _startup(session)
    doc = f"doc:IMP-{uuid.uuid4().hex[:8]}"
    record = _issued_import(doc, [{**_line(None, "Lot", 120), "item_id": lot, "quantity": 10, "unit_price": 12.0,
                                   "receive_as": "stock"}])
    record["data"].update(doc_type="purchase_order", contact_id="supplier:1", shipping=10.0, total=130.0,
                          amount_outstanding=130.0)
    r = await client.post("/docs/import/batch", headers=auth["headers"], json={
        "records": [record], "fund_choices": {"records": {doc: f["U1"]}, "lines": {}}})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text

    async def post(path: str, **body) -> None:
        r = await client.post(f"/docs/{doc}/{path}", headers=auth["headers"], json=body)
        assert r.status_code == 200, r.text

    async def receive(quantity: float) -> None:
        r = await _receive(client, auth, doc, {"po_line_index": 0, "item_id": lot, "name": "Lot", "quantity_received": quantity})
        assert r.status_code == 200, r.text

    async def send_back(quantity: float) -> None:
        r = await _return(client, auth, doc, lot, quantity)
        assert r.status_code == 200, r.text

    def cells(fund: str, in_stock: float = 0, sent_back: float = 0, gone_before: float = 0) -> dict:
        """The shipping the bill's entries hold: on the lot, spent with goods sent back from
        it, and spent at billing for goods that had gone back before it."""
        return {cell: v for cell, v in {
            ("1130-OB", fund, (1,), 1, lot): in_stock, ("6970", fund, (1,), 1, lot): sent_back,
            ("6970", fund, (1,), 1, None): gone_before}.items() if v}

    async def stands(fund: str, **held: float) -> None:
        assert await _landed_cells(session, auth, f, doc) == cells(fund, **held)
        assert await _recorded(session, auth, f, doc) == (
            {(lot, 1, fund, (1,)): held["in_stock"]} if held.get("in_stock") else {})
        spent = held.get("sent_back", 0) + held.get("gone_before", 0)
        assert await _held_by_fund(session, auth, f, "6970") == ({("6970", fund): spent} if spent else {})

    await receive(4)
    await _finalize(client, auth, doc)
    await stands("U1", in_stock=4.0)
    await send_back(4)
    await stands("U1", sent_back=4.0)
    await post("revert-to-draft")
    await stands("U1")
    await receive(3)
    await _finalize(client, auth, doc)
    await stands("U1", in_stock=3.0, gone_before=4.0)
    fund = "U1"

    async def change() -> None:
        nonlocal fund
        fund = "U2"
        line = (await _state(session, auth, doc))["line_items"][0]["line_id"]
        r = await _change_doc(client, session, auth, doc, lines={line: f[fund]})
        assert r.status_code == 200, r.text

    if replaced_by == "a fund change while they are in stock":
        await change()
        await stands(fund, in_stock=3.0, gone_before=4.0)
    await send_back(3)
    await stands(fund, sent_back=3.0, gone_before=4.0)
    if replaced_by == "a fund change after they went back":
        await change()
    elif replaced_by == "a void refused":
        r = await client.post(f"/docs/{doc}/void", headers=auth["headers"], json={"reason": "Entered twice"})
        assert r.status_code == 409 and r.json()["detail"]["message_key"] == "docs.void_order_receipt", r.text
    await stands(fund, sent_back=3.0, gone_before=4.0)
    await post("revert-to-draft")
    await stands(fund)
    await receive(3)
    await _finalize(client, auth, doc)
    await stands(fund, in_stock=3.0, gone_before=7.0)
    await send_back(3)
    await stands(fund, sent_back=3.0, gone_before=7.0)
    assert await _held_by_fund(session, auth, f, "1130-OB", "1130-FRT", "6970") == {
        ("1130-OB", None): 100.0, ("6970", fund): 10.0}


async def test_shipping_a_released_build_booked_stands_the_same_whenever_the_records_are_built_again(client, session):
    """The released company (tests/fixtures/released_ledgers/v2.10.0.json, the ledger as
    v2.10.0 stored it): a bill for 3 at 10.00 with shipping, 1 received under the release,
    started on this build. The other 2 are received here, then 1 of them and the release's 1
    go back. After the upgrade and after every step the records built again from the ledger
    alone hold the shipping in the same cells the running records do, and every later
    movement reads the same holdings off them: the release's shipping names no line, parcel
    or fund and never gains one, this build's names its own parcel and line and, the release
    having recorded no line as paying, no line that paid."""
    from test_receipt_accounting import _receive, _return
    from test_released_landed_receipt import _upgraded

    from celerp.models.projections import Projection
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company

    old = await _upgraded(session, "drawn_ahead")
    cid, doc = old["company_id"], old["runs"]["bill"]
    auth = {"headers": old["headers"], "company_id": cid}

    async def stands(cells: dict, recorded: dict) -> None:
        assert await _landed_cells(session, auth, {}, doc) == cells
        assert await _recorded(session, auth, {}, doc) == recorded
        await lock_company(session, cid)
        await ProjectionEngine.rebuild(session, cid)
        await session.commit()
        assert await _landed_cells(session, auth, {}, doc) == cells
        assert await _recorded(session, auth, {}, doc) == recorded

    released_cell = {("1130-P", None, None, None, None): 33333333333333.36}
    unnamed = {("", None, None, ()): 33333333333333.36}
    await stands(released_cell, unnamed)
    await _setup(client, auth)
    r = await _receive(client, auth, doc, {"po_line_index": 0, "sku": "PART", "name": "Part", "quantity_received": 2})
    assert r.status_code == 200, r.text
    session.expire_all()
    released, ours = (await session.get(Projection, {"company_id": cid, "entity_id": doc})).state["received_item_ids"]
    await stands({**released_cell, ("1130-P", None, None, 1, ours): 66666666666666.70},
                 {**unnamed, (ours, 1, None, ()): 66666666666666.70})
    r = await _return(client, auth, doc, ours, 1)
    assert r.status_code == 200, r.text
    await stands({**released_cell, ("1130-P", None, None, 1, ours): 33333333333333.35,
                  ("6970", None, None, 1, ours): 33333333333333.35},
                 {**unnamed, (ours, 1, None, ()): 33333333333333.35})
    r = await _return(client, auth, doc, released, 1)
    assert r.status_code == 200, r.text
    # The release's shipping names no parcel, so its goods take it off their account naming
    # the parcel and line that left: the account holds none of it on any fund, cell by cell
    # the release's record and what left stand side by side.
    await stands({**released_cell, ("1130-P", None, None, 1, released): -33333333333333.36,
                  ("1130-P", None, None, 1, ours): 33333333333333.35, ("6970", None, None, 1, ours): 33333333333333.35,
                  ("6970", None, None, 1, released): 33333333333333.36},
                 {**unnamed, (ours, 1, None, ()): 33333333333333.35})
    assert await _held_by_fund(session, auth, {}, "1130-P", "6970") == {
        ("1130-P", None): 33333333333343.35, ("6970", None): 66666666666666.71}
