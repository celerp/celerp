"""What a credit note, a shipment and a customer return may take, and what each one books.

A lot that never recorded its inventory account still moves the books when its quantity
changes. Only an issued credit note reduces what the invoice is owed, and undoing it puts
that back; what it settled stays settled through later payments and is not spent again. An
invoice ships what it invoiced less what was credited and already shipped; a customer return
takes back no more than the invoice shipped less what came back already, at the cost the
goods shipped at. A credit note line releases the goods of the invoice line it credits, by
the line's item or its SKU. An invoice ships only the goods it holds itself or that no
invoice from before cost snapshots holds."""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select

from celerp.accounting_roles import VALUED_FROM_KEY
from celerp.models.ledger import LedgerEntry
from celerp.services.lot_origin import LOT_ACCOUNT_FIELD
from stock_books import assert_settled
from ui.i18n import refusal_text, t
from test_cost_follows_goods import _doc_number, _invoice, _ship
from test_cost_restatement import _state
from test_invoice_unshipped_books import _lot
from test_quantity_cost_invariant import _po, _receive
from test_set_aside_older_paths import _held, _net, _strip_snapshot, _unrecorded
from ui.i18n import refusal_text, t

pytestmark = pytest.mark.asyncio


async def _cn(client, auth, invoice: str | None, lines: list[dict], *, finalize: bool = True) -> str:
    """A credit note on ``invoice`` (None: raised on no invoice) for ``lines`` ({sku, qty, lot?}), at 40 a unit."""
    items = [{"name": "Lot", "quantity": li["qty"], "unit_price": 40.0, "line_total": 40.0 * li["qty"],
              "sell_by": "piece", **({"sku": li["sku"]} if li.get("sku") else {}),
              **({"entity_id": li["lot"]} if li.get("lot") else {})} for li in lines]
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "credit_note", **({"original_doc_id": invoice} if invoice else {}), "ref_id": f"CN-{uuid.uuid4().hex[:6]}",
        "line_items": items, "total": sum(i["line_total"] for i in items)})
    assert r.status_code == 200, r.text
    cn = r.json()["id"]
    if finalize:
        f = await client.post(f"/docs/{cn}/finalize", headers=auth["headers"], json={})
        assert f.status_code == 200, f.text
    return cn


async def _outstanding(session, auth, doc: str) -> float:
    session.expire_all()
    return float((await _state(session, auth, doc))["amount_outstanding"])


async def _return(client, auth, cn: str, sku: str, qty: float, lot: str | None = None, *, extra: bool = False):
    return await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
        "items": [{"sku": sku, "quantity": qty, **({"item_id": lot} if lot else {})}], "extra": extra,
        "idempotency_key": f"ret-{uuid.uuid4()}"})


async def _no_sale(session, auth, r, cost: float | set[float], sku: str) -> dict:
    """``r`` received one lot of ``sku`` that no sale sent out, at ``cost`` (or one of a set,
    where lots made in one test transaction tie on age): it takes no cost
    of sales back, carries no sold lot it was valued from, and its value is a stock gain on the
    return's own journal entry."""
    from celerp.models.projections import Projection
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total_cogs_reversed"] == "0.00", body
    [back] = body["received_items"]
    assert back.get("no_sale") is True and back["sku"] == sku, back
    assert back["cost_total"] in (cost if isinstance(cost, set) else {cost}), back
    cost = back["cost_total"]
    made = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == back["item_id"],
        LedgerEntry.event_type == "item.created"))).scalars().one()
    assert VALUED_FROM_KEY not in (made.metadata_ or {}), made.metadata_
    cn = made.metadata_["source_return_cn"]
    session.expire_all()
    entries = [e for je in (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
        Projection.entity_id.like(f"je:auto:{cn}:return:%")))).scalars()
        if je.state.get("status") == "posted" for e in je.state.get("entries") or []]
    gained = sum(Decimal(str(e.get("credit") or 0)) - Decimal(str(e.get("debit") or 0))
                 for e in entries if "stock_gain" in (e.get("account_roles") or []))
    assert gained == Decimal(str(cost)), entries
    return back


# A lot with no recorded inventory account


async def test_adjusting_a_lot_with_no_recorded_account_moves_its_value(client, session, auth):
    sku = f"UNR-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 30.0)
    await _unrecorded(session, auth, lot)
    assert await _net(session, auth, "1130-OB") == 30.0
    r = await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": 1})
    assert r.status_code == 200, r.text
    assert await _net(session, auth, "1130-OB") == 10.0
    assert await _net(session, auth, "6970") == 20.0
    # The account it was booked to is recorded on the lot from then on.
    assert (await _state(session, auth, lot)).get(LOT_ACCOUNT_FIELD) == "1130-OB"
    r = await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": 0})
    assert r.status_code == 200, r.text
    assert await _net(session, auth, "1130-OB") == 0.0
    await assert_settled(client, session, auth)


# Only an issued credit note reduces what the invoice is owed


async def test_a_draft_credit_note_leaves_the_invoice_owed_in_full(client, session, auth):
    sku = f"CNO-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 30.0)
    inv = await _invoice(client, auth, [(lot, sku, 2)])
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": lot, "qty": 1}], finalize=False)
    assert await _outstanding(session, auth, inv) == 80.0
    assert (await client.post(f"/docs/{cn}/finalize", headers=auth["headers"], json={})).status_code == 200
    assert await _outstanding(session, auth, inv) == 40.0
    assert (await client.post(f"/docs/{cn}/void", headers=auth["headers"], json={})).status_code == 200
    assert await _outstanding(session, auth, inv) == 80.0
    assert (await client.post(f"/docs/{cn}/unvoid", headers=auth["headers"], json={})).status_code == 200
    assert await _outstanding(session, auth, inv) == 40.0
    assert (await client.post(f"/docs/{cn}/revert-to-draft", headers=auth["headers"], json={})).status_code == 200
    assert await _outstanding(session, auth, inv) == 80.0
    assert (await client.post(f"/docs/{cn}/finalize", headers=auth["headers"], json={})).status_code == 200
    assert await _outstanding(session, auth, inv) == 40.0
    await assert_settled(client, session, auth)


async def test_a_credit_note_voided_as_a_draft_changes_nothing_owed(client, session, auth):
    sku = f"CND-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 30.0)
    inv = await _invoice(client, auth, [(lot, sku, 2)])
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": lot, "qty": 1}], finalize=False)
    assert (await client.post(f"/docs/{cn}/void", headers=auth["headers"], json={})).status_code == 200
    assert await _outstanding(session, auth, inv) == 80.0
    assert (await client.post(f"/docs/{cn}/unvoid", headers=auth["headers"], json={})).status_code == 200
    assert await _outstanding(session, auth, inv) == 80.0


async def _pay(client, auth, doc: str, amount: float):
    return await client.post(f"/docs/{doc}/payment", headers=auth["headers"], json={
        "amount": amount, "method": "cash", "payment_date": "2026-10-09", "bank_account": "1111"})


