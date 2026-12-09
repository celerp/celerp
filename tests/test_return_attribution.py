"""What of a sold lot a customer return took back, as every reader reads it (fulfill.returned_from).

A return a release recorded past what its named lot sold counts the rest only against lots the
return could have taken back: on a credit note raised on an invoice, the lots that invoice
shipped; on a note raised on no invoice, lots of its SKU sold before the return was received.
Another invoice's goods keep their whole allowance, and a later sale is never read as returned."""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from celerp.models.projections import Projection
from celerp.services.fulfill import outstanding_physical_lines, returned_from
from test_cost_follows_goods import _invoice, _ship
from test_credit_and_return_bounds import _as_the_release_wrote, _cn, _return
from test_invoice_unshipped_books import _lot

pytestmark = pytest.mark.asyncio


async def _back(session, auth, lots):
    session.expire_all()
    return await returned_from(session, uuid.UUID(str(auth["company_id"])), lots)


async def test_a_linked_return_spanning_lots_stays_within_its_invoice(client, session, auth):
    """Invoice A shipped two lots of a SKU, a later invoice B a more recent lot of it. A release
    took 2 units back on a note on A valued from A's first lot: the unit past it counts against
    A's other lot, and B's lot keeps its whole allowance (B's own note still takes it back).
    Each lot holds only what a receipt booked (10 each), never a cost worked out for it."""
    from celerp.models.projections import Projection
    sku = f"RAL-{uuid.uuid4().hex[:4]}"
    a = [await _lot(client, auth, sku, 1, cost) for cost in (30.0, 10.0)]
    inv_a = await _invoice(client, auth, [(lot, sku, 1) for lot in a])
    for lot in a:
        await _ship(client, auth, inv_a, lot)
    b = await _lot(client, auth, sku, 1, 50.0)
    inv_b = await _invoice(client, auth, [(b, sku, 1)])
    await _ship(client, auth, inv_b, b)
    r = await _return(client, auth, await _cn(client, auth, inv_a, [{"sku": sku, "qty": 2}]), sku, 2)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [x["item_id"] for x in r.json()["received_items"]], a[0], 10.0)
    assert await _back(session, auth, [*a, b]) == {a[0]: (Decimal(1), Decimal(10)), a[1]: (Decimal(1), Decimal(10))}
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": inv_b})
    assert [(ln.fulfilled, ln.outstanding) for ln in (await outstanding_physical_lines(session, auth["company_id"], [row]))[inv_b]] == [(1.0, 0.0)]
    r = await _return(client, auth, await _cn(client, auth, inv_b, [{"sku": sku, "qty": 1}]), sku, 1)
    assert r.status_code == 200, r.text
    assert r.json()["total_cogs_reversed"] == "50.00", r.text


async def test_an_unlinked_return_is_never_read_against_a_later_sale(client, session, auth):
    """Two lots sold, a release took 2 back on a note on no invoice valued from the first; a
    third lot (created before the return, the most recent of the SKU) sells only afterwards.
    The unit past the first lot counts against the second, never against the later sale; the
    second receipt's 15 gives the second lot its 10 and the 5 above it stays on the lot it names."""
    sku = f"RUL-{uuid.uuid4().hex[:4]}"
    early = [await _lot(client, auth, sku, 1, cost) for cost in (30.0, 10.0)]
    for lot in early:
        await _ship(client, auth, await _invoice(client, auth, [(lot, sku, 1)]), lot)
    late = await _lot(client, auth, sku, 1, 70.0)
    r = await _return(client, auth, await _cn(client, auth, None, [{"sku": sku, "qty": 2}]), sku, 2)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [x["item_id"] for x in r.json()["received_items"]], early[0], 15.0)
    await _ship(client, auth, await _invoice(client, auth, [(late, sku, 1)]), late)
    want = {early[0]: (Decimal(1), Decimal(20)), early[1]: (Decimal(1), Decimal(10))}
    assert await _back(session, auth, [*early, late]) == want
    # Deterministic whichever lots are asked about.
    assert await _back(session, auth, [late]) == {}
    assert await _back(session, auth, [early[1], late]) == {early[1]: want[early[1]]}


