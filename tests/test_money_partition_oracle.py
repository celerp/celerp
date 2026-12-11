# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Every part-of-a-whole money split telescopes: whatever the partition of a quantity, the
parts of an amount add up to the whole exactly, and taking every part back restores it
exactly, on the stored lots and in the journal. One oracle drives each split through its real
door (a customer return, a receipt of a bill's landed cost, a return to the supplier, a quantity
cut and its restore) over fixed and seeded random partitions in currencies of 0, 2 and 3
decimal places. Partitions include fractional quantities (0.1 + 0.2, three thirds, mixed) whose
binary sums are not the whole, so a quantity summed in floating point shows up as a cent."""
from __future__ import annotations

import random
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select

from test_bill_money_to_the_cent import _goods, _sell
from test_cost_restatement import _item, _state
from test_money_stock_and_contact_invariants import _auth_company
from test_receipt_accounting import _doc, _finalize, _receive, _return
from test_receive_selected_lines import _stamp_line_ids
from test_return_selected_lines import _return_lines

# A whole that no partition below divides evenly, in each currency's own places.
_WHOLE = {"USD": "100.00", "JPY": "1000", "VND": "1000000", "KWD": "10.001"}
_PRICE = {"USD": "10.01", "JPY": "1001", "VND": "100001", "KWD": "1.001"}
_FIXED = [(1, 1, 1), (2, 1), (1, 2), (1, 1, 1, 1, 1), (2, 2, 3)]
# Fractional parts as a user types them, in kilograms: 0.1 + 0.2 and 0.7 + 0.1 are not 0.3 and
# 0.8 in binary. A float slip in a quantity moves a share by a relative 1e-16, so they share a
# whole large enough (_LARGE) for that to be a minor unit. Only cents reach that: a yen, dong or
# fils whole that large is past what an amount can hold, so those share their usual whole.
_FRACTIONAL = [(0.1, 0.2), (0.1, 0.1, 0.1), (0.7, 0.1, 0.2), (0.333, 0.333, 0.334)]
_LARGE = {"USD": "100000000000000.10"}
_PLACES = {"USD": 2, "JPY": 0, "VND": 0, "KWD": 3}
# A selling price whose amount for every part above is whole in every currency (1000 x 0.333).
_SALE = "1000"


def _partitions(seed: str) -> list[tuple[int, ...]]:
    rng, parts, left = random.Random(seed), [], 7
    while left:
        parts.append(take := rng.randint(1, left))
        left -= take
    return [*_FIXED, *_FRACTIONAL, tuple(parts)]


def _whole(parts) -> float:
    """The quantity the parts make, summed exactly."""
    return float(sum((_d(p) for p in parts), Decimal(0)))


def _amount(currency: str, parts) -> Decimal:
    """The whole the parts share: the large one for fractional parts where the currency has one."""
    return _d((_LARGE if parts in _FRACTIONAL else _WHOLE).get(currency, _WHOLE[currency]))


def _unit(parts) -> str:
    return "kg" if parts in _FRACTIONAL else "piece"


def _goods_value(price: Decimal, qty, currency: str) -> Decimal:
    """What a bill line of ``qty`` at ``price`` books, in the currency's places."""
    return (price * _d(qty)).quantize(Decimal(1).scaleb(-_PLACES[currency]))


def _d(v) -> Decimal:
    return Decimal(str(v or 0))


async def _net(session, company_id, *accounts: str) -> dict[str, Decimal]:
    from celerp.models.projections import Projection

    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "journal_entry"))).scalars().all()
    out = dict.fromkeys(accounts, Decimal(0))
    for p in rows:
        if p.state.get("status") == "posted":
            for e in p.state.get("entries", []):
                if e.get("account") in out or not accounts:
                    out[e["account"]] = out.get(e["account"], Decimal(0)) + _d(e.get("debit")) - _d(e.get("credit"))
    return out if accounts else {code: net for code, net in out.items() if net}


_CURRENCIES = pytest.mark.parametrize("currency", sorted(_WHOLE))


