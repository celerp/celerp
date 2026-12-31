"""The owner's customer-return scenarios, each read through the books: journal balances,
inventory values, where the returned goods came from and which operation took them in."""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select

from celerp.accounting_roles import VALUED_FROM_KEY
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from celerp.services.fulfill import returned_from
from migration_support import real_client, real_engine  # noqa: F401  (fixtures)
from stock_books import assert_settled
from test_consignment_in_sale import COGS, PAYABLE, PURCHASED, _books, _consign, _posted, _sell, _settled
from test_cost_follows_goods import _invoice, _ship
from test_cost_restatement import _set_cost, _state
from test_credit_and_return_bounds import _cn, _no_sale, _refused, _return
from test_invoice_unshipped_books import _lot
from test_landed_cost_lineage import _location
from test_lot_value_boundary import GAIN, SHRINKAGE, _role
from test_money_stock_and_contact_invariants import _account_net

pytestmark = pytest.mark.asyncio


async def test_only_a_lot_with_units_back_refuses_a_cost_restatement(client, session, auth):
    """A return of one lot of a SKU leaves the cost of the SKU's other sold lots open to a
    correction; only the lot whose units came back refuses, naming the credit note."""
    sku = f"RRS-{uuid.uuid4().hex[:4]}"
    a, b = await _lot(client, auth, sku, 1, 30.0), await _lot(client, auth, sku, 1, 30.0)
    inv = await _invoice(client, auth, [(a, sku, 1), (b, sku, 1)])
    await _ship(client, auth, inv, a, b)
    cn = await _cn(client, auth, inv, [{"sku": sku, "qty": 1}])
    assert (await _return(client, auth, cn, sku, 1, a)).status_code == 200
    refused = await _set_cost(client, auth, a, 36.0)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["message_key"] == "inventory.err_restate_returned", refused.text
    allowed = await _set_cost(client, auth, b, 36.0)
    assert allowed.status_code == 200, allowed.text


async def _net(session, auth, role: str) -> Decimal:
    return Decimal(str(await _account_net(session, auth["company_id"], await _role(session, auth, role)))).quantize(Decimal("0.01"))


async def _sold(client, auth, sku: str, qty: float, cost: float, **fields) -> tuple[str, str]:
    """A lot of ``qty`` units costing ``cost`` in all, invoiced at 40 a unit and shipped."""
    lot = await _lot(client, auth, sku, qty, cost, **fields)
    inv = await _invoice(client, auth, [(lot, sku, qty)])
    await _ship(client, auth, inv, lot)
    return lot, inv


async def _memo(client, auth, inv: str | None, lines: list[tuple[str, float, float]], sell_by: str = "piece") -> str:
    """A finalized credit note on ``inv`` for ``lines`` (sku, qty, unit price)."""
    items = [{"sku": sku, "name": "Lot", "quantity": q, "unit_price": p, "line_total": q * p, "sell_by": sell_by}
             for sku, q, p in lines]
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "credit_note", **({"original_doc_id": inv} if inv else {}), "ref_id": f"CN-{uuid.uuid4().hex[:6]}",
        "line_items": items, "total": sum(i["line_total"] for i in items)})
    assert r.status_code == 200, r.text
    cn = r.json()["id"]
    f = await client.post(f"/docs/{cn}/finalize", headers=auth["headers"])
    assert f.status_code == 200, f.text
    return cn


async def _valued_from(session, auth, item_id: str) -> str | None:
    """The sold lot a returned lot was valued from, as its creation recorded it."""
    session.expire_all()
    row = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == item_id,
        LedgerEntry.event_type == "item.created"))).scalars().first()
    return (row.metadata_ or {}).get(VALUED_FROM_KEY)


async def _receipts(session, auth, cn: str) -> int:
    session.expire_all()
    return len((await session.execute(select(LedgerEntry.id).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == cn,
        LedgerEntry.event_type == "doc.return_received"))).all())


async def test_row2_goods_come_back_with_no_refund(client, session, auth):
    """A memo crediting nothing still takes the goods in: the sale's booked cost comes off cost
    of sales and back into stock, and receivables and revenue are untouched by the receipt."""
    sku = f"R02-{uuid.uuid4().hex[:4]}"
    lot, inv = await _sold(client, auth, sku, 1, 30.0)
    cn = await _memo(client, auth, inv, [(sku, 1, 0.0)])
    cogs, ar, revenue = await _net(session, auth, "cogs"), await _net(session, auth, "receivable"), await _net(session, auth, "sales_revenue")
    r = await _return(client, auth, cn, sku, 1)
    assert r.status_code == 200, r.text
    assert r.json()["total_cogs_reversed"] == "30.00", r.text
    back = r.json()["received_items"][0]
    assert await _valued_from(session, auth, back["item_id"]) == lot
    assert await _net(session, auth, "cogs") == cogs - 30
    assert (await _net(session, auth, "receivable"), await _net(session, auth, "sales_revenue")) == (ar, revenue)
    assert (await _state(session, auth, cn))["total"] == 0.0
    assert await _receipts(session, auth, cn) == 1
    await assert_settled(client, session, auth)