async def _journal(session, company_id) -> dict[str, Decimal]:
    """Every account's net over the posted journal entries."""
    from sqlalchemy import select

    from celerp.models.projections import Projection
    session.expire_all()
    net: dict[str, Decimal] = {}
    for p in (await session.execute(select(Projection).where(
            Projection.company_id == company_id, Projection.entity_type == "journal_entry"))).scalars().all():
        if p.state.get("status") == "posted":
            for e in p.state.get("entries") or []:
                net[e["account"]] = net.get(e["account"], Decimal(0)) + Decimal(str(e.get("debit") or 0)) - Decimal(str(e.get("credit") or 0))
    return {a: v for a, v in net.items() if v}


async def test_a_release_return_past_what_was_sold_stays_as_booked_and_is_named(client, session, auth, monkeypatch):
    """Owner return spec 5: a release let two notes on no invoice each take 2 back of a SKU with
    2 sold (30 and 10), valuing the second note's 2 units from the first lot at 20 each. The
    books keep it as booked; the note's reader (the API and the AI's document tool) and its
    page name the 2 units past what was sold and the 40 booked above the cost relieved. The
    first note matches its sales and names nothing."""
    from celerp.modules import loader
    from fasthtml.common import to_xml
    from ui.routes import documents
    sku = f"REX-{uuid.uuid4().hex[:4]}"
    lots = [await _lot(client, auth, sku, 1, cost) for cost in (30.0, 10.0)]
    for lot in lots:
        await _ship(client, auth, await _invoice(client, auth, [(lot, sku, 1)]), lot)
    first = await _cn(client, auth, None, [{"sku": sku, "qty": 2}])
    assert (await _return(client, auth, first, sku, 2)).status_code == 200
    second = await _cn(client, auth, None, [{"sku": sku, "qty": 2}])
    r = await _return(client, auth, second, sku, 2)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [x["item_id"] for x in r.json()["received_items"]], lots[0], 20.0)
    books = await _journal(session, auth["company_id"])

    def read(cn):
        return client.get(f"/docs/{cn}", headers=auth["headers"])
    doc = (await read(second)).json()
    assert doc["return_excess"] == [{"sku": sku, "units": "2", "value": "40.00"}]
    assert "return_excess" not in (await read(first)).json()
    assert await _journal(session, auth["company_id"]) == books  # named, never rebooked
    monkeypatch.setattr(loader, "loaded_modules", lambda: [{"name": "celerp-inventory"}])
    html = to_xml(documents._render_receive_return_section({**doc, "entity_id": second}))
    assert f"2 of {sku} came back beyond what was sold" in html and f"booked for {sku} above the cost" in html and "40" in html


async def test_a_release_return_valued_above_its_sales_cost_names_the_difference(client, session, auth):
    """Lots costing 30, 10 and 20 sold; a release valued a return of 2 on no invoice from the
    last lot at 20 each (40). Those units are read as lots 20 and 10 (30 relieved): the note
    names 10 booked above the cost relieved and no unit past what was sold."""
    sku = f"REV-{uuid.uuid4().hex[:4]}"
    lots = [await _lot(client, auth, sku, 1, cost) for cost in (30.0, 10.0, 20.0)]
    for lot in lots:
        await _ship(client, auth, await _invoice(client, auth, [(lot, sku, 1)]), lot)
    cn = await _cn(client, auth, None, [{"sku": sku, "qty": 2}])
    r = await _return(client, auth, cn, sku, 2)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [x["item_id"] for x in r.json()["received_items"]], lots[2], 20.0)
    excess = (await client.get(f"/docs/{cn}", headers=auth["headers"])).json()["return_excess"]
    assert [(x["units"], x["value"]) for x in excess] == [("0", "10.00")]


async def _posted(session, company_id) -> dict[str, list]:
    """Every posted journal entry's lines by id: what the books hold."""
    from sqlalchemy import select

    from celerp.models.projections import Projection
    session.expire_all()
    return {p.entity_id: p.state.get("entries") for p in (await session.execute(select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "journal_entry"))).scalars().all()
        if p.state.get("status") == "posted"}