@_CURRENCIES
@pytest.mark.asyncio
async def test_a_customer_return_in_parts_puts_back_exactly_what_the_sale_relieved(client, session, currency):
    auth = await _auth_company(session, currency)
    for parts in _partitions(f"return-{currency}"):
        whole = _amount(currency, parts)
        lot = await _item(client, auth, float(whole), qty=_whole(parts), sell_by=_unit(parts))
        sku = (await _state(session, auth, lot))["sku"]
        stock = (await _net(session, auth["company_id"], "1130-OB"))["1130-OB"]
        invoice = await _sell(client, auth, lot, _whole(parts), _unit(parts), _SALE)
        back = []
        for qty in parts:
            r = await client.post("/docs", headers=auth["headers"], json={
                "doc_type": "credit_note", "original_doc_id": invoice, "total": float(_d(_SALE) * _d(qty)),
                "subtotal": float(_d(_SALE) * _d(qty)), "tax": 0,
                "line_items": [{"name": "Lot", "sku": sku, "quantity": qty, "unit_price": float(_SALE),
                                          "sell_by": _unit(parts)}]})
            assert r.status_code == 200, r.text
            note = r.json()["id"]
            await _finalize(client, auth, note)
            r = await client.post(f"/docs/{note}/receive-return", headers=auth["headers"],
                                  json={"items": [{"sku": sku, "quantity": qty, "item_id": lot}]})
            assert r.status_code == 200, (parts, r.text)
            back.append(r.json()["received_items"][0]["item_id"])
        costs = [_d((await _state(session, auth, b))["cost_total"]) for b in back]
        assert sum(costs) == whole, (currency, parts, costs)
        books = await _net(session, auth["company_id"], "5100", "1130-OB")
        assert books["5100"] == 0, (currency, parts, books)
        assert books["1130-OB"] == stock, (currency, parts, books)


@_CURRENCIES
@pytest.mark.asyncio
async def test_landed_cost_received_in_parts_capitalises_the_charge_and_goes_back_whole(client, session, currency):
    auth = await _auth_company(session, currency)
    price = _d(_PRICE[currency])
    for parts in _partitions(f"landed-{currency}"):
        freight = _amount(currency, parts)
        qty = _whole(parts)
        start = await _net(session, auth["company_id"], "1130-P", "1130-FRT")
        bill = await _doc(client, auth, "bill", [{**_goods(float(price), qty)}], shipping=float(freight))
        await _finalize(client, auth, bill)
        sku = (await _state(session, auth, bill))["line_items"][0]["sku"]
        before = await _net(session, auth["company_id"], "1130-P", "1130-FRT")
        for n in parts:
            r = await _receive(client, auth, bill, {"po_line_index": 0, "sku": sku, "name": "Beads",
                                                    "quantity_received": n})
            assert r.status_code == 200, (parts, r.text)
        lots = (await _state(session, auth, bill))["received_item_ids"]
        carried = [_d((await _state(session, auth, lot))["cost_total"]) for lot in lots]
        assert sum(carried) == freight + _goods_value(price, qty, currency), (currency, parts, carried)
        books = await _net(session, auth["company_id"], "1130-P", "1130-FRT")
        # The receipts move the freight out of clearing into stock, all of it and no more.
        assert books["1130-FRT"] == before["1130-FRT"] - freight, (currency, parts, books)
        assert books["1130-P"] - before["1130-P"] == freight, (currency, parts, books)
        for lot, n in zip(lots, parts):
            r = await _return(client, auth, bill, lot, n, key=str(uuid.uuid4()))
            assert r.status_code == 200, (parts, r.text)
        assert await _net(session, auth["company_id"], "1130-P", "1130-FRT") == start, (currency, parts)