async def test_a_payment_after_a_credit_note_owes_what_the_books_owe(client, session, auth):
    sku = f"CNP-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 30.0)
    inv = await _invoice(client, auth, [(lot, sku, 2)])
    await _cn(client, auth, inv, [{"sku": sku, "lot": lot, "qty": 1}])
    assert await _net(session, auth, "1120") == 40.0
    r = await _pay(client, auth, inv, 40.0)
    assert r.status_code == 200, r.text
    assert await _net(session, auth, "1120") == 0.0
    assert await _outstanding(session, auth, inv) == 0.0
    assert (await _state(session, auth, inv))["status"] == "paid"
    await assert_settled(client, session, auth)


async def test_a_credit_note_spent_on_its_invoice_is_not_spent_again(client, session, auth):
    sku = f"CNS-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 30.0)
    inv = await _invoice(client, auth, [(lot, sku, 2)])
    other = await _invoice(client, auth, [(lot, sku, 1)])
    assert (await _pay(client, auth, inv, 60.0)).status_code == 200
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": lot, "qty": 1}])
    # 20 of the 40 clears what the invoice still owed; 20 is left as credit, as in the books.
    assert await _outstanding(session, auth, inv) == 0.0
    assert await _outstanding(session, auth, cn) == 20.0
    r = await client.post(f"/docs/{cn}/apply-to-invoice", headers=auth["headers"],
                          json={"target_doc_id": other, "amount": 40.0})
    assert r.status_code == 409, r.text
    await session.rollback()
    r = await client.post(f"/docs/{cn}/apply-to-invoice", headers=auth["headers"],
                          json={"target_doc_id": other, "amount": 20.0})
    assert r.status_code == 200, r.text
    assert await _outstanding(session, auth, other) == 20.0
    assert await _outstanding(session, auth, cn) == 0.0
    assert await _net(session, auth, "1120") == 20.0
    await assert_settled(client, session, auth)


# Shipping what was not credited


async def test_an_invoice_ships_only_what_was_not_credited(client, session, auth):
    sku = f"SHC-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 30.0)
    inv = await _invoice(client, auth, [(lot, sku, 2)])
    await _cn(client, auth, inv, [{"sku": sku, "lot": lot, "qty": 1}])
    out = await _ship(client, auth, inv, lot)
    shipped = out["fulfilled"]
    assert len(shipped) == 1 and float((await _state(session, auth, shipped[0]))["quantity"]) == 1.0
    assert float((await _state(session, auth, lot))["quantity"]) == 2.0
    assert await _net(session, auth, "5100") == 10.0
    await assert_settled(client, session, auth)


async def test_a_line_credited_in_full_cannot_ship(client, session, auth):
    sku = f"SHF-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 30.0)
    inv = await _invoice(client, auth, [(lot, sku, 2)])
    await _cn(client, auth, inv, [{"sku": sku, "lot": lot, "qty": 2}])
    r = await client.post(f"/docs/{inv}/fulfill-lines", headers=auth["headers"], json={"line_entity_ids": [lot]})
    assert r.status_code == 422, r.text
    await session.rollback()
    detail = str(r.json()["detail"])
    assert "invoiced 2" in detail and "credited 2" in detail and "shipped 0" in detail, detail
    assert float((await _state(session, auth, lot))["quantity"]) == 3.0
    assert await _net(session, auth, "5100") == 0.0


# Customer returns


async def test_goods_the_invoice_never_shipped_come_back_as_a_stock_gain(client, session, auth):
    """The invoice never shipped the lot, so no sale's cost comes back: the unit is received
    as the lot's product at the lot's unit cost (30 over 3), a stock gain, and the lot itself
    is untouched."""
    sku = f"REN-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 30.0)
    inv = await _invoice(client, auth, [(lot, sku, 1)])
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": lot, "qty": 1}])
    await _no_sale(session, auth, await _return(client, auth, cn, sku, 1, lot), 10.0, sku)
    assert float((await _state(session, auth, lot))["quantity"]) == 3.0
    await assert_settled(client, session, auth)


async def test_a_return_comes_back_at_what_shipped_and_no_more_than_shipped(client, session, auth):
    sku = f"RET-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 30.0)
    inv = await _invoice(client, auth, [(lot, sku, 2)])
    # Raised before shipping, so its line names the lot the goods were carved from.
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": lot, "qty": 2}], finalize=False)
    shipped = (await _ship(client, auth, inv, lot))["fulfilled"][0]
    # The lot left behind is valued differently since; the return comes back at what shipped.
    po = await _po(client, auth, [{"item_id": lot, "name": "Lot", "quantity": 1, "unit_price": 40.0}])
    r = await _receive(client, auth, po, lot, 1)
    assert r.status_code == 200, r.text
    assert (await _state(session, auth, lot))["cost_total"] == 50.0
    assert (await client.post(f"/docs/{cn}/finalize", headers=auth["headers"], json={})).status_code == 200
    r = await _return(client, auth, cn, sku, 1, lot)
    assert r.status_code == 200, r.text
    back = r.json()["received_items"][0]
    assert back["cost_total"] == 10.0, back
    made = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == back["item_id"],
        LedgerEntry.event_type == "item.created"))).scalars().one()
    assert (made.metadata_ or {}).get(VALUED_FROM_KEY) == shipped, made.metadata_
    r = await _return(client, auth, cn, sku, 1)
    assert r.status_code == 200, r.text
    assert r.json()["received_items"][0]["cost_total"] == 10.0, r.text
    # A third unit: the invoice shipped two, so it comes in with no sale to take back, at
    # the unit cost of the lot the invoice shipped (20 over 2).
    await _no_sale(session, auth, await _return(client, auth, cn, sku, 1, extra=True), 10.0, sku)
    await assert_settled(client, session, auth)


async def test_a_return_on_no_invoice_comes_back_lot_by_lot_and_no_more_than_sold(client, session, auth):
    """A credit note raised on no invoice takes its return from the SKU's sold lots, each
    no more than it sold less what came back already, each at its own cost."""
    sku = f"RET-{uuid.uuid4().hex[:4]}"
    sold = []
    for cost in (30.0, 10.0):
        lot = await _lot(client, auth, sku, 1, cost)
        sold.append((await _ship(client, auth, await _invoice(client, auth, [(lot, sku, 1)]), lot))["fulfilled"][0])
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "credit_note", "ref_id": f"CN-{uuid.uuid4().hex[:6]}", "total": 80.0,
        "line_items": [{"name": "Lot", "sku": sku, "quantity": 2, "unit_price": 40.0, "line_total": 80.0, "sell_by": "piece"}]})
    assert r.status_code == 200, r.text
    cn = r.json()["id"]
    assert (await client.post(f"/docs/{cn}/finalize", headers=auth["headers"], json={})).status_code == 200
    r = await _return(client, auth, cn, sku, 2)
    assert r.status_code == 200, r.text
    back = r.json()["received_items"]
    assert sorted(b["cost_total"] for b in back) == [10.0, 30.0], back
    made = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id.in_([b["item_id"] for b in back]),
        LedgerEntry.event_type == "item.created"))).scalars().all()
    assert sorted((m.metadata_ or {}).get(VALUED_FROM_KEY) for m in made) == sorted(sold), [m.metadata_ for m in made]
    # A third unit: both sold lots are back, so it comes in with no sale to take back, at the
    # unit cost of the SKU's most recent sold lot.
    await _no_sale(session, auth, await _return(client, auth, cn, sku, 1, extra=True), {10.0, 30.0}, sku)
    await assert_settled(client, session, auth)