async def _history_of(client, session, auth, sku: str, unit_cost: float) -> tuple[str, str, str, dict]:
    """10 units costing 100 shipped on an invoice; a release took 3 back on a note on it at
    ``unit_cost`` a unit. Gives the lot, the invoice, the note and the books after it."""
    lot = await _lot(client, auth, sku, 10, 100.0)
    inv = await _invoice(client, auth, [(lot, sku, 10)])
    await _ship(client, auth, inv, lot)
    cn = await _cn(client, auth, inv, [{"sku": sku, "qty": 10}])
    r = await _return(client, auth, cn, sku, 3)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [b["item_id"] for b in r.json()["received_items"]], unit_cost=unit_cost)
    return lot, inv, cn, await _posted(session, auth["company_id"])


async def _excess(client, auth, cn: str) -> list[tuple[str, str]]:
    return [(x["units"], x["value"]) for x in
            (await client.get(f"/docs/{cn}", headers=auth["headers"])).json().get("return_excess") or []]


async def test_an_overvalued_partial_return_leaves_later_receipts_their_own_cost(client, session, auth):
    """A release booked 60 for 3 units of a 10-unit lot that cost 100 (30 above their share).
    A 4th unit comes back at its own 10, never at the -20 that netting the history gives; the
    30 stays as booked and is named on the note; and no more than the sale's 100 is ever taken
    back in all: the units past what the sale has left come back at nothing."""
    sku = f"ROV-{uuid.uuid4().hex[:4]}"
    lot, inv, cn, books = await _history_of(client, session, auth, sku, 20.0)
    totals = []
    for qty in (1, 3, 3):
        r = await _return(client, auth, await _cn(client, auth, inv, [{"sku": sku, "qty": qty}]), sku, qty)
        assert r.status_code == 200, r.text
        assert all(not b.get("no_sale") for b in r.json()["received_items"]), r.text
        totals.append(r.json()["total_cogs_reversed"])
    assert totals == ["10.00", "30.00", "0.00"]
    assert await _excess(client, auth, cn) == [("0", "30.00")]
    after = await _posted(session, auth["company_id"])
    assert {k: after[k] for k in books} == books  # the history is never rewritten
    assert (await _back(session, auth, [lot]))[lot] == (Decimal(10), Decimal(100))


async def test_a_history_booked_up_to_its_sale_leaves_later_units_nothing_to_take_back(client, session, auth):
    """A release booked 90 for 3 units of a 10-unit lot that cost 100. A 4th unit takes the 10
    the sale has left, and a 5th, still short of the lot's 10, comes back at nothing: never 110
    of a 100 sale."""
    sku = f"RCP-{uuid.uuid4().hex[:4]}"
    lot, inv, _cn_id, _books = await _history_of(client, session, auth, sku, 30.0)
    totals = []
    for _ in range(2):
        r = await _return(client, auth, await _cn(client, auth, inv, [{"sku": sku, "qty": 1}]), sku, 1)
        assert r.status_code == 200, r.text
        totals.append(r.json()["total_cogs_reversed"])
    assert totals == ["10.00", "0.00"]
    assert (await _back(session, auth, [lot]))[lot] == (Decimal(5), Decimal(100))

async def test_an_undervalued_history_is_named_and_later_receipts_take_their_own_share(client, session, auth):
    """A release booked 15 for 3 units of a 10-unit lot that cost 100 (15 below their share).
    A 4th unit comes back at its own 10, the 15 is named on the note as booked below the cost
    relieved, the history stays as booked, and the last units take what the sale has left so
    the 100 comes back exactly once."""
    sku = f"RUV-{uuid.uuid4().hex[:4]}"
    lot, inv, cn, books = await _history_of(client, session, auth, sku, 5.0)
    totals = []
    for qty in (1, 6):
        r = await _return(client, auth, await _cn(client, auth, inv, [{"sku": sku, "qty": qty}]), sku, qty)
        assert r.status_code == 200, r.text
        totals.append(r.json()["total_cogs_reversed"])
    assert totals == ["10.00", "75.00"]
    assert await _excess(client, auth, cn) == [("0", "-15.00")]
    after = await _posted(session, auth["company_id"])
    assert {k: after[k] for k in books} == books
    assert (await _back(session, auth, [lot]))[lot] == (Decimal(10), Decimal(100))