@_CURRENCIES
@pytest.mark.asyncio
async def test_receipts_undone_and_made_again_in_parts_empty_the_clearing_account_and_no_more(
        client, session, currency):
    from fastapi import HTTPException

    from celerp.services import auto_je
    from celerp.services.account_roles import current_settings

    auth = await _auth_company(session, currency)
    price = _d(_PRICE[currency])
    for parts in _partitions(f"landed-again-{currency}"):
        freight = _amount(currency, parts)
        bill = await _doc(client, auth, "bill", [{**_goods(float(price), _whole(parts))}], shipping=float(freight))
        await _finalize(client, auth, bill)
        sku = (await _state(session, auth, bill))["line_items"][0]["sku"]
        before = await _net(session, auth["company_id"], "1130-P", "1130-FRT")

        async def receive_in_parts():
            for n in parts:
                r = await _receive(client, auth, bill, {"po_line_index": 0, "sku": sku, "name": "Beads",
                                                        "quantity_received": n})
                assert r.status_code == 200, (parts, r.text)

        await receive_in_parts()
        r = await client.delete(f"/docs/{bill}/receive", headers=auth["headers"])
        assert r.status_code == 200, r.text
        assert await _net(session, auth["company_id"], "1130-P", "1130-FRT") == before, (currency, parts)
        await receive_in_parts()
        books = await _net(session, auth["company_id"], "1130-P", "1130-FRT")
        assert books["1130-FRT"] == before["1130-FRT"] - freight, (currency, parts, books)
        # The clearing account holds none of the bill's charge now, so a draw of one minor unit
        # more is refused by name rather than posted past it.
        one = Decimal(1).scaleb(-_PLACES[currency])
        with pytest.raises(HTTPException) as refused:
            await auto_je._clearing_lines(session, auth["company_id"], bill,
                                          await current_settings(session, auth["company_id"]),
                                          {None: {"freight": one}}, currency)
        assert refused.value.detail["message_key"] == "landed.err_clearing_overdrawn", refused.value.detail


@_CURRENCIES
@pytest.mark.asyncio
async def test_goods_sent_back_to_the_supplier_in_parts_take_out_exactly_what_came_in(client, session, currency):
    auth = await _auth_company(session, currency)
    price = _d(_PRICE[currency])
    for parts in _partitions(f"supplier-{currency}"):
        freight = _amount(currency, parts)
        qty = _whole(parts)
        start = await _net(session, auth["company_id"], "1130-P", "1130-FRT")
        bill = await _doc(client, auth, "bill", [{**_goods(float(price), qty)}], shipping=float(freight))
        await _finalize(client, auth, bill)
        sku = (await _state(session, auth, bill))["line_items"][0]["sku"]
        r = await _receive(client, auth, bill, {"po_line_index": 0, "sku": sku, "name": "Beads",
                                                "quantity_received": qty})
        assert r.status_code == 200, r.text
        [lot] = (await _state(session, auth, bill))["received_item_ids"]
        assert _d((await _state(session, auth, lot))["cost_total"]) == freight + _goods_value(price, qty, currency), (currency, parts)
        for n in parts:
            r = await _return(client, auth, bill, lot, n, key=str(uuid.uuid4()))
            assert r.status_code == 200, (parts, r.text)
        assert await _net(session, auth["company_id"], "1130-P", "1130-FRT") == start, (currency, parts)


# Goods a bill adds to a lot already on hand go back in parts at what the bill charged for
# them: the lot keeps exactly what it carried before, and the bill's goods and freight leave
# the books exactly.
@_CURRENCIES
@pytest.mark.asyncio
async def test_goods_a_bill_added_to_a_lot_go_back_in_parts_and_the_lot_keeps_its_own(client, session, currency):
    auth = await _auth_company(session, currency)
    price = _d(_PRICE[currency])
    for parts in _partitions(f"topped-{currency}"):
        own = _amount(currency, parts)
        qty = _whole(parts)
        lot = await _item(client, auth, float(own), qty=1, sell_by=_unit(parts))
        start = await _net(session, auth["company_id"], "1130-P", "1130-FRT")
        bill = await _doc(client, auth, "bill", [{"item_id": lot, "name": "Lot", "quantity": qty,
                                                  "unit_price": float(price), "sell_by": _unit(parts)}],
                          shipping=float(_WHOLE[currency]))
        await _finalize(client, auth, bill)
        [line_id] = await _stamp_line_ids(session, auth, bill)
        r = await _receive(client, auth, bill, {"source_line_id": line_id, "quantity_received": qty})
        assert r.status_code == 200, r.text
        for n in parts:
            r = await _return_lines(client, auth, bill, {"line_id": line_id, "quantity_returned": n},
                                    idempotency_key=str(uuid.uuid4()))
            assert r.status_code == 200, (parts, r.text)
        assert await _net(session, auth["company_id"], "1130-P", "1130-FRT") == start, (currency, parts)
        state = await _state(session, auth, lot)
        assert (_d(state["quantity"]), _d(state["cost_total"])) == (1, own), (currency, parts, state)