async def _refused(session, r, key: str) -> dict:
    """The refusal ``r`` carries, checked to be ``key`` (never a generic guard's)."""
    assert r.status_code == 422, r.text
    await session.rollback()
    detail = r.json()["detail"]
    assert detail.get("message_key") == key, detail
    return detail["params"]


async def test_a_unit_back_on_either_note_cannot_come_back_on_the_other(client, session, auth):
    """What of a lot is back is one fact, whichever credit note took it: a unit returned on
    a note raised on no invoice is not taken back again on a note raised on the invoice that
    shipped it, nor the other way round: the second unit comes in with no sale to take back."""
    sku = f"RTW-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 1, 30.0)
    inv = await _invoice(client, auth, [(lot, sku, 1)])
    await _ship(client, auth, inv, lot)
    r = await _return(client, auth, await _cn(client, auth, None, [{"sku": sku, "qty": 1}]), sku, 1)
    assert r.status_code == 200, r.text
    await _no_sale(session, auth, await _return(client, auth, await _cn(client, auth, inv, [{"sku": sku, "qty": 1}]), sku, 1),
                   30.0, sku)

    sku = f"RTW-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 1, 30.0)
    inv = await _invoice(client, auth, [(lot, sku, 1)])
    await _ship(client, auth, inv, lot)
    r = await _return(client, auth, await _cn(client, auth, inv, [{"sku": sku, "qty": 1}]), sku, 1)
    assert r.status_code == 200, r.text
    await _no_sale(session, auth, await _return(client, auth, await _cn(client, auth, None, [{"sku": sku, "qty": 1}]), sku, 1),
                   30.0, sku)
    await assert_settled(client, session, auth)


async def test_the_invoices_note_takes_the_lot_a_note_on_no_invoice_left(client, session, auth):
    """One invoice ships lots A and B of a SKU; a note raised on no invoice takes one unit
    back (from B, the most recent). A note raised on the invoice then takes the other unit
    from A, at A's cost: both notes read what is back of each lot from one source."""
    sku = f"RTW-{uuid.uuid4().hex[:4]}"
    a, b = await _lot(client, auth, sku, 1, 30.0), await _lot(client, auth, sku, 1, 10.0)
    inv = await _invoice(client, auth, [(a, sku, 1), (b, sku, 1)])
    await _ship(client, auth, inv, a, b)
    r = await _return(client, auth, await _cn(client, auth, None, [{"sku": sku, "qty": 1}]), sku, 1)
    assert r.status_code == 200, r.text
    first = r.json()["received_items"][0]["cost_total"]
    cn = await _cn(client, auth, inv, [{"sku": sku, "qty": 2}])
    r = await _return(client, auth, cn, sku, 1)
    assert r.status_code == 200, r.text
    assert sorted([first, r.json()["received_items"][0]["cost_total"]]) == [10.0, 30.0], r.text
    await _no_sale(session, auth, await _return(client, auth, cn, sku, 1, extra=True), {10.0, 30.0}, sku)
    await assert_settled(client, session, auth)


async def _as_the_release_wrote(session, auth, lots: list[str], valued_from: str | None = None, unit_cost=None) -> None:
    """Rewrite returned ``lots`` as v2.10.0 created them: valued from ``valued_from`` (else as
    recorded), a unit ``cost_price`` (``unit_cost``, else the head's cost_total over the
    quantity) and no cost_total, on the creation entry and the lot, and each receipt's journal
    entry as that release posted it (_receipt_entries_as_the_release_posted)."""
    from sqlalchemy import update

    from celerp.models.projections import Projection
    made = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.event_type == "item.created",
        LedgerEntry.entity_id.in_(lots)))).scalars().all()
    assert len(made) == len(lots), made
    rewrites = []
    for m in made:
        data = dict(m.data)
        price = unit_cost if unit_cost is not None else data.pop("cost_total") / data["quantity"]
        data.pop("cost_total", None)
        rewrites.append((m, {**data, "cost_price": price}))
    entries = await _receipt_entries_as_the_release_posted(session, auth["company_id"], {m.entity_id: d for m, d in rewrites})
    for je_id, lines in entries.items():  # every row before any ledger entry: the lock order every writer keeps
        row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": je_id})
        await session.execute(update(Projection).where(
            Projection.company_id == row.company_id, Projection.entity_id == je_id,
        ).values(state={**row.state, "entries": lines}))
    for m, data in rewrites:
        row = (await session.execute(select(Projection).where(
            Projection.company_id == auth["company_id"], Projection.entity_id == m.entity_id))).scalar_one()
        state = {k: v for k, v in row.state.items() if k != "cost_total"}
        await session.execute(update(Projection).where(
            Projection.company_id == row.company_id, Projection.entity_id == row.entity_id,
        ).values(state={**state, "cost_price": data["cost_price"]}))
    for e in (await session.execute(select(LedgerEntry).where(
            LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id.in_(list(entries)),
            LedgerEntry.event_type == "acc.journal_entry.created"))).scalars().all():
        await session.execute(update(LedgerEntry).where(LedgerEntry.id == e.id).values(
            data={**e.data, "entries": entries[e.entity_id]}))
    for m, data in rewrites:
        await session.execute(update(LedgerEntry).where(LedgerEntry.id == m.id).values(
            data=data, metadata_={**(m.metadata_ or {}), **({VALUED_FROM_KEY: valued_from} if valued_from else {})}))
    await session.commit()


async def _receipt_entries_as_the_release_posted(session, company_id, lots: dict[str, dict]) -> dict[str, list[dict]]:
    """The lines of the journal entry of each receipt of ``lots`` (lot -> its v2.10.0 creation
    data) as v2.10.0 posted them: every lot a cost of sales reversal, per inventory account the sum of
    its lots' cost_price times quantity rounded once, the cost of goods sold credit their sum,
    no stock gain (git show v2.10.0:celerp/services/auto_je.py lots_by_account, _cogs_lines)."""
    from celerp.models.projections import Projection
    from celerp.services.account_roles import sold_lot_key
    from celerp.services.auto_je import _cogs_entries
    from celerp.services.money import to_stored_float

    receipts: dict[str, dict[str, Decimal]] = {}  # entry id -> account -> raw value
    for r in (await session.execute(select(LedgerEntry).where(
            LedgerEntry.company_id == company_id, LedgerEntry.event_type == "doc.return_received"))).scalars().all():
        for x in (r.data or {}).get("items") or []:
            if x.get("item_id") in lots:
                row = await session.get(Projection, {"company_id": company_id, "entity_id": x["item_id"]})
                data = lots[x["item_id"]]
                code = await sold_lot_key(session, company_id, x["item_id"], row.state or {})
                acc = receipts.setdefault(f"je:auto:{r.entity_id}:return:{r.idempotency_key}", {})
                acc[code] = acc.get(code, Decimal(0)) + Decimal(str(data["cost_price"])) * Decimal(str(data["quantity"]))
    return {je_id: [{**e, "debit": to_stored_float(e["debit"]), "credit": to_stored_float(e["credit"])}
                    for e in await _cogs_entries(session, company_id, by_account, docs=(), expense=False)]
            for je_id, by_account in receipts.items()}