async def test_a_linked_return_is_never_read_against_a_later_shipment_of_its_invoice(client, session, auth):
    """An invoice shipped one of its two lots of a SKU; a release took 2 back on a note on it,
    valued from that lot. The invoice ships its other lot only afterwards: the unit past the
    first lot is never read as that later shipment coming back, so a later return of it takes
    its whole cost of sales back."""
    sku = f"RLS-{uuid.uuid4().hex[:4]}"
    first = await _lot(client, auth, sku, 1, 30.0)
    later = await _lot(client, auth, sku, 1, 50.0)
    inv = await _invoice(client, auth, [(first, sku, 1), (later, sku, 1)])
    await _ship(client, auth, inv, first)
    r = await _return(client, auth, await _cn(client, auth, inv, [{"sku": f"{sku}-X", "qty": 1}]), sku, 2)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [x["item_id"] for x in r.json()["received_items"]], first, 30.0)
    await _ship(client, auth, inv, later)
    assert await _back(session, auth, [first, later]) == {first: (Decimal(1), Decimal(60))}
    r = await _return(client, auth, await _cn(client, auth, inv, [{"sku": f"{sku}-X", "qty": 1}]), sku, 1, later)
    assert r.status_code == 200, r.text
    assert r.json()["total_cogs_reversed"] == "50.00", r.text


async def test_a_note_naming_a_missing_invoice_takes_no_other_sales_cost_back(client, session, auth):
    """A credit note names an invoice that cannot be found (gone, or another company's). The
    goods still come in, as stock with no sale to take back; the same SKU sold on an unrelated
    invoice keeps its whole allowance and its cost of sales."""
    from sqlalchemy import update

    from celerp.models.projections import Projection
    from test_credit_and_return_bounds import _no_sale
    sku = f"RMI-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 1, 40.0)
    await _ship(client, auth, await _invoice(client, auth, [(lot, sku, 1)]), lot)
    cn = await _cn(client, auth, None, [{"sku": sku, "qty": 1}])
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": cn})
    await session.execute(update(Projection).where(
        Projection.company_id == row.company_id, Projection.entity_id == cn,
    ).values(state={**row.state, "original_doc_id": f"doc:{uuid.uuid4()}"}))
    await session.commit()
    await _no_sale(session, auth, await _return(client, auth, cn, sku, 1), 40.0, sku)
    assert await _back(session, auth, [lot]) == {}


async def _cogs_back(session, auth, cn: str) -> Decimal:
    """The cost of goods sold credit note ``cn``'s standing entries took back, as posted."""
    from sqlalchemy import select

    from celerp.models.projections import Projection
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
        Projection.entity_id.like(f"je:auto:{cn}:%")))).scalars().all()
    return sum((Decimal(str(e.get("credit") or 0)) - Decimal(str(e.get("debit") or 0))
                for p in rows if (p.state or {}).get("status") == "posted"
                for e in p.state.get("entries") or [] if "cogs" in (e.get("account_roles") or [])), Decimal(0))


async def _take_back(client, auth, cn: str, sku: str, lots: list[str]):
    """One receipt on ``cn`` taking one unit of each of ``lots`` back."""
    return await client.post(f"/docs/{cn}/receive-return", headers=auth["headers"], json={
        "items": [{"sku": sku, "quantity": 1, "item_id": lot} for lot in lots],
        "idempotency_key": f"ret-{uuid.uuid4()}"})