async def test_row4_a_different_product_comes_back_as_itself(client, session, auth):
    """The memo credits product A; product B came back. B is received as B at its own stock
    cost as a stock gain, A's sale keeps its whole cost of sales and the memo is unchanged."""
    a_sku, b_sku = f"R4A-{uuid.uuid4().hex[:4]}", f"R4B-{uuid.uuid4().hex[:4]}"
    a, inv = await _sold(client, auth, a_sku, 1, 30.0)
    await _lot(client, auth, b_sku, 1, 20.0)
    cn = await _memo(client, auth, inv, [(a_sku, 1, 40.0)])
    cogs = await _net(session, auth, "cogs")
    back = await _no_sale(session, auth, await _return(client, auth, cn, b_sku, 1), 20.0, b_sku)
    state = await _state(session, auth, back["item_id"])
    assert (state["sku"], await _valued_from(session, auth, back["item_id"])) == (b_sku, None)
    assert await _net(session, auth, "cogs") == cogs
    session.expire_all()
    assert (await returned_from(session, uuid.UUID(str(auth["company_id"])), [a])).get(a, (0, 0))[0] == 0
    assert (await _state(session, auth, cn))["total"] == 40.0
    await assert_settled(client, session, auth)


async def test_row6_a_parent_lot_named_resolves_to_the_lot_split_from_it_and_shipped(client, session, auth):
    sku = f"R06-{uuid.uuid4().hex[:4]}"
    parent = await _lot(client, auth, sku, 2, 80.0)
    r = await client.post(f"/items/{parent}/split", headers=auth["headers"], json={"children": [{"quantity": 1}]})
    assert r.status_code == 200, r.text
    child = r.json()["children"][0]["id"]
    inv = await _invoice(client, auth, [(child, sku, 1)])
    await _ship(client, auth, inv, child)
    cn = await _memo(client, auth, inv, [(sku, 1, 40.0)])
    r = await _return(client, auth, cn, sku, 1, parent)
    assert r.status_code == 200, r.text
    assert r.json()["total_cogs_reversed"] == "40.00", r.text
    back = r.json()["received_items"][0]
    assert not back.get("no_sale")
    assert await _valued_from(session, auth, back["item_id"]) == child
    session.expire_all()
    assert (await returned_from(session, uuid.UUID(str(auth["company_id"])), [child]))[child] == (Decimal(1), Decimal("40.00"))
    await assert_settled(client, session, auth)


async def test_row10_fractional_partial_returns_telescope_to_the_booked_cost(client, session, auth):
    """0.3 kg sold at 10.00 comes back 0.1 kg at a time: the three reversals add up to 10.00
    exactly, cost of sales is back where it was before the sale, and nothing more comes back
    off the sale on a later receipt."""
    sku = f"R10-{uuid.uuid4().hex[:4]}"
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": sku, "name": "Lot", "quantity": 0.3, "sell_by": "kg", "status": "available", "cost_total": 10.0})
    assert r.status_code == 200, r.text
    lot = r.json()["id"]
    cogs = await _net(session, auth, "cogs")
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "ref_id": f"INV-{uuid.uuid4().hex[:6]}", "total": 12.0, "line_items": [
            {"entity_id": lot, "sku": sku, "name": "Lot", "quantity": 0.3, "sell_by": "kg", "unit_price": 40.0, "line_total": 12.0}]})
    assert r.status_code == 200, r.text
    inv = r.json()["id"]
    assert (await client.post(f"/docs/{inv}/finalize", headers=auth["headers"])).status_code == 200
    await _ship(client, auth, inv, lot)
    assert await _net(session, auth, "cogs") == cogs + 10
    cn = await _memo(client, auth, inv, [(sku, 0.3, 40.0)], sell_by="kg")
    reversed_ = []
    for _ in range(3):
        r = await _return(client, auth, cn, sku, 0.1)
        assert r.status_code == 200, r.text
        reversed_.append(Decimal(r.json()["total_cogs_reversed"]))
    assert sum(reversed_) == Decimal("10.00"), reversed_
    assert await _net(session, auth, "cogs") == cogs
    session.expire_all()
    assert (await returned_from(session, uuid.UUID(str(auth["company_id"])), [lot]))[lot] == (Decimal("0.3"), Decimal("10.00"))
    assert await _receipts(session, auth, cn) == 3
    await assert_settled(client, session, auth)