async def test_a_return_a_release_began_puts_back_only_what_the_sale_relieved(client, session, auth):
    """10 units shipped at 150.3; v2.10.0 took 3 back at 45.09 (a unit cost_price, no
    cost_total). The head takes the other 7 back at the 105.21 the sale has left to relieve,
    so 150.3 comes back in all, and an 11th unit takes no cost of sales back."""
    sku = f"RMV-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 10, 150.3)
    inv = await _invoice(client, auth, [(lot, sku, 10)])
    await _ship(client, auth, inv, lot)
    cn = await _cn(client, auth, inv, [{"sku": sku, "qty": 10}])
    r = await _return(client, auth, cn, sku, 3)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [b["item_id"] for b in r.json()["received_items"]], unit_cost=150.3 / 10)
    r = await _return(client, auth, cn, sku, 7)
    assert r.status_code == 200, r.text
    assert r.json()["total_cogs_reversed"] == "105.21", r.text
    await _no_sale(session, auth, await _return(client, auth, cn, sku, 1, extra=True), 15.03, sku)


async def test_a_return_a_release_valued_from_one_lot_lets_no_lot_take_more_back(client, session, auth):
    """A release valued a whole return of 2 from one of 3 sold lots, at that lot's unit cost of
    10 (cost_price, no cost_total). That lot reads one unit back and the unit past what it sold
    counts against the most recent other sold lot alone, each holding the 10 its receipt booked
    (never a cost worked out for it): neither takes another unit's cost of sales back, named or on
    its invoice (the unit comes in as that lot's product with no sale to take back), and the
    oldest lot still has its unit to take back."""
    from celerp.services.fulfill import returned_from
    sku = f"RLG-{uuid.uuid4().hex[:4]}"
    lots, invoices = [], []
    for cost in (40.0, 30.0, 10.0):
        lots.append(await _lot(client, auth, sku, 1, cost))
        invoices.append(await _invoice(client, auth, [(lots[-1], sku, 1)]))
        await _ship(client, auth, invoices[-1], lots[-1])
    r = await _return(client, auth, await _cn(client, auth, None, [{"sku": sku, "qty": 2}]), sku, 2)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [b["item_id"] for b in r.json()["received_items"]], lots[2], 10.0)
    session.expire_all()
    back = await returned_from(session, uuid.UUID(str(auth["company_id"])), lots)
    assert back == {lots[2]: (Decimal(1), Decimal(10)), lots[1]: (Decimal(1), Decimal(10))}, back
    for lot, invoice in zip(lots[1:], invoices[1:]):
        for note in (None, invoice):
            r = await _return(client, auth, await _cn(client, auth, note, [{"sku": sku, "qty": 1}]), sku, 1, lot)
            await _no_sale(session, auth, r, (await _state(session, auth, lot))["cost_total"], sku)
    session.expire_all()
    assert await returned_from(session, uuid.UUID(str(auth["company_id"])), lots) == back



async def test_a_linked_return_a_release_valued_from_one_lot_reopens_each_line_it_took_back(client, session, auth):
    """An invoice shipped one lot on each of two lines of a SKU; a release took both units back
    on a credit note on that invoice, valued from the first lot alone. Each line reads its unit
    back (nothing shipped, one to send again), as the head reads a return naming each lot."""
    from celerp.models.projections import Projection
    from celerp.services.fulfill import outstanding_physical_lines
    sku = f"RLL-{uuid.uuid4().hex[:4]}"
    lots = [await _lot(client, auth, sku, 1, cost) for cost in (30.0, 10.0)]
    inv = await _invoice(client, auth, [(lot, sku, 1) for lot in lots])
    for lot in lots:
        await _ship(client, auth, inv, lot)
    r = await _return(client, auth, await _cn(client, auth, inv, [{"sku": sku, "qty": 2}]), sku, 2)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [b["item_id"] for b in r.json()["received_items"]], lots[0])
    session.expire_all()
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": inv})
    lines = (await outstanding_physical_lines(session, auth["company_id"], [row]))[inv]
    assert [(ln.index, ln.fulfilled, ln.outstanding) for ln in lines] == [(0, 0.0, 1.0), (1, 0.0, 1.0)], lines

# Un-shipping a sale part of which came back


@pytest.mark.parametrize("unship", ["revert-lines", "reserve-lines"])
@pytest.mark.parametrize("door", ["invoice", "no-invoice"])
async def test_a_sale_part_of_which_came_back_cannot_be_unshipped_until_the_return_is_undone(
        client, session, auth, door, unship):
    sku = f"UNS-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 9.0)
    inv = await _invoice(client, auth, [(lot, sku, 3)])
    [sold] = (await _ship(client, auth, inv, lot))["fulfilled"]
    cn = await _cn(client, auth, inv if door == "invoice" else None, [{"sku": sku, "qty": 1}])
    r = await _return(client, auth, cn, sku, 1)
    assert r.status_code == 200, r.text
    [back] = [got["item_id"] for got in r.json()["received_items"]]
    body = {"line_entity_ids": [sold], **({"new_status": "reserved"} if unship == "reserve-lines" else {})}
    # Un-shipping the whole sold lot would put the unit already back into stock a second time.
    r = await client.post(f"/docs/{inv}/{unship}", headers=auth["headers"], json=body)
    assert r.status_code == 409, r.text
    assert refusal_text(r.json()["detail"]) == t("lines.unship_goods_came_back", "en", sku=sku, qty="1")
    await session.rollback()
    assert (await _state(session, auth, sold))["status"] == "sold"
    assert await _net(session, auth, "5100") == 6.0
    # The way out: undo the return, then the sale comes back whole.
    u = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert u.status_code == 200, u.text
    await session.rollback()
    undone = await _net(session, auth, "5100")
    r = await client.post(f"/docs/{inv}/{unship}", headers=auth["headers"], json=body)
    assert r.status_code == 200, r.text
    session.expire_all()
    assert float((await _state(session, auth, sold))["quantity"]) == 3.0
    assert (await _state(session, auth, sold))["status"] == ("reserved" if unship == "reserve-lines" else "available")
    assert (await _state(session, auth, back))["status"] != "available"
    if unship == "revert-lines":  # set available, the sale's cost comes back
        assert await _net(session, auth, "5100") == 0.0, undone
    await assert_settled(client, session, auth)