async def _sub_cent_sale(client, session, auth, sku: str, accounts: tuple[str | None, ...]):
    """A lot of 2 units costing 0.01 per entry of ``accounts`` (None: opening stock, "1130-P":
    received on a purchase order, so it is booked on the purchased inventory account), shipped
    on one invoice, and a note on it for every unit. Gives lots, invoice, note."""
    from test_receipt_accounting import _doc, _receive
    lots = []
    for account in accounts:
        if account == "1130-P":
            po = await _doc(client, auth, "purchase_order", [{"sku": sku, "name": "Beads", "quantity": 2, "unit_price": 0.005}])
            r = await _receive(client, auth, po, {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": 2})
            assert r.status_code == 200, r.text
            [lot] = (await session.get(Projection, {"company_id": auth["company_id"], "entity_id": po})).state["received_item_ids"]
            session.expire_all()
            lots.append(lot)
        else:
            lots.append(await _lot(client, auth, sku, 2, 0.01))
    inv = await _invoice(client, auth, [(lot, sku, 2) for lot in lots])
    await _ship(client, auth, inv, *lots)
    return lots, inv, await _cn(client, auth, inv, [{"sku": sku, "qty": 2 * len(lots)}])


async def test_a_sub_cent_history_takes_back_only_what_its_journal_booked(client, session, auth):
    """The owner's counterexample: 2 units shipped at a cost of sales of 0.01; v2.10.0 took one
    back at a unit cost of 0.005 and posted 0.01. The last unit takes back nothing: the sale's
    0.01 comes back once, read from what the receipt's journal posted, never 0.005 worked out
    from the lot (which would take another 0.01 back, 0.02 in all)."""
    sku = f"RSC-{uuid.uuid4().hex[:4]}"
    [lot], _inv, cn = await _sub_cent_sale(client, session, auth, sku, (None,))
    r = await _return(client, auth, cn, sku, 1)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [b["item_id"] for b in r.json()["received_items"]], unit_cost=0.005)
    assert await _cogs_back(session, auth, cn) == Decimal("0.01")
    r = await _return(client, auth, cn, sku, 1)
    assert r.status_code == 200, r.text
    assert r.json()["total_cogs_reversed"] == "0.00", r.text
    assert await _cogs_back(session, auth, cn) == Decimal("0.01")
    assert (await _back(session, auth, [lot]))[lot] == (Decimal(2), Decimal("0.01"))


@pytest.mark.parametrize("accounts, booked, later", [
    ((None, None), "0.01", "0.01"),  # one account: 0.005 + 0.005 summed, then rounded once
    ((None, "1130-P"), "0.02", "0.00"),  # two accounts: each rounded on its own
])
async def test_a_receipt_of_lots_summed_before_rounding_hands_out_what_it_posted(client, session, auth, accounts, booked, later):
    """Two lots of 2 units at 0.01 shipped on one invoice (0.02 of sales cost); v2.10.0 took one
    unit of each back in one receipt at 0.005 a unit, summing the lots per account before
    rounding. The other unit of each takes back what the sale has left of what that journal
    posted, so 0.02 comes back in all, again after an undo of both receipts and receiving
    them again, and a rebuild reads the same."""
    from test_list_carried_totals import _rebuild
    sku = f"RSA-{uuid.uuid4().hex[:4]}"
    lots, _inv, cn = await _sub_cent_sale(client, session, auth, sku, accounts)
    r = await _take_back(client, auth, cn, sku, lots)
    assert r.status_code == 200, r.text
    await _as_the_release_wrote(session, auth, [b["item_id"] for b in r.json()["received_items"]], unit_cost=0.005)
    assert await _cogs_back(session, auth, cn) == Decimal(booked)
    r = await _take_back(client, auth, cn, sku, lots)
    assert r.status_code == 200, r.text
    assert r.json()["total_cogs_reversed"] == later, r.text
    assert await _cogs_back(session, auth, cn) == Decimal("0.02")
    back = await _back(session, auth, lots)
    assert sum(v for _u, v in back.values()) == Decimal("0.02"), back
    await _rebuild(session, auth["company_id"])
    assert await _back(session, auth, lots) == back
    u = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert u.status_code == 200, u.text
    assert await _cogs_back(session, auth, cn) == Decimal(0)
    for _ in range(2):
        r = await _take_back(client, auth, cn, sku, lots)
        assert r.status_code == 200, r.text
    assert await _cogs_back(session, auth, cn) == Decimal("0.02")


async def _sale_as_the_release_wrote(session, auth, inv: str, lots: list[str], unit_cost: float) -> tuple[Decimal, list[str]]:
    """Rewrite invoice ``inv``'s sale of ``lots`` as v2.10.0 booked it: each lot a unit
    ``cost_price`` and no cost_total, and the finalize entry's cost of sales one line's cost
    rounded once (git show v2.10.0:celerp/services/auto_je.py, _span_line_lots and _shares),
    on its journal lines and its allocation snapshot. Gives what the sale booked and the lots it
    shipped (``lots``, or parts split off them)."""
    from sqlalchemy import select, update

    from celerp.models.ledger import LedgerEntry
    from celerp.models.projections import Projection
    from celerp.services.account_roles import sold_lot_key
    from celerp.services.auto_je import _cogs_entries, recognized_cogs
    from celerp.services.money import round_money, to_stored_float
    cid = auth["company_id"]
    je_id = (await recognized_cogs(session, cid, inv)).je_id
    amount = to_stored_float(round_money(Decimal(str(unit_cost)) * len(lots), "USD"))
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == cid, Projection.entity_type == "item",
        Projection.state["status_doc_id"].as_string() == inv))).scalars().all()
    assert {r.state.get("split_from") or r.entity_id for r in rows} == set(lots), rows
    [code] = {await sold_lot_key(session, cid, row.entity_id, row.state) for row in rows}
    cogs = [{**e, "debit": to_stored_float(e["debit"]), "credit": to_stored_float(e["credit"])}
            for e in await _cogs_entries(session, cid, {code: amount}, docs=[inv])]
    for row in rows:  # every read before any write: the lock order every writer keeps
        await session.execute(update(Projection).where(
            Projection.company_id == cid, Projection.entity_id == row.entity_id).values(state={
                **{k: v for k, v in row.state.items() if k != "cost_total"}, "cost_price": unit_cost}))

    def booked(entries: list[dict]) -> list[dict]:
        return [e for e in entries if "cogs" not in (e.get("account_roles") or []) and e.get("account") != code] + cogs

    row = await session.get(Projection, {"company_id": cid, "entity_id": je_id})
    await session.execute(update(Projection).where(Projection.company_id == cid, Projection.entity_id == je_id)
                          .values(state={**row.state, "entries": booked(row.state["entries"])}))
    made = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == cid, LedgerEntry.entity_id == je_id,
        LedgerEntry.event_type == "acc.journal_entry.created"))).scalars().all()
    for e in made:
        allocations = {}
        for idx, alloc in (e.metadata_.get("cogs_allocations") or {}).items():
            assert {x["lot_entity_id"] for x in alloc["lots"]} == set(lots), alloc
            allocations[idx] = {**alloc, "amount": amount, "lots": [
                {**{k: v for k, v in x.items() if k != "booked"}, "unit_cost": unit_cost} for x in alloc["lots"]]}
        await session.execute(update(LedgerEntry).where(LedgerEntry.id == e.id).values(
            data={**e.data, "entries": booked(e.data["entries"])},
            metadata_={**e.metadata_, "cogs_allocations": allocations}))
    await session.commit()
    return Decimal(str(amount)), sorted(r.entity_id for r in rows)