async def test_row15_a_returned_lot_sold_again_costs_what_it_came_back_at(client, session, auth):
    sku = f"R15-{uuid.uuid4().hex[:4]}"
    lot, inv = await _sold(client, auth, sku, 1, 30.0)
    cn = await _memo(client, auth, inv, [(sku, 1, 40.0)])
    r = await _return(client, auth, cn, sku, 1)
    assert r.status_code == 200, r.text
    back = r.json()["received_items"][0]["item_id"]
    cogs = await _net(session, auth, "cogs")
    again = await _invoice(client, auth, [(back, sku, 1)])
    await _ship(client, auth, again, back)
    assert await _net(session, auth, "cogs") == cogs + 30
    assert await _valued_from(session, auth, back) == lot
    await assert_settled(client, session, auth)


async def _company_stock(session, auth, item_id: str, cost: float) -> None:
    """A lot a return wrote with no sale behind it: the company's own stock at ``cost``, on
    the account bought stock takes, owing no consignor and coming from no other lot."""
    state = await _state(session, auth, item_id)
    assert state.get("consignment_flag") != "in" and not state.get("consignor_contact_id"), state
    assert not state.get("consignor_payable_code") and not state.get("returned_from"), state
    assert state["inventory_account_code"] == PURCHASED and state["cost_total"] == cost, state


async def test_row16_consigned_goods_go_back_on_consignment_and_a_unit_past_the_sale_is_company_stock(
        client, session, auth):
    """Two consigned units sold, three come back: the two go back on consignment with the
    payable restored, and the third, which no sale sent out, is the company's own stock at
    the product's cost, booked as a stock gain, and sells again off inventory."""
    _consignment, lot = await _consign(client, session, auth)
    doc = await _sell(client, session, auth, lot)
    sku = (await _state(session, auth, lot))["sku"]
    cn = await _memo(client, auth, doc, [(sku, 2, 40.0)])
    gain = await _net(session, auth, GAIN)
    r = await _return(client, auth, cn, sku, 3, lot)
    assert r.status_code == 200, r.text
    items = {bool(b.get("no_sale")): b for b in r.json()["received_items"]}
    assert (items[False]["quantity"], items[True]["quantity"]) == (2.0, 1.0), items
    assert (await _state(session, auth, items[False]["item_id"]))["consignment_flag"] == "in"
    await _company_stock(session, auth, items[True]["item_id"], 5.0)
    assert await _books(session, auth, PAYABLE, COGS) == {PAYABLE: 0.0, COGS: 0.0}
    assert await _net(session, auth, GAIN) == gain - 5
    await _settled(client, session, auth)
    again = await _invoice(client, auth, [(items[True]["item_id"], sku, 1)])
    await _ship(client, auth, again, items[True]["item_id"])
    assert await _books(session, auth, PAYABLE, COGS) == {PAYABLE: 0.0, COGS: 5.0}
    await _settled(client, session, auth)


async def test_a_unit_with_no_sale_named_by_a_consigned_lot_is_company_stock(client, session, auth):
    """The only lot of a SKU is held on consignment and never sold; a memo on no invoice takes
    one unit back naming that lot. The unit is the company's own stock at the product's cost
    with its stock gain, never the consignor's, and it sells again off inventory."""
    _consignment, lot = await _consign(client, session, auth)
    sku = (await _state(session, auth, lot))["sku"]
    for named in (None, lot):
        cn = await _memo(client, auth, None, [(sku, 1, 40.0)])
        gain = await _net(session, auth, GAIN)
        back = await _no_sale(session, auth, await _return(client, auth, cn, sku, 1, named), 5.0, sku)
        await _company_stock(session, auth, back["item_id"], 5.0)
        assert await _net(session, auth, GAIN) == gain - 5
    assert await _books(session, auth, PAYABLE) == {PAYABLE: 0.0}
    await _settled(client, session, auth)
    cogs = await _net(session, auth, "cogs")
    again = await _invoice(client, auth, [(back["item_id"], sku, 1)])
    await _ship(client, auth, again, back["item_id"])
    assert await _net(session, auth, "cogs") == cogs + 5
    assert await _books(session, auth, PAYABLE) == {PAYABLE: 0.0}
    await _settled(client, session, auth)