@pytest.mark.parametrize("named", ["bound-lot", "sibling-lot"])
async def test_a_line_whose_other_lot_came_back_in_part_cannot_be_unshipped_by_either_lot(client, session, auth, named):
    """Un-shipping one lot of an invoice line takes back every lot the line shipped, so the
    lot the line also drew is refused as well while a unit of it is back."""
    sku = f"SIB-{uuid.uuid4().hex[:4]}"
    a = await _lot(client, auth, sku, 1, 10.0)
    b = await _lot(client, auth, sku, 1, 30.0)
    inv = await _invoice(client, auth, [(a, sku, 2)])
    shipped = (await _ship(client, auth, inv, a))["fulfilled"]
    assert set(shipped) == {a, b}, shipped
    r = await _return(client, auth, await _cn(client, auth, inv, [{"sku": sku, "qty": 1}]), sku, 1, b)
    assert r.status_code == 200, r.text
    await session.rollback()
    cogs = await _net(session, auth, "5100")
    r = await client.post(f"/docs/{inv}/revert-lines", headers=auth["headers"],
                          json={"line_entity_ids": [a if named == "bound-lot" else b]})
    assert r.status_code == 409, r.text
    assert refusal_text(r.json()["detail"]) == t("lines.unship_goods_came_back", "en", sku=sku, qty="1")
    await session.rollback()
    assert [(await _state(session, auth, lot))["status"] for lot in (a, b)] == ["sold", "sold"]
    assert await _net(session, auth, "5100") == cogs
    await assert_settled(client, session, auth)


async def test_lots_returned_together_go_back_on_the_books_each_at_its_cost(client, session, auth):
    sku = f"RET-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 1.0)
    inv = await _invoice(client, auth, [(lot, sku, 3)])
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": lot, "qty": 3}], finalize=False)
    await _ship(client, auth, inv, lot)
    assert (await client.post(f"/docs/{cn}/finalize", headers=auth["headers"], json={})).status_code == 200
    # Two lots of one unit come back on one return, each at its share of the 1.00 the sale
    # booked for three: the first two units take 0.67 of it, the last unit what is left.
    r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
        "items": [{"sku": sku, "quantity": 1, "item_id": lot}, {"sku": sku, "quantity": 1, "item_id": lot}],
        "idempotency_key": f"ret-{uuid.uuid4()}"})
    assert r.status_code == 200, r.text
    assert len(r.json()["received_items"]) == 2, r.text
    assert await _net(session, auth, "1130-OB") == 0.67
    await assert_settled(client, session, auth)
    r = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert r.status_code == 200, r.text
    assert await _net(session, auth, "1130-OB") == 0.0
    await assert_settled(client, session, auth)


@pytest.mark.parametrize("qty,total,calls", [
    (2, 0.01, [[1, 1]]), (3, 1.00, [[1, 1, 1]]), (2, 0.01, [[1], [1]])],
    ids=["2x0.01-per-unit", "3x1.00-per-unit", "2x0.01-part-then-rest"])
async def test_a_lot_taken_back_in_parts_gives_back_what_its_sale_booked(client, session, auth, qty, total, calls):
    sku = f"RET-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, qty, total)
    inv = await _invoice(client, auth, [(lot, sku, qty)])
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": lot, "qty": qty}], finalize=False)
    await _ship(client, auth, inv, lot)
    assert (await client.post(f"/docs/{cn}/finalize", headers=auth["headers"], json={})).status_code == 200
    assert await _net(session, auth, "5100") == total
    # The lot comes back unit by unit, on one return or on several: its parts give back to
    # the cent what its sale booked, and its stock is on the books at the lot's total again.
    for call in calls:
        r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
            "items": [{"sku": sku, "quantity": q, "item_id": lot} for q in call],
            "idempotency_key": f"ret-{uuid.uuid4()}"})
        assert r.status_code == 200, r.text
    assert await _net(session, auth, "5100") == 0.0
    assert await _net(session, auth, "1130-OB") == total
    await assert_settled(client, session, auth)


# What the first k units of each lot back cost, of what its sale booked: one fixed curve per
# lot (received_share), so the same units cost the same however and in whichever order
# they came back.
_BOOKED_BY_UNITS = {"A": [0.0, 0.33, 0.67, 1.0], "B": [0.0, 0.01, 0.01]}


@pytest.mark.parametrize("calls", [
    [[("A", 1), ("B", 1)], [("A", 2), ("B", 1)]],
    [[("B", 1)], [("A", 2)], [("A", 1), ("B", 1)]],
    [[("A", 1)], [("A", 1)], [("B", 2), ("A", 1)]]],
    ids=["one-then-two", "two-then-one", "one-by-one"])
async def test_lots_taken_back_in_any_order_give_back_the_same_shares(client, session, auth, calls):
    skus = {name: f"RET-{name}-{uuid.uuid4().hex[:4]}" for name in _BOOKED_BY_UNITS}
    lots = {"A": await _lot(client, auth, skus["A"], 3, 1.00), "B": await _lot(client, auth, skus["B"], 2, 0.01)}
    inv = await _invoice(client, auth, [(lots["A"], skus["A"], 3), (lots["B"], skus["B"], 2)])
    cn = await _cn(client, auth, inv, [{"sku": skus[n], "lot": lots[n], "qty": len(b) - 1}
                                       for n, b in _BOOKED_BY_UNITS.items()], finalize=False)
    await _ship(client, auth, inv, *lots.values())
    assert (await client.post(f"/docs/{cn}/finalize", headers=auth["headers"], json={})).status_code == 200
    assert await _net(session, auth, "5100") == 1.01
    units, back = dict.fromkeys(lots, 0), dict.fromkeys(lots, 0.0)
    for call in calls:
        r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
            "items": [{"sku": skus[n], "quantity": q, "item_id": lots[n]} for n, q in call],
            "idempotency_key": f"ret-{uuid.uuid4()}"})
        assert r.status_code == 200, r.text
        for (n, q), got in zip(call, r.json()["received_items"]):
            units[n] += q
            back[n] = round(back[n] + float((await _state(session, auth, got["item_id"]))["cost_total"]), 2)
        # Within its own lot only: the units back so far cost the fixed prefix of its shares.
        assert back == {n: _BOOKED_BY_UNITS[n][units[n]] for n in lots}, (call, back)
    assert await _net(session, auth, "5100") == 0.0
    assert await _net(session, auth, "1130-OB") == 1.01
    await assert_settled(client, session, auth)


# Credit notes raised on no invoice


async def _unlinked_cn(client, auth, sku: str, qty: float) -> str:
    """A finalized credit note for ``qty`` of ``sku`` raised on no invoice."""
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "credit_note", "ref_id": f"CN-{uuid.uuid4().hex[:6]}", "total": 40.0 * qty,
        "line_items": [{"sku": sku, "name": "Lot", "quantity": qty, "unit_price": 40.0,
                        "line_total": 40.0 * qty, "sell_by": "piece"}]})
    assert r.status_code == 200, r.text
    cn = r.json()["id"]
    assert (await client.post(f"/docs/{cn}/finalize", headers=auth["headers"], json={})).status_code == 200
    return cn


async def _unlinked_return(client, auth, sku: str, lines: list[float], lot: str | None):
    """Take back ``lines`` of ``sku`` (of ``lot`` when named) on one credit note on no invoice."""
    return await client.post(f"/docs/{await _unlinked_cn(client, auth, sku, sum(lines))}/receive-return",
                             headers=auth["headers"], json={
        "items": [{"sku": sku, "quantity": q, **({"item_id": lot} if lot else {})} for q in lines],
        "idempotency_key": f"ret-{uuid.uuid4()}"})