# Unit prices whose tax comes to just over half a cent at the company's rate, so a share of
# tax rounded per part would credit more than the bill booked by the thirteenth unit.
@pytest.mark.parametrize("currency, rate, price", [("JPY", "0.0067", "37"), ("VND", "0.000039", "6400"),
                                                    ("KWD", "3.254", "0.077")])
@pytest.mark.asyncio
async def test_a_foreign_bill_sent_back_in_parts_takes_its_tax_and_payable_off_exactly(client, session, currency, rate, price):
    """A bill in another currency, taxed, sent back in parts: every account the bill moved
    (payable, input tax, stock, freight, any exchange difference) ends where it started, but
    for its shipping, which the bill still owes and which went to stock shrinkage with the
    goods it was landed on."""
    auth = await _auth_company(session, "USD")
    freight, price = _d(_WHOLE[currency]), _d(price)
    vat = [{"code": "VAT", "rate": 7.0, "order": 1, "is_compound": False, "label": "VAT"}]
    for parts in [*_partitions(f"foreign-{currency}"), (1,) * 13]:
        qty = _whole(parts)
        start = await _net(session, auth["company_id"])
        bill = await _doc(client, auth, "bill", [_goods(float(price), qty)], shipping=float(freight),
                          currency=currency, conversion_rate=float(rate), doc_taxes=vat)
        await _finalize(client, auth, bill)
        sku = (await _state(session, auth, bill))["line_items"][0]["sku"]
        r = await _receive(client, auth, bill, {"po_line_index": 0, "sku": sku, "name": "Beads",
                                                "quantity_received": qty})
        assert r.status_code == 200, r.text
        [lot] = (await _state(session, auth, bill))["received_item_ids"]
        for n in parts:
            r = await _return(client, auth, bill, lot, n, key=str(uuid.uuid4()))
            assert r.status_code == 200, (currency, parts, r.text)
        shipped = (freight * _d(rate)).quantize(Decimal("0.01"))
        end = await _net(session, auth["company_id"])
        moved = {code: end.get(code, Decimal(0)) - start.get(code, Decimal(0)) for code in {*start, *end}}
        assert {code: net for code, net in moved.items() if net} == {"2110": -shipped, "6970": shipped}, (currency, parts)


@_CURRENCIES
@pytest.mark.asyncio
async def test_a_quantity_cut_in_parts_and_its_restore_keep_the_whole(client, session, currency):
    auth = await _auth_company(session, currency)
    for parts in _partitions(f"cut-{currency}"):
        # A whole of 1e14 cut by 0.7 of 2 units keeps a basis past what a cost can store, so the
        # cut takes the usual whole.
        whole = _d(_WHOLE[currency])
        qty = _whole(parts)
        lot = await _item(client, auth, float(whole), qty=qty + 1, sell_by=_unit(parts))
        left = _d(qty) + 1
        for n in parts:
            left -= _d(n)
            r = await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": float(left)})
            assert r.status_code == 200, (parts, r.text)
        r = await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": qty + 1})
        assert r.status_code == 200, (parts, r.text)
        kept = _d((await _state(session, auth, lot))["cost_total"])
        # The units found come back at the lot's average cost, a ratio of its basis: for parts
        # that divide the lot unevenly that ratio is exact only to the basis's places, so the
        # whole comes back to the minor unit, the precision the books carry it at.
        assert (kept.quantize(Decimal(1).scaleb(-_PLACES[currency])) if parts in _FRACTIONAL else kept) == whole, (
            currency, parts, kept)


@_CURRENCIES
@pytest.mark.asyncio
async def test_a_lot_sold_in_parts_costs_exactly_what_it_carried(client, session, currency):
    auth = await _auth_company(session, currency)
    for parts in _partitions(f"sale-{currency}"):
        whole = _amount(currency, parts)
        lot = await _item(client, auth, float(whole), qty=_whole(parts), sell_by=_unit(parts))
        stock = (await _net(session, auth["company_id"], "1130-OB"))["1130-OB"]
        cogs = (await _net(session, auth["company_id"], "5100"))["5100"]
        for n in parts:
            await _sell(client, auth, lot, n, _unit(parts), _SALE)
        books = await _net(session, auth["company_id"], "5100", "1130-OB")
        assert books["5100"] - cogs == whole, (currency, parts, books)
        assert books["1130-OB"] == stock - whole, (currency, parts, books)