async def test_row17_a_return_with_units_past_the_sale_survives_undo_rebuild_and_restore(
        real_engine, real_client, tmp_path, monkeypatch):
    """One unit back off its sale and one no sale sent out: rebuilding the company gives the
    stored states, its backup restores as a new company with the same states and books, and
    an undo in the copy takes each unit back where it came from."""
    from migration_support import maker
    from test_company_backup import _bk_local, _bk_restore_new, _bk_setup
    from test_helpers import provision_company_books
    from test_unknown_cost_lifecycle import _normalized, _replays, _states

    from company_backup_support import download, token
    from celerp.services.lot_origin import place_company_stock

    _bk_local(monkeypatch, tmp_path)
    user, cid, tok = await _bk_setup(real_engine)
    auth = {"headers": {"Authorization": f"Bearer {tok}"}, "company_id": cid}
    sku = f"R17-{uuid.uuid4().hex[:4]}"
    async with maker(real_engine)() as s:
        await provision_company_books(s, cid)
        await place_company_stock(s, cid)
        await s.commit()
        _lot_id, inv = await _sold(real_client, auth, sku, 1, 30.0)
        cn = await _memo(real_client, auth, inv, [(sku, 1, 40.0)])
        r = await _return(real_client, auth, cn, sku, 2)
        assert r.status_code == 200, r.text
        assert r.json()["total_cogs_reversed"] == "30.00"
        await _replays(s, cid)
        held = _normalized((await _states(s, cid)).values())
        books = (await _net(s, auth, "cogs"), await _net(s, auth, GAIN))
        await assert_settled(real_client, s, auth)

    copy = await _bk_restore_new(real_client, tok, await download(real_client, tok))
    auth_c = {"headers": {"Authorization": f"Bearer {await token(real_engine, user, copy)}"}, "company_id": copy}
    async with maker(real_engine)() as s:
        assert _normalized((await _states(s, copy)).values()) == held
        await _replays(s, copy)
        assert (await _net(s, auth_c, "cogs"), await _net(s, auth_c, GAIN)) == books
        cn_c = next(k for k, st in (await _states(s, copy)).items() if st.get("return_received_items"))
    u = await real_client.delete(f"/docs/{cn_c}/receive-return", headers=auth_c["headers"])
    assert u.status_code == 200, u.text
    async with maker(real_engine)() as s:
        assert (await _net(s, auth_c, "cogs"), await _net(s, auth_c, GAIN)) == (books[0] + 30, Decimal("0.00"))
        assert not (await _states(s, copy))[cn_c].get("return_received_items")
        await assert_settled(real_client, s, auth_c)
        await _replays(s, copy)


async def test_a_product_first_taken_back_at_no_value_is_placed_and_comes_back_again(client, session, auth):
    """A product no sale sent out is taken back at a typed value of 0 (damaged goods), then
    again at 5: both lots are company stock on the purchased inventory account, the first at
    0 with no posting, the second booked as a stock gain of 5, and no refusal comes between."""
    sku = f"RZ-{uuid.uuid4().hex[:4]}"
    lots = []
    for value in (0, 5):
        cn = await _memo(client, auth, None, [(sku, 1, 40.0)])
        gain = await _net(session, auth, GAIN)
        r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
            "items": [{"sku": sku, "quantity": 1, "unit_cost": value}], "idempotency_key": f"rz-{uuid.uuid4()}"})
        assert r.status_code == 200, r.text
        back = r.json()["received_items"][0]
        await _company_stock(session, auth, back["item_id"], float(value))
        assert await _net(session, auth, GAIN) == gain - value
        lots.append(back["item_id"])
    await _settled(client, session, auth)


async def _ledger(session, auth, codes: set[str]) -> dict[str, float]:
    """Every account a return and an undo touch: the lots' own, consignor payable, cost of
    sales, stock gains and shrinkage."""
    roles = [await _role(session, auth, r) for r in ("cogs", GAIN, SHRINKAGE)]
    return await _books(session, auth, PAYABLE, *roles, *sorted(codes))


async def test_an_undo_takes_back_what_the_receipt_booked_after_the_returned_lots_cost_changed(
        client, session, auth):
    """A return comes in, the returned lots' cost is corrected, then the receipt is undone: the
    books are what they were before the receipt, for a sold owned unit, a unit past the sale
    and consigned units, with no value left on any account the lots carried."""
    sku = f"RU-{uuid.uuid4().hex[:4]}"
    lot, inv = await _sold(client, auth, sku, 1, 30.0)
    _consignment, clot = await _consign(client, session, auth)
    cdoc = await _sell(client, session, auth, clot)
    csku = (await _state(session, auth, clot))["sku"]
    memos = [(await _memo(client, auth, inv, [(sku, 1, 40.0)]), sku, 2, None),
             (await _memo(client, auth, cdoc, [(csku, 2, 40.0)]), csku, 2, clot)]
    codes = {PURCHASED, *filter(None, [(await _state(session, auth, lot)).get("inventory_account_code")])}
    before = await _ledger(session, auth, codes)
    for cn, item_sku, qty, named in memos:
        r = await _return(client, auth, cn, item_sku, qty, named)
        assert r.status_code == 200, r.text
        for back in r.json()["received_items"]:
            state = await _state(session, auth, back["item_id"])
            codes.add(state.get("inventory_account_code") or PURCHASED)
            fix = await _set_cost(client, auth, back["item_id"], state["cost_total"] + 15)
            assert fix.status_code == 200, fix.text
    assert await _ledger(session, auth, codes) != before
    for cn, *_ in memos:
        u = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
        assert u.status_code == 200, u.text
    assert await _ledger(session, auth, codes) == before
    await _settled(client, session, auth)