async def _receipt_past_the_sale(client, session, auth, sku: str, lot: str | None):
    """A unit of ``sku`` back on no invoice once every unit sold is back: a receipt at no cost."""
    r = await _unlinked_return(client, auth, sku, [1], lot)
    assert r.status_code == 200, (lot, r.text)
    [got] = r.json()["received_items"]
    assert float((await _state(session, auth, got["item_id"]))["cost_total"]) == 0.0, (lot, got)
    await session.rollback()


@pytest.mark.parametrize("by_lot,calls", [(False, [[1], [1]]), (True, [[1], [1]]), (False, [[1, 1]])],
                         ids=["by-sku", "by-lot", "one-note"])
async def test_units_taken_back_on_credit_notes_with_no_invoice_give_back_what_their_sale_booked(
        client, session, auth, by_lot, calls):
    sku = f"UNL-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 2, 0.01)
    inv = await _invoice(client, auth, [(lot, sku, 2)])
    sold = (await _ship(client, auth, inv, lot))["fulfilled"][0]
    assert await _net(session, auth, "5100") == 0.01
    # Credit notes on no invoice take back the lot a unit at a time: together the units give
    # back the 0.01 its sale booked, not 0.01 each. A third unit has no sale left to take back:
    # it comes in as a receipt that gives nothing back (owner return spec 2026-12-04).
    costs = []
    for call in calls:
        r = await _unlinked_return(client, auth, sku, call, sold if by_lot else None)
        assert r.status_code == 200, r.text
        for got in r.json()["received_items"]:
            costs.append(float((await _state(session, auth, got["item_id"]))["cost_total"]))
    assert costs == [0.01, 0.0], costs
    assert await _net(session, auth, "5100") == 0.0
    assert await _net(session, auth, "1130-OB") == 0.01
    await _receipt_past_the_sale(client, session, auth, sku, sold if by_lot else None)
    assert await _net(session, auth, "5100") == 0.0
    await assert_settled(client, session, auth)


async def test_a_lot_holding_nothing_comes_back_at_its_unit_cost(client, session, auth):
    sku = f"ZERO-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 2, 10.0)
    # Counted down to nothing: the lot keeps its unit cost and its inventory account.
    r = await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": 0})
    assert r.status_code == 200, r.text
    assert (await _state(session, auth, lot))["cost_price"] == 5.0
    r = await _unlinked_return(client, auth, sku, [2], lot)
    assert r.status_code == 200, r.text
    assert r.json()["received_items"][0]["cost_price"] == 5.0, r.text
    assert float((await _state(session, auth, r.json()["received_items"][0]["item_id"]))["cost_total"]) == 10.0
    await assert_settled(client, session, auth)


async def test_lots_of_one_sku_taken_back_on_credit_notes_with_no_invoice_each_come_back_once(client, session, auth):
    sku = f"TWO-{uuid.uuid4().hex[:4]}"
    older, newer = await _lot(client, auth, sku, 1, 10.0), await _lot(client, auth, sku, 1, 30.0)
    await _ship(client, auth, await _invoice(client, auth, [(older, sku, 1), (newer, sku, 1)]), older, newer)
    assert await _net(session, auth, "5100") == 40.0
    # Two notes on no invoice take a unit each: one sold lot, then the other, never the same
    # lot twice. Together they give back what the sale booked.
    costs = []
    for _ in range(2):
        r = await _unlinked_return(client, auth, sku, [1], None)
        assert r.status_code == 200, r.text
        costs += [float((await _state(session, auth, got["item_id"]))["cost_total"]) for got in r.json()["received_items"]]
    assert sorted(costs) == [10.0, 30.0], costs
    assert await _net(session, auth, "5100") == 0.0
    await _receipt_past_the_sale(client, session, auth, sku, None)
    assert await _net(session, auth, "5100") == 0.0
    await assert_settled(client, session, auth)


@pytest.mark.parametrize("named", ["by-sku", "by-lot"])
@pytest.mark.parametrize("first", ["no-invoice", "invoice"])
async def test_a_unit_taken_back_on_one_credit_note_gives_back_nothing_on_another(client, session, auth, first, named):
    sku = f"ONCE-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 1, 10.0)
    inv = await _invoice(client, auth, [(lot, sku, 1)])
    [shipped] = (await _ship(client, auth, inv, lot))["fulfilled"]
    sold = shipped if named == "by-lot" else None
    cn = await _cn(client, auth, inv, [{"sku": sku, "qty": 1}])

    async def take(door: str):
        if door == "invoice":
            return await _return(client, auth, cn, sku, 1, sold)
        return await _unlinked_return(client, auth, sku, [1], sold)

    # The one unit sold comes back once, whichever credit note takes it first: its invoice's
    # note refuses it again, a note on no invoice takes it in as a receipt that gives nothing back.
    assert (r := await take(first)).status_code == 200, r.text
    if first == "invoice":
        await _receipt_past_the_sale(client, session, auth, sku, sold)
    else:
        assert (r := await take("invoice")).status_code == 422, r.text
        await session.rollback()
    assert await _net(session, auth, "5100") == 0.0
    assert await _net(session, auth, "1130-OB") == 10.0
    await assert_settled(client, session, auth)


@pytest.mark.parametrize("receipt", ["names-the-sold-lot", "names-the-lot-in-stock"])
async def test_a_lot_in_stock_named_on_no_invoice_gives_back_only_what_its_sku_sold(client, session, auth, receipt):
    from sqlalchemy import update

    sku = f"STK-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 10, 100.0)
    [sold] = (await _ship(client, auth, await _invoice(client, auth, [(lot, sku, 1)]), lot))["fulfilled"]
    assert sold != lot and await _net(session, auth, "5100") == 10.0
    # The line names the lot still on the shelf: its 9 units were never sold, 1 of the SKU was.
    r = await _unlinked_return(client, auth, sku, [5], lot)
    assert r.status_code == 422, r.text
    assert refusal_text(r.json()["detail"]) == t("documents.err_return_over_sold", "en", available="1", sku=sku, qty="5")
    await session.rollback()
    # The one unit sold comes back from the lot that sold it, at what its sale booked.
    r = await _unlinked_return(client, auth, sku, [1], lot)
    assert r.status_code == 200, r.text
    [back] = [got["item_id"] for got in r.json()["received_items"]]
    made = LedgerEntry.entity_id == back, LedgerEntry.event_type == "item.created"
    await session.rollback()
    assert (await session.execute(select(LedgerEntry).where(*made))).scalars().one().metadata_[VALUED_FROM_KEY] == sold
    if receipt == "names-the-lot-in-stock":
        # As a version before this one recorded it: valued from the lot the line named.
        entry = (await session.execute(select(LedgerEntry).where(*made))).scalars().one()
        await session.execute(update(LedgerEntry).where(*made).values(
            metadata_={**entry.metadata_, VALUED_FROM_KEY: lot}))
        await session.commit()
    # It is back: a note taking it again, by lot or by SKU, is a receipt that gives nothing back.
    for name in (lot, sold, None):
        await _receipt_past_the_sale(client, session, auth, sku, name)
    assert await _net(session, auth, "5100") == 0.0
    assert float((await _state(session, auth, lot))["quantity"]) == 9.0
    await assert_settled(client, session, auth)