@pytest.mark.parametrize("second", [1, 3])  # the second lot shipped whole, or a part split off it
async def test_a_release_sale_line_spanning_sub_cent_lots_comes_back_as_booked(client, session, auth, second):
    """One invoice line of 2 units spans two lots; v2.10.0 costed them at 0.005 a unit and
    booked the line's 0.01 once, and its books were trued up since by whatever adjustment
    stands on the invoice now. Both units come back: exactly the cost of sales the invoice's
    standing entries relieved comes back in all, never each lot's cost rounded on its own on
    top of it. Undoing the receipt and receiving again books the same; a rebuild reads the same."""
    from test_list_carried_totals import _rebuild
    sku = f"RSS-{uuid.uuid4().hex[:4]}"
    a, b = await _lot(client, auth, sku, 1, 0.01), await _lot(client, auth, sku, second, 0.01 * second)
    inv = await _invoice(client, auth, [(a, sku, 2)])
    await _ship(client, auth, inv, a)
    booked, [a, b] = await _sale_as_the_release_wrote(session, auth, inv, [a, b], 0.005)
    assert booked == Decimal("0.01")
    cn = await _cn(client, auth, inv, [{"sku": sku, "qty": 2}])
    relieved = -await _cogs_back(session, auth, inv)
    r = await _take_back(client, auth, cn, sku, [a, b])
    assert r.status_code == 200, r.text
    assert Decimal(r.json()["total_cogs_reversed"]) == relieved, r.text
    assert await _cogs_back(session, auth, cn) == relieved
    back = await _back(session, auth, [a, b])
    assert sum(v for _u, v in back.values()) == relieved, back
    await _rebuild(session, auth["company_id"])
    assert await _back(session, auth, [a, b]) == back
    u = await client.delete(f"/docs/{cn}/receive-return", headers=auth["headers"])
    assert u.status_code == 200, u.text
    assert await _cogs_back(session, auth, cn) == Decimal(0)
    for lot in (a, b):  # a second return, one unit at a time
        r = await _take_back(client, auth, cn, sku, [lot])
        assert r.status_code == 200, r.text
    assert await _cogs_back(session, auth, cn) == relieved