async def test_spec2_a_partial_refund_takes_back_the_whole_cost_of_the_goods_returned(client, session, auth):
    """Two units sold at 40 come back on a memo crediting 30 each (a restocking fee kept): the
    goods come back at what the sale relieved and the memo still credits 60."""
    sku = f"RPF-{uuid.uuid4().hex[:4]}"
    _lot_id, inv = await _sold(client, auth, sku, 2, 50.0)
    cn = await _memo(client, auth, inv, [(sku, 2, 30.0)])
    r = await _return(client, auth, cn, sku, 2)
    assert r.status_code == 200, r.text
    assert r.json()["total_cogs_reversed"] == "50.00", r.text
    assert (await _state(session, auth, cn))["total"] == 60.0
    await assert_settled(client, session, auth)


async def test_spec2_a_warranty_replacement_returns_one_unit_and_ships_another(client, session, auth):
    """The faulty unit comes back on a memo crediting nothing and a replacement ships on an
    invoice charging nothing: cost of sales ends at the replacement's cost alone."""
    sku = f"RWR-{uuid.uuid4().hex[:4]}"
    cogs = await _net(session, auth, "cogs")
    _faulty, inv = await _sold(client, auth, sku, 1, 30.0)
    cn = await _memo(client, auth, inv, [(sku, 1, 0.0)])
    assert (await _return(client, auth, cn, sku, 1)).status_code == 200
    spare = await _lot(client, auth, sku, 1, 32.0)
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "ref_id": f"INV-{uuid.uuid4().hex[:6]}", "total": 0.0,
        "line_items": [{"entity_id": spare, "sku": sku, "name": "Lot", "quantity": 1, "unit_price": 0.0, "line_total": 0.0}]})
    assert r.status_code == 200, r.text
    assert (await client.post(f"/docs/{r.json()['id']}/finalize", headers=auth["headers"])).status_code == 200
    await _ship(client, auth, r.json()["id"], spare)
    assert await _net(session, auth, "cogs") == cogs + 32
    await assert_settled(client, session, auth)


async def test_spec2_goods_worth_less_come_back_at_their_booked_cost_then_are_written_down(client, session, auth):
    """The reversal is the sale's booked cost; the lower recoverable value is a separate cost
    correction on the returned lot, which leaves the reversal as it was."""
    sku = f"RDV-{uuid.uuid4().hex[:4]}"
    _lot_id, inv = await _sold(client, auth, sku, 1, 30.0)
    cn = await _memo(client, auth, inv, [(sku, 1, 40.0)])
    cogs = await _net(session, auth, "cogs")
    r = await _return(client, auth, cn, sku, 1)
    assert r.status_code == 200, r.text
    back = r.json()["received_items"][0]["item_id"]
    assert await _net(session, auth, "cogs") == cogs - 30
    w = await _set_cost(client, auth, back, 12.0)
    assert w.status_code == 200, w.text
    assert (await _state(session, auth, back))["cost_total"] == 12.0
    assert await _net(session, auth, "cogs") == cogs - 30
    await assert_settled(client, session, auth)


async def test_company_isolation_another_companys_memo_and_lot_are_never_reached(client, session, auth):
    from test_contact_note_target import _other_company
    sku = f"RCI-{uuid.uuid4().hex[:4]}"
    lot, inv = await _sold(client, auth, sku, 1, 30.0)
    cn = await _memo(client, auth, inv, [(sku, 1, 40.0)])
    other = {"headers": await _other_company(client, auth["headers"])}
    r = await _return(client, other, cn, sku, 1)
    assert r.status_code == 404, r.text
    mine = await _memo(client, other, None, [(sku, 1, 40.0)])
    params = await _refused(session, await _return(client, other, mine, sku, 1, lot), "documents.err_return_lot_unknown")
    assert params["lot"] == lot
    assert await _receipts(session, auth, cn) == 0
    assert (await _state(session, auth, lot))["status"] == "sold"


async def _as_released(session, auth, cn: str, key: str, lot: str) -> None:
    """Give a receipt and the later value postings on its lot the shape releases up to v2.5.2
    recorded: the receipt's entry keyed on the returned lot's last id segment, and the lot's
    value postings naming the lot only in their entry id (no lot_id in their metadata)."""
    from sqlalchemy import update

    from celerp.models.projections import Projection

    cid = auth["company_id"]
    old, released = f"je:auto:{cn}:return:{key}", f"je:auto:{cn}:return:{lot.split(':')[-1]}"
    for model in (Projection, LedgerEntry):
        await session.execute(update(model).where(model.company_id == cid, model.entity_id == old)
                              .values(entity_id=released))
    rows = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == cid, LedgerEntry.event_type == "acc.journal_entry.created",
        LedgerEntry.entity_id.startswith(f"je:auto:{lot}:")))).scalars().all()
    assert rows
    for r in rows:
        r.metadata_ = {k: v for k, v in (r.metadata_ or {}).items() if k != "lot_id"}
    await session.commit()