@pytest.mark.parametrize("unship", ["revert-lines", "reserve-lines"])
@pytest.mark.parametrize("door", ["invoice", "no-invoice"])
async def test_a_sale_part_of_which_came_back_cannot_be_unshipped_until_the_return_is_undone(
        client, session, auth, door, unship):
    sku = f"UNS-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 9.0)
    inv = await _invoice(client, auth, [(lot, sku, 3)])
    [sold] = (await _ship(client, auth, inv, lot))["fulfilled"]
    cn = await (_cn(client, auth, inv, [{"sku": sku, "qty": 1}]) if door == "invoice" else _unlinked_cn(client, auth, sku, 1))
    r = await _return(client, auth, cn, sku, 1)
    assert r.status_code == 200, r.text
    [back] = [got["item_id"] for got in r.json()["received_items"]]
    body = {"line_entity_ids": [sold], **({"new_status": "reserved"} if unship == "reserve-lines" else {})}
    # Un-shipping the whole sold lot would put the unit already back into stock a second time.
    r = await client.post(f"/docs/{inv}/{unship}", headers=auth["headers"], json=body)
    assert r.status_code == 409, r.text
    assert refusal_text(r.json()["detail"]) == t("lines.unship_goods_came_back", "en", sku=sku, qty="1")
    await session.rollback()
    assert (await _state(session, auth, sold))["status"] == "sold"
    assert await _net(session, auth, "5100") == 6.0
    # The way out: undo the return, then the sale comes back whole.
    u = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert u.status_code == 200, u.text
    await session.rollback()
    undone = await _net(session, auth, "5100")
    r = await client.post(f"/docs/{inv}/{unship}", headers=auth["headers"], json=body)
    assert r.status_code == 200, r.text
    session.expire_all()
    assert float((await _state(session, auth, sold))["quantity"]) == 3.0
    assert (await _state(session, auth, sold))["status"] == ("reserved" if unship == "reserve-lines" else "available")
    assert (await _state(session, auth, back))["status"] != "available"
    if unship == "revert-lines":  # set available, the sale's cost comes back
        assert await _net(session, auth, "5100") == 0.0, undone
    await assert_settled(client, session, auth)


async def test_an_undone_costed_receipt_leaves_a_later_zero_cost_receipt_at_zero(client, session, auth):
    sku = f"RES-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 1, 10.0)
    inv = await _invoice(client, auth, [(lot, sku, 1)])
    [sold] = (await _ship(client, auth, inv, lot))["fulfilled"]
    first = await _unlinked_cn(client, auth, sku, 1)
    r = await _return(client, auth, first, sku, 1)
    assert r.status_code == 200, r.text
    assert await _net(session, auth, "5100") == 0.0
    # The unit sold is back, so a second note on no invoice takes one in as stock at no cost,
    # giving back no cost of sales; the sale still cannot be un-shipped over the unit back.
    second = await _unlinked_cn(client, auth, sku, 1)
    r = await _return(client, auth, second, sku, 1)
    assert r.status_code == 200, r.text
    [later] = [got["item_id"] for got in r.json()["received_items"]]
    assert float((await _state(session, auth, later))["cost_total"]) == 0.0
    assert (await _state(session, auth, later))["status"] == "available"
    assert await _net(session, auth, "5100") == 0.0
    body = {"line_entity_ids": [sold]}
    assert (r := await client.post(f"/docs/{inv}/revert-lines", headers=auth["headers"], json=body)).status_code == 409, r.text
    await session.rollback()
    # Undoing the costed receipt books its cost of sales again. The later receipt now fills the
    # room at no cost: the sale's cost stays on the books (an under-credit, never an
    # over-credit), and the sale still cannot be un-shipped over the unit that came back.
    u = await client.delete(f"/docs/{first}/receive-return", headers=auth["headers"])
    assert u.status_code == 200, u.text
    await session.rollback()
    assert await _net(session, auth, "5100") == 10.0
    assert (r := await client.post(f"/docs/{inv}/revert-lines", headers=auth["headers"], json=body)).status_code == 409, r.text
    await session.rollback()
    session.expire_all()
    assert (await _state(session, auth, sold))["status"] == "sold"
    assert (await _state(session, auth, later))["status"] == "available"
    await assert_settled(client, session, auth)


# reserve-lines names a line by its bound lot only; revert-lines takes any lot the line shipped.
@pytest.mark.parametrize("named,unship", [("bound-lot", "revert-lines"), ("sibling-lot", "revert-lines"),
                                          ("bound-lot", "reserve-lines")])
@pytest.mark.parametrize("door", ["invoice", "no-invoice"])
async def test_a_line_whose_other_lot_came_back_in_part_cannot_be_unshipped(client, session, auth, named, door, unship):
    """A line bound to one lot that shipped a second lot of its SKU gives back both when either
    is un-shipped, so a unit of the second lot already back refuses it, whichever lot is named."""
    sku = f"SIB-{uuid.uuid4().hex[:4]}"
    a = await _lot(client, auth, sku, 1, 10.0)
    b = await _lot(client, auth, sku, 1, 30.0)
    inv = await _invoice(client, auth, [(a, sku, 2)])
    assert sorted((await _ship(client, auth, inv, a))["fulfilled"]) == sorted([a, b])
    cn = await (_cn(client, auth, inv, [{"sku": sku, "qty": 1}]) if door == "invoice" else _unlinked_cn(client, auth, sku, 1))
    r = await _return(client, auth, cn, sku, 1, b)
    assert r.status_code == 200, r.text
    await session.rollback()
    cogs = await _net(session, auth, "5100")
    body = {"line_entity_ids": [a if named == "bound-lot" else b],
            **({"new_status": "reserved"} if unship == "reserve-lines" else {})}
    r = await client.post(f"/docs/{inv}/{unship}", headers=auth["headers"], json=body)
    assert r.status_code == 409, r.text
    assert refusal_text(r.json()["detail"]) == t("lines.unship_goods_came_back", "en", sku=sku, qty="1")
    await session.rollback()
    assert [(await _state(session, auth, lot))["status"] for lot in (a, b)] == ["sold", "sold"]
    assert await _net(session, auth, "5100") == cogs == 10.0
    await assert_settled(client, session, auth)


# A return receipt written by a released version


async def _as_released(session, auth, cn: str, unit_cost: dict[str, float]) -> None:
    """Rewrite the returned lots ``unit_cost`` (lot -> unit cost) and their receipt's journal entry as
    v2.10.0 wrote them: a unit cost_price and no cost_total on each lot, and one line per inventory
    account at the sum of its lots' cost_price times quantity, rounded once."""
    from sqlalchemy import update

    from celerp.models.projections import Projection
    from celerp.services.account_roles import sold_lot_key
    from celerp.services.auto_je import _cogs_entries
    cid = auth["company_id"]

    def released(state: dict, lot: str) -> dict:
        return {**{k: v for k, v in state.items() if k != "cost_total"}, "cost_price": unit_cost[lot]}

    receipt = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == cid, LedgerEntry.entity_id == cn,
        LedgerEntry.event_type == "doc.return_received"))).scalars().one()
    raw: dict[str, float] = {}
    states = {lot: (await session.get(Projection, {"company_id": cid, "entity_id": lot})).state for lot in unit_cost}
    for lot, state in states.items():
        code = await sold_lot_key(session, cid, lot, state)
        raw[code] = raw.get(code, 0.0) + unit_cost[lot] * float(state["quantity"])
    lines = await _cogs_entries(session, cid, raw, expense=False)
    for lot, state in states.items():
        await session.execute(update(Projection).where(Projection.company_id == cid, Projection.entity_id == lot)
                              .values(state=released(state, lot)))
    je = f"je:auto:{cn}:return:{receipt.idempotency_key}"
    row = await session.get(Projection, {"company_id": cid, "entity_id": je})
    await session.execute(update(Projection).where(Projection.company_id == cid, Projection.entity_id == je)
                          .values(state={**row.state, "entries": lines}))
    for e in (await session.execute(select(LedgerEntry).where(
            LedgerEntry.company_id == cid, LedgerEntry.entity_id.in_([je, *unit_cost]),
            LedgerEntry.event_type.in_(("acc.journal_entry.created", "item.created"))))).scalars().all():
        await session.execute(update(LedgerEntry).where(LedgerEntry.id == e.id).values(
            data={**e.data, "entries": lines} if e.entity_id == je else released(e.data, e.entity_id)))
    await session.commit()


@pytest.mark.parametrize("then", ["undone", "rest-together", "rest-one-by-one"])
async def test_a_return_receipt_a_released_version_wrote_counts_at_what_it_booked(client, session, auth, then):
    """Lots A and B (2 units, 0.006 each) and C (2 units, 2.00) of one inventory account sold on an
    invoice: the sale took 0.01 + 0.01 + 2.00. A receipt as v2.10.0 wrote it took a unit of each
    back at 0.003 + 0.003 + 1.00 summed and rounded once: 1.01."""
    skus = [f"REL-{uuid.uuid4().hex[:4]}" for _ in range(3)]
    lots = [await _lot(client, auth, sku, 2, cost) for sku, cost in zip(skus, (0.006, 0.006, 2.0))]
    inv = await _invoice(client, auth, [(lot, sku, 2) for lot, sku in zip(lots, skus)])
    cn = await _cn(client, auth, inv, [{"sku": sku, "lot": lot, "qty": 2} for lot, sku in zip(lots, skus)], finalize=False)
    await _ship(client, auth, inv, *lots)
    assert (await client.post(f"/docs/{cn}/finalize", headers=auth["headers"], json={})).status_code == 200
    assert await _net(session, auth, "5100") == 2.02
    stock = await _net(session, auth, "1130-OB")

    async def take(which: list[int]):
        r = await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
            "items": [{"sku": skus[i], "quantity": 1, "item_id": lots[i]} for i in which],
            "idempotency_key": f"ret-{uuid.uuid4()}"})
        assert r.status_code == 200, r.text
        return r.json()["received_items"]

    unit = dict(zip(skus, (0.003, 0.003, 1.0)))
    await _as_released(session, auth, cn, {got["item_id"]: unit[got["sku"]] for got in await take([0, 1, 2])})
    assert await _net(session, auth, "5100") == 1.01
    if then == "undone":
        # The undo reverses the 1.01 the receipt booked, not each lot's own cost rounded (1.00).
        r = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
        assert r.status_code == 200, r.text
        assert (await _net(session, auth, "5100"), await _net(session, auth, "1130-OB")) == (2.02, stock)
        return
    # The other unit of each lot gives back what is left of the 2.02 the sale booked: 1.01 between them.
    for which in ([[0, 1, 2]] if then == "rest-together" else [[1], [2], [0]]):
        await take(which)
    assert (await _net(session, auth, "5100"), await _net(session, auth, "1130-OB")) == (0.0, round(stock + 2.02, 2))


# Credit note lines that name no lot


async def test_a_return_of_zero_or_less_is_refused_and_nothing_moves(client, session, auth):
    """A quantity of zero or less is no goods coming back: refused by name, asking for the
    quantity that came back (never sent back to the memo), and nothing moves."""
    sku = f"RZQ-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 2, 30.0)
    cn = await _cn(client, auth, None, [{"sku": sku, "qty": 1}])
    for qty in (0, -1):
        params = await _refused(session, await _return(client, auth, cn, sku, qty), "documents.err_return_line_quantity")
        assert params["sku"] == sku and float(params["quantity"]) == qty, params
    assert float((await _state(session, auth, lot))["quantity"]) == 2.0
    await assert_settled(client, session, auth)


async def test_a_credit_note_line_without_a_lot_releases_the_goods_of_its_sku(client, session, auth):
    sku = f"CNS-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 30.0)
    inv = await _invoice(client, auth, [(lot, sku, 2)])
    number = await _doc_number(session, auth, inv)
    await _cn(client, auth, inv, [{"sku": sku, "qty": 1}])
    assert await _held(session, auth, lot) == {number: 1.0}
    await assert_settled(client, session, auth)


async def test_a_credit_note_line_for_a_service_releases_nothing(client, session, auth):
    sku = f"CNV-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 30.0)
    inv = await _invoice(client, auth, [(lot, sku, 2)])
    number = await _doc_number(session, auth, inv)
    await _cn(client, auth, inv, [{"qty": 1}])
    assert await _held(session, auth, lot) == {number: 2.0}


# A shipping invoice and goods an older invoice holds


async def test_an_invoice_cannot_take_goods_an_older_invoice_without_a_cost_record_holds(client, session, auth):
    """The older invoice holds all 3 with no cost record, so there is no cost to move with
    the goods: a newer invoice for them is refused at finalize, naming the older one, and
    nothing leaves stock."""
    sku = f"SNP-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 30.0)
    older = await _invoice(client, auth, [(lot, sku, 3)])
    await _strip_snapshot(session, auth, older)
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "total": 80.0, "line_items": [
            {"entity_id": lot, "sku": sku, "name": "Lot", "quantity": 2, "unit_price": 40.0, "line_total": 80.0}]})
    assert r.status_code == 200, r.text
    newer = r.json()["id"]
    f = await client.post(f"/docs/{newer}/finalize", headers=auth["headers"])
    assert f.status_code == 409, f.text
    assert f.json()["detail"]["message_key"] == "lines.lot_already_invoiced", f.text
    assert await _doc_number(session, auth, older) in f.json()["detail"]["message"]
    assert float((await _state(session, auth, lot))["quantity"]) == 3.0
    assert await _held(session, auth, lot) == {await _doc_number(session, auth, older): 3.0}


async def test_an_invoice_with_a_snapshot_ships_goods_no_older_invoice_holds(client, session, auth):
    sku = f"SNF-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 5, 50.0)
    older = await _invoice(client, auth, [(lot, sku, 3)])
    await _strip_snapshot(session, auth, older)
    newer = await _invoice(client, auth, [(lot, sku, 2)])
    await _ship(client, auth, newer, lot)
    assert await _held(session, auth, lot) == {await _doc_number(session, auth, older): 3.0}
    assert await _net(session, auth, "5100", f"je:auto:{newer}:") == 20.0