async def test_an_undo_after_upgrade_takes_back_a_receipt_a_release_recorded(client, session, auth):
    """A receipt and a cost correction on its lot recorded as a release up to v2.5.2 wrote them
    are taken back by an undo after the upgrade: the undo finds them by what their entries
    record, so every account is what it was before the receipt."""
    sku = f"RV-{uuid.uuid4().hex[:4]}"
    lot, inv = await _sold(client, auth, sku, 1, 30.0)
    cn = await _memo(client, auth, inv, [(sku, 1, 40.0)])
    codes = {PURCHASED, *filter(None, [(await _state(session, auth, lot)).get("inventory_account_code")])}
    before = await _ledger(session, auth, codes)
    key = f"r-{uuid.uuid4().hex}"
    r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
        "items": [{"sku": sku, "quantity": 1}], "idempotency_key": key})
    assert r.status_code == 200, r.text
    back = r.json()["received_items"][0]["item_id"]
    state = await _state(session, auth, back)
    codes.add(state.get("inventory_account_code") or PURCHASED)
    fix = await _set_cost(client, auth, back, state["cost_total"] + 15)
    assert fix.status_code == 200, fix.text
    await _as_released(session, auth, cn, key, back)
    assert await _ledger(session, auth, codes) != before
    u = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert u.status_code == 200, u.text
    assert await _ledger(session, auth, codes) == before
    await _settled(client, session, auth)


async def _undone_as_released(session, auth, cn: str, part: Decimal) -> None:
    """Give credit note ``cn``'s undo the shape a release recorded on the corpus: it took back
    only ``part`` of every line its receipt booked, so the rest of that receipt's reversal
    stands on the books though its lot is gone."""
    from celerp.models.projections import Projection

    session.expire_all()
    row = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"],
        Projection.entity_id.startswith(f"je:auto:{cn}:return:undo:")))).scalars().one()
    scale = lambda v: float((Decimal(str(v or 0)) * part).quantize(Decimal("0.01")))  # noqa: E731
    row.state = {**row.state, "entries": [{**e, "debit": scale(e.get("debit")), "credit": scale(e.get("credit"))}
                                          for e in row.state["entries"]]}
    await session.commit()


async def _half_undone(client, session, auth, inv: str, sku: str, part: Decimal) -> None:
    """One unit of ``sku`` comes back on a credit note on ``inv`` and a release undid that
    receipt taking back ``part`` of what it booked."""
    undone = await _memo(client, auth, inv, [(sku, 1, 40.0)])
    assert (await _return(client, auth, undone, sku, 1)).status_code == 200
    u = await client.delete(f"/docs/{undone}/receive-return", headers=auth["headers"])
    assert u.status_code == 200, u.text
    await _undone_as_released(session, auth, undone, part)


@pytest.mark.parametrize(("part", "undone_first"), [
    (Decimal("0.5"), False), (Decimal("0.5"), True), (Decimal("1.5"), False), (Decimal("1.5"), True)])
async def test_a_return_never_takes_back_more_than_the_sale_still_books_after_a_released_undo(
        client, session, auth, part, undone_first):
    """Two units sold at 10.00 each; one comes back (10.00), the other comes back and a release
    undid that receipt taking back ``part`` of it (5.00, or 15.00 when the release took back
    more than its receipt booked), in either order. The unit that comes back last takes back
    exactly what the sale still books: cost of sales is where it was before the sale, never
    past it either way, and the lot is valued at what came off cost of sales."""
    sku = f"RRU-{uuid.uuid4().hex[:4]}"
    cogs = await _net(session, auth, "cogs")
    _lot_id, inv = await _sold(client, auth, sku, 2, 20.0)
    assert await _net(session, auth, "cogs") == cogs + 20
    if undone_first:
        await _half_undone(client, session, auth, inv, sku, part)
    first = await _memo(client, auth, inv, [(sku, 1, 40.0)])
    assert (await _return(client, auth, first, sku, 1)).json()["total_cogs_reversed"] == "10.00"
    if not undone_first:
        await _half_undone(client, session, auth, inv, sku, part)
    left = (10 * part).quantize(Decimal("0.01"))  # what the sale still books: 20 - 10 - 10 + 10 * part
    assert await _net(session, auth, "cogs") == cogs + left
    last = await _memo(client, auth, inv, [(sku, 1, 40.0)])
    r = await _return(client, auth, last, sku, 1)
    assert r.status_code == 200, r.text
    assert Decimal(r.json()["total_cogs_reversed"]) == left, r.text
    assert await _net(session, auth, "cogs") == cogs
    assert Decimal(str((await _state(session, auth, r.json()["received_items"][0]["item_id"]))["cost_total"])) == left


async def test_a_consigned_return_never_takes_back_more_than_the_sale_still_books_after_a_released_undo(
        client, session, auth):
    """The same on consigned goods, where a return puts the cost back on the consignor payable:
    two units sold at 5.00, one back (5.00), one back and undone by a release taking back only
    2.50; the last unit restores the 2.50 the sale still owes the consignor, never 5.00."""
    _consignment, lot = await _consign(client, session, auth)
    doc = await _sell(client, session, auth, lot)
    sku = (await _state(session, auth, lot))["sku"]
    first = await _memo(client, auth, doc, [(sku, 1, 40.0)])
    assert (await _return(client, auth, first, sku, 1, lot)).json()["total_cogs_reversed"] == "5.00"
    undone = await _memo(client, auth, doc, [(sku, 1, 40.0)])
    assert (await _return(client, auth, undone, sku, 1, lot)).status_code == 200
    u = await client.delete(f"/docs/{undone}/receive-return", headers=auth["headers"])
    assert u.status_code == 200, u.text
    await _undone_as_released(session, auth, undone, Decimal("0.5"))
    assert (await _books(session, auth, COGS))[COGS] == 2.5
    last = await _memo(client, auth, doc, [(sku, 1, 40.0)])
    r = await _return(client, auth, last, sku, 1, lot)
    assert r.status_code == 200, r.text
    assert r.json()["total_cogs_reversed"] == "2.50", r.text
    assert await _books(session, auth, PAYABLE, COGS) == {PAYABLE: 0.0, COGS: 0.0}


async def _receipt_as_released(session, auth, cn: str, scale: Decimal) -> None:
    """Give credit note ``cn``'s one standing receipt the value an older release recorded for
    it: every line of its entry times ``scale``, so it took back more than its sale relieved."""
    from celerp.models.projections import Projection

    session.expire_all()
    row = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_id.startswith(f"je:auto:{cn}:return:"),
        Projection.entity_id.notlike("%:undo:%")))).scalars().one()
    times = lambda v: float((Decimal(str(v or 0)) * scale).quantize(Decimal("0.01")))  # noqa: E731
    row.state = {**row.state, "entries": [{**e, "debit": times(e.get("debit")), "credit": times(e.get("credit"))}
                                          for e in row.state["entries"]]}
    await session.commit()


async def test_an_undone_receipt_booked_past_its_sale_names_the_rest_on_its_credit_note(client, session, auth):
    """One unit sold at 10.00 comes back on a credit note whose receipt a release recorded at
    15.00 and whose undo took back nothing, so 15.00 stands reversed against a sale that
    relieved 10.00. The unit comes back again on the same note: the note names what its books
    hold past the sale's 10.00 as its excess, never only the part the sale could take, and
    every entry still balances."""
    sku = f"RUL-{uuid.uuid4().hex[:4]}"
    _lot_id, inv = await _sold(client, auth, sku, 1, 10.0)
    cogs = await _net(session, auth, "cogs")
    cn = await _memo(client, auth, inv, [(sku, 1, 40.0)])
    assert (await _return(client, auth, cn, sku, 1)).json()["total_cogs_reversed"] == "10.00"
    await _receipt_as_released(session, auth, cn, Decimal("1.5"))
    u = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert u.status_code == 200, u.text
    await _undone_as_released(session, auth, cn, Decimal(0))
    r = await _return(client, auth, cn, sku, 1)
    assert r.status_code == 200, r.text
    held = cogs - await _net(session, auth, "cogs")  # what the note's standing entries took off cost of sales
    excess = (await client.get(f"/docs/{cn}", headers=auth["headers"])).json().get("return_excess")
    assert [Decimal(x["value"]) for x in excess or []] == [held - 10], excess
    for je in await _posted(session, auth):
        assert sum(Decimal(str(e.get("debit") or 0)) for e in je["entries"]) == \
            sum(Decimal(str(e.get("credit") or 0)) for e in je["entries"]), je


async def _location_of(session, auth, item_id: str) -> str | None:
    session.expire_all()
    row = await session.get(Projection, {"company_id": uuid.UUID(str(auth["company_id"])), "entity_id": item_id})
    return str(row.location_id) if row.location_id else None


async def test_returned_goods_come_back_to_the_location_they_left(client, session, auth):
    """Part of a lot is sold from a warehouse and comes back on a credit note: the returned
    lot stands in that warehouse."""
    sku, place = f"RLOC-{uuid.uuid4().hex[:4]}", await _location(client, auth)
    lot, inv = await _sold(client, auth, sku, 3, 30.0, location_id=place)
    cn = await _memo(client, auth, inv, [(sku, 1, 40.0)])
    r = await _return(client, auth, cn, sku, 1)
    assert r.status_code == 200, r.text
    assert await _location_of(session, auth, lot) == place
    assert await _location_of(session, auth, r.json()["received_items"][0]["item_id"]) == place


async def test_an_undone_shipment_leaves_the_goods_at_the_location_they_left(client, session, auth):
    """Units carved off a lot to ship, then taken back, stand where that lot stands."""
    sku, place = f"ULOC-{uuid.uuid4().hex[:4]}", await _location(client, auth)
    lot = await _lot(client, auth, sku, 5, 50.0, location_id=place)
    inv = await _invoice(client, auth, [(lot, sku, 2)])
    await _ship(client, auth, inv, lot)
    line = (await _state(session, auth, inv))["line_items"][0]["line_id"]
    r = await client.post(f"/docs/{inv}/revert-lines", headers=auth["headers"], json={"line_ids": [line]})
    assert r.status_code == 200, r.text
    [back] = r.json()["reverted"]
    assert (await _state(session, auth, back))["status"] == "available"
    assert await _location_of(session, auth, back) == place


async def test_sold_inventory_leaves_out_the_units_a_customer_returned(client, session, auth):
    """1 of 3 sold units comes back: Sold Inventory shows the 2 still sold, their cost and
    their price; undoing the return shows all 3 again."""
    sku = f"RNET-{uuid.uuid4().hex[:4]}"
    lot, inv = await _sold(client, auth, sku, 3, 30.0)

    async def sold_view() -> tuple:
        body = (await client.get("/items", headers=auth["headers"], params={"status": "sold", "sku": sku})).json()
        [row] = body["items"]
        assert row["id"] == lot
        return row["quantity"], float(row["cost_total"]), float(body["sold_total"])

    assert await sold_view() == (3, 30.0, 120.0)
    cn = await _memo(client, auth, inv, [(sku, 1, 40.0)])
    assert (await _return(client, auth, cn, sku, 1)).status_code == 200
    assert await sold_view() == (2, 20.0, 80.0)
    undone = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert undone.status_code == 200, undone.text
    assert await sold_view() == (3, 30.0, 120.0)


async def _sold_rows(client, headers: dict, sku: str, **params) -> tuple[list[dict], dict]:
    r = await client.get("/items", headers=headers, params={"status": "sold", "sku": sku, **params})
    assert r.status_code == 200, r.text
    return r.json()["items"], r.json()


async def test_sold_quantity_net_without_document_permission(client, session):
    """A role that sees inventory but not documents reads the same units still sold as the
    owner; the price, which comes from the invoice, stays behind its permission."""
    from test_helpers import perm_setup

    sku = f"RNDP-{uuid.uuid4().hex[:4]}"
    ctx = await perm_setup(client, session, currency="USD")
    auth = {"headers": ctx["admin_h"]}
    _lot_id, inv = await _sold(client, auth, sku, 3, 30.0)
    cn = await _memo(client, auth, inv, [(sku, 1, 40.0)])
    assert (await _return(client, auth, cn, sku, 1)).status_code == 200
    denied = await client.patch("/companies/me/role-permissions", headers=auth["headers"],
                                json={"perm_key": "view_documents", "role_key": "operator", "granted": False})
    assert denied.status_code == 200, denied.text
    [owner_row], owner_body = await _sold_rows(client, auth["headers"], sku)
    [row], body = await _sold_rows(client, ctx["operator_h"], sku)
    assert (owner_row["quantity"], row["quantity"]) == (2, 2)
    assert owner_row["sold_price"] == 40.0 and "sold_total" in owner_body
    assert "sold_price" not in row and "sold_total" not in body
    assert "cost_total" not in row


async def test_sold_cost_equals_sale_relief_less_booked_returns(client, session, auth):
    """2 units sold at a cost of 10.01, one comes back at 5.01: the cost left is the 5.00 the
    books still hold as cost of sales, not half of the lot's cost rounded up."""
    sku = f"RNCO-{uuid.uuid4().hex[:4]}"
    lot, inv = await _sold(client, auth, sku, 2, 10.01)
    cn = await _memo(client, auth, inv, [(sku, 1, 40.0)])
    assert (await _return(client, auth, cn, sku, 1)).status_code == 200
    booked = (await returned_from(session, auth["company_id"], [lot]))[lot][1]
    [row], body = await _sold_rows(client, auth["headers"], sku)
    assert Decimal(str(row["cost_total"])) == Decimal("10.01") - booked == await _net(session, auth, "cogs")
    assert Decimal("5.00") in {Decimal(v) for v in body["aggregates"]["price_totals"].values()}


async def test_sold_quantity_search_uses_net_quantity(client, session, auth):
    """A search on quantity in Sold Inventory finds a lot by the quantity it shows."""
    sku = f"RNSQ-{uuid.uuid4().hex[:4]}"
    lot, inv = await _sold(client, auth, sku, 3, 30.0)
    cn = await _memo(client, auth, inv, [(sku, 1, 40.0)])
    assert (await _return(client, auth, cn, sku, 1)).status_code == 200
    found, _ = await _sold_rows(client, auth["headers"], sku, q="qty: 2")
    assert [(r["id"], r["quantity"]) for r in found] == [(lot, 2)]
    assert (await _sold_rows(client, auth["headers"], sku, q="qty: 3"))[0] == []
