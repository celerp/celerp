# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A late correction to an item's cost follows the cost to wherever it went.

A merge folds its sources' cost into the result, and a sale moves a lot's cost
into cost of goods sold. Correcting a source's cost afterwards carries the same
difference into every merge result downstream and trues up the COGS of a sold
lot, in one transaction, or the correction is refused and nothing changes.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select

from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from test_helpers import TZ, invoices_booking_one_lot_twice, merge_items
from ui.i18n import refusal_text


async def _item(client, auth, cost_total: float | None, qty: float = 1, sku: str | None = None,
                sell_by: str = "piece") -> str:
    data = {"sku": sku or f"CR-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": qty,
            "sell_by": sell_by, "status": "available"}
    if cost_total is not None:
        data["cost_total"] = cost_total
    r = await client.post("/items", headers=auth["headers"], json=data)
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _merge(client, auth, sources: list[str], **extra) -> str:
    r = await merge_items(client, headers=auth["headers"],
                          json={"source_entity_ids": sources, "target_sku_from": sources[0], **extra})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _set_cost(client, auth, item_id: str, cost_total, headers=None, key: str | None = None,
                    scope: str | None = None, field: str = "cost_total"):
    """Type ``cost_total`` into the item's ``field`` (cost_price: a unit cost), with the
    correction scope the person chose when one is given."""
    body = {"fields_changed": {field: {"old": None, "new": cost_total}}}
    if key:
        body["idempotency_key"] = key
    if scope:
        body["cost_scope"] = scope
    return await client.patch(f"/items/{item_id}", headers=headers or auth["headers"], json=body)


async def _state(session, auth, entity_id: str) -> dict:
    session.expire_all()
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": entity_id})
    return row.state if row is not None else {}


async def _cost(session, auth, entity_id: str):
    return (await _state(session, auth, entity_id)).get("cost_total")


async def _invoice(client, session, auth, *item_ids: str) -> str:
    """Invoice each whole lot on its own line, in order, and finalize."""
    lines = []
    for item_id in item_ids:
        state = await _state(session, auth, item_id)
        lines.append({"sku": state["sku"], "name": "Lot", "quantity": state["quantity"],
                      "unit_price": 500.0, "entity_id": item_id})
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "ref_id": f"INV-{uuid.uuid4().hex[:6]}",
        "line_items": lines, "total": 500.0 * len(lines),
    })
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    assert (await client.post(f"/docs/{doc_id}/finalize", headers=auth["headers"])).status_code == 200
    return doc_id


async def _fulfil(client, doc_id: str, auth, *item_ids: str) -> None:
    r = await client.post(f"/docs/{doc_id}/fulfill-lines", headers=auth["headers"],
                          json={"line_entity_ids": list(item_ids)})
    assert r.status_code == 200, r.text


async def _sell(client, session, auth, *item_ids: str) -> str:
    """Invoice each whole lot on its own line, finalize, and fulfil them."""
    doc_id = await _invoice(client, session, auth, *item_ids)
    await _fulfil(client, doc_id, auth, *item_ids)
    return doc_id


async def _doc_cogs(session, auth, doc_id: str) -> float:
    """Cost of goods sold the document's posted entries recognize in total.

    A cost move debits the invoice that shipped the goods and credits the invoice
    that had set them aside, inside one entry, so it is split between the two."""
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"],
        Projection.entity_type == "journal_entry",
        Projection.entity_id.like(f"je:auto:{doc_id}:%") | (
            Projection.entity_id.like("je:auto:%:cost-move:%")
            & Projection.entity_id.like(f"%:{doc_id}")),
    ))).scalars().all()
    total = 0.0
    for r in rows:
        if r.state.get("status") != "posted":
            continue
        entries = [e for e in r.state.get("entries", []) if e["account"] == "5100"]
        if ":cost-move:" not in r.entity_id:
            total += _cogs(r.state)
        elif r.entity_id.startswith(f"je:auto:{doc_id}:"):
            total += sum(float(e.get("debit") or 0) for e in entries)
        else:
            total -= sum(float(e.get("credit") or 0) for e in entries)
    return round(total, 2)


async def _cogs_adjustments(session, auth, doc_id: str) -> dict[str, dict]:
    """Live COGS adjustment JEs of a doc, keyed by JE id."""
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"],
        Projection.entity_type == "journal_entry",
        Projection.entity_id.like(f"je:auto:{doc_id}:cogs-adj:%"),
    ))).scalars().all()
    return {r.entity_id: r.state for r in rows}


def _cogs(je_state: dict) -> float:
    """Signed 5100 movement of one JE (debit positive)."""
    return round(sum(float(e.get("debit") or 0) - float(e.get("credit") or 0)
                     for e in je_state.get("entries", []) if e["account"] == "5100"), 2)


async def _count(session, auth, **where) -> int:
    q = select(func.count()).select_from(LedgerEntry).where(LedgerEntry.company_id == auth["company_id"])
    for k, v in where.items():
        q = q.where(getattr(LedgerEntry, k) == v)
    return (await session.execute(q)).scalar()


# -- Inventory: the delta follows the merge lineage -------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("new_a, expected_c", [(120.0, 170.0), (70.0, 120.0)])
async def test_source_correction_moves_merge_result_by_the_same_delta(client, session, auth, new_a, expected_c):
    a, b = await _item(client, auth, 100.0), await _item(client, auth, 50.0)
    c = await _merge(client, auth, [a, b])
    assert await _cost(session, auth, c) == 150.0
    r = await _set_cost(client, auth, a, new_a)
    assert r.status_code == 200, r.text
    assert await _cost(session, auth, a) == new_a
    assert await _cost(session, auth, c) == expected_c


@pytest.mark.asyncio
async def test_a_merge_result_is_never_restated_to_a_figure_the_books_cannot_hold(client, session, auth):
    """A part at 0.50 merged with one at 300,000,000,000,000.00 makes 300,000,000,000,000.50. Correcting the part
    to 0.45 would put the result at 300,000,000,000,000.45, a figure no stored float reads back as (it would
    store .4375 and read as .44): the correction is refused naming the figure and neither cost moves."""
    a, b = await _item(client, auth, 0.5), await _item(client, auth, 300000000000000.0)
    c = await _merge(client, auth, [a, b])
    assert await _cost(session, auth, c) == 300000000000000.5
    r = await _set_cost(client, auth, a, 0.45)
    assert r.status_code == 422, r.text
    assert (r.json()["detail"]["message_key"], r.json()["detail"]["params"]["amount"]) == (
        "money.err_total_unstorable", "300000000000000.45")
    assert (await _cost(session, auth, a), await _cost(session, auth, c)) == (0.5, 300000000000000.5)


@pytest.mark.asyncio
async def test_correction_flows_through_two_generations_exactly_once(client, session, auth):
    a, b, d = (await _item(client, auth, 100.0), await _item(client, auth, 50.0),
               await _item(client, auth, 30.0))
    c = await _merge(client, auth, [a, b])
    e = await _merge(client, auth, [c, d])
    assert await _cost(session, auth, e) == 180.0
    assert (await _set_cost(client, auth, a, 110.0)).status_code == 200
    assert await _cost(session, auth, c) == 160.0
    assert await _cost(session, auth, e) == 190.0
    for eid in (c, e):
        assert await _count(session, auth, entity_id=eid, event_type="item.cost_adjusted") == 1


@pytest.mark.asyncio
async def test_independent_adjustment_of_the_result_is_preserved(client, session, auth):
    a, b = await _item(client, auth, 100.0), await _item(client, auth, 50.0)
    c = await _merge(client, auth, [a, b])
    assert (await _set_cost(client, auth, c, 200.0)).status_code == 200
    assert (await _set_cost(client, auth, a, 120.0)).status_code == 200
    # 200 kept, plus the inherited +20; never rebuilt from source totals (170).
    assert await _cost(session, auth, c) == 220.0


@pytest.mark.asyncio
async def test_cost_price_endpoint_restates_through_lineage(client, session, auth):
    a, b = await _item(client, auth, 100.0, qty=2), await _item(client, auth, 50.0)
    c = await _merge(client, auth, [a, b])
    r = await client.post(f"/items/{a}/price", headers=auth["headers"],
                          json={"price_type": "cost_price", "new_price": 60.0})
    assert r.status_code == 200, r.text
    assert await _cost(session, auth, a) == 120.0
    assert await _cost(session, auth, c) == 170.0


@pytest.mark.asyncio
async def test_the_same_restatement_sent_again_adds_nothing(client, session, auth):
    a, b = await _item(client, auth, 100.0), await _item(client, auth, 50.0)
    c = await _merge(client, auth, [a, b])
    doc = await _sell(client, session, auth, c)
    key = f"restate-{uuid.uuid4().hex}"
    assert (await _set_cost(client, auth, a, 130.0, key=key)).status_code == 200
    before = await _count(session, auth)
    r = await _set_cost(client, auth, a, 130.0, key=key)
    assert r.status_code == 200, r.text
    assert await _count(session, auth) == before
    assert await _cost(session, auth, c) == 180.0
    assert [_cogs(s) for s in (await _cogs_adjustments(session, auth, doc)).values()] == [30.0]


# -- COGS: a sold lot's correction is trued up, dated today -----------------

@pytest.mark.asyncio
@pytest.mark.parametrize("new_a, delta", [(120.0, 20.0), (90.0, -10.0)])
async def test_sold_merge_result_posts_cogs_adjustment(client, session, auth, new_a, delta):
    a, b = await _item(client, auth, 100.0), await _item(client, auth, 50.0)
    c = await _merge(client, auth, [a, b])
    doc = await _sell(client, session, auth, c)
    assert await _cogs_adjustments(session, auth, doc) == {}
    assert (await _set_cost(client, auth, a, new_a)).status_code == 200
    adjustments = await _cogs_adjustments(session, auth, doc)
    assert len(adjustments) == 1
    (je_id, je), = adjustments.items()
    assert re.fullmatch(rf"je:auto:{re.escape(doc)}:cogs-adj:restate-[0-9a-f]{{16}}", je_id)
    assert je["status"] == "posted"
    assert _cogs(je) == delta
    inventory = [x for x in je["entries"] if x["account"] != "5100"]
    assert round(sum(float(x.get("debit") or 0) - float(x.get("credit") or 0) for x in inventory), 2) == -delta
    assert await _cost(session, auth, c) == 150.0 + delta


@pytest.mark.asyncio
async def test_sold_item_correction_is_dated_today_in_business_time(client, session, auth):
    from celerp.services.business_time import business_date_at

    item = await _item(client, auth, 100.0)
    doc = await _sell(client, session, auth, item)
    fin_before = await _count(session, auth, entity_id=f"je:auto:{doc}:fin")
    today = business_date_at(datetime.now(timezone.utc), TZ)
    assert (await _set_cost(client, auth, item, 112.0)).status_code == 200
    (je_id, je), = (await _cogs_adjustments(session, auth, doc)).items()
    assert _cogs(je) == 12.0
    created = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == je_id,
        LedgerEntry.event_type == "acc.journal_entry.created"))).scalars().one()
    assert created.data["ts"] == today
    assert created.metadata_["trigger"] == "item.cost_restated"
    assert created.metadata_["item_id"] == item
    # The sale's own recognition is appended to, never rewritten.
    assert await _count(session, auth, entity_id=f"je:auto:{doc}:fin") == fin_before


@pytest.mark.asyncio
async def test_reshipping_after_a_reversal_recognizes_the_corrected_cost(client, session, auth):
    a, b = await _item(client, auth, 100.0), await _item(client, auth, 50.0)
    c = await _merge(client, auth, [a, b])
    doc = await _sell(client, session, auth, c)
    assert (await _set_cost(client, auth, a, 120.0)).status_code == 200
    assert await _doc_cogs(session, auth, doc) == 170.0
    r = await client.post(f"/docs/{doc}/revert-lines", headers=auth["headers"], json={"line_entity_ids": [c]})
    assert r.status_code == 200, r.text
    assert (await _state(session, auth, c))["status"] == "available"
    assert await _cost(session, auth, c) == 170.0
    # The goods are back in stock, so the invoice no longer recognizes their cost.
    assert await _doc_cogs(session, auth, doc) == 0.0

    # Shipped again, it recognizes the corrected cost.
    await _fulfil(client, doc, auth, c)
    assert await _doc_cogs(session, auth, doc) == 170.0


@pytest.mark.asyncio
async def test_a_correction_reaches_a_line_holding_part_of_what_it_took_back(client, session, auth):
    """A line spanning two lots ships both and takes both back; one is sold elsewhere, so the
    line is reserved again with the other and a third lot. The sale elsewhere takes the sold
    lot's own booked 50, never half of the line's 150, so the line holds the other lot's 100
    and a correction of that lot reaches it whole: 100 + 20, with 50 on the other sale."""
    h = auth["headers"]
    sku = f"CR-{uuid.uuid4().hex[:6]}"
    a, b = await _item(client, auth, 100.0, sku=sku), await _item(client, auth, 50.0, sku=sku)
    r = await client.post("/docs", headers=h, json={
        "doc_type": "invoice", "ref_id": f"INV-{uuid.uuid4().hex[:6]}", "total": 1000.0,
        "line_items": [{"sku": sku, "name": "Lot", "quantity": 2, "unit_price": 500.0, "entity_id": a}]})
    assert r.status_code == 200, r.text
    doc = r.json()["id"]
    assert (await client.post(f"/docs/{doc}/finalize", headers=h)).status_code == 200
    assert await _doc_cogs(session, auth, doc) == 150.0
    line = [(await _state(session, auth, doc))["line_items"][0]["line_id"]]
    for action, body in (("fulfill-lines", {}), ("revert-lines", {})):
        r = await client.post(f"/docs/{doc}/{action}", headers=h, json={"line_ids": line, **body})
        assert r.status_code == 200, r.text
    other = await _sell(client, session, auth, b)
    c = await _item(client, auth, 70.0, sku=sku)
    r = await client.post(f"/docs/{doc}/reserve-lines", headers=h, json={"line_ids": line, "new_status": "reserved"})
    assert r.status_code == 200, r.text
    assert sorted(r.json()["reserved"]) == sorted([a, c])

    assert (await _set_cost(client, auth, a, 120.0)).status_code == 200
    assert (await _doc_cogs(session, auth, doc), await _doc_cogs(session, auth, other)) == (120.0, 50.0)


# -- COGS: a correction before fulfilment reaches the finalized invoice ------

@pytest.mark.asyncio
@pytest.mark.parametrize("fulfil_after", [False, True])
async def test_correction_after_finalize_adjusts_the_recognized_cogs(client, session, auth, fulfil_after):
    item = await _item(client, auth, 100.0)
    doc = await _invoice(client, session, auth, item)
    assert await _doc_cogs(session, auth, doc) == 100.0
    assert (await _set_cost(client, auth, item, 120.0)).status_code == 200
    assert await _doc_cogs(session, auth, doc) == 120.0
    if fulfil_after:
        await _fulfil(client, doc, auth, item)
        assert await _doc_cogs(session, auth, doc) == 120.0


@pytest.mark.asyncio
@pytest.mark.parametrize("correct_while_void", [False, True])
async def test_voiding_and_restoring_the_invoice_keeps_the_corrected_cost(client, session, auth, correct_while_void):
    item = await _item(client, auth, 100.0)
    doc = await _invoice(client, session, auth, item)
    if not correct_while_void:
        assert (await _set_cost(client, auth, item, 120.0)).status_code == 200
    r = await client.post(f"/docs/{doc}/void", headers=auth["headers"], json={})
    assert r.status_code == 200, r.text
    assert await _doc_cogs(session, auth, doc) == 0.0
    if correct_while_void:
        assert (await _set_cost(client, auth, item, 120.0)).status_code == 200
        assert await _doc_cogs(session, auth, doc) == 0.0
    r = await client.post(f"/docs/{doc}/unvoid", headers=auth["headers"], json={})
    assert r.status_code == 200, r.text
    assert await _doc_cogs(session, auth, doc) == 120.0


@pytest.mark.asyncio
async def test_correction_of_a_merge_source_reaches_the_invoice_of_the_result(client, session, auth):
    a, b = await _item(client, auth, 100.0), await _item(client, auth, 50.0)
    c = await _merge(client, auth, [a, b])
    doc = await _invoice(client, session, auth, c)
    assert (await _set_cost(client, auth, a, 90.0)).status_code == 200
    assert await _doc_cogs(session, auth, doc) == 140.0
    await _fulfil(client, doc, auth, c)
    assert await _doc_cogs(session, auth, doc) == 140.0


@pytest.mark.asyncio
async def test_reverting_the_invoice_to_draft_ends_its_recognition(client, session, auth):
    item = await _item(client, auth, 100.0)
    doc = await _invoice(client, session, auth, item)
    assert (await _set_cost(client, auth, item, 120.0)).status_code == 200
    r = await client.post(f"/docs/{doc}/revert-to-draft", headers=auth["headers"], json={})
    assert r.status_code == 200, r.text
    assert await _doc_cogs(session, auth, doc) == 0.0
    assert (await client.post(f"/docs/{doc}/finalize", headers=auth["headers"])).status_code == 200
    assert await _doc_cogs(session, auth, doc) == 120.0


async def _stock_left(session, auth) -> dict:
    """What every account ever posted to as stock holds, from the posted entries."""
    from celerp.services import lot_origin
    from celerp.services.account_roles import current_settings
    settings = await current_settings(session, auth["company_id"])
    entries = await lot_origin._posted_entries(session, auth["company_id"])
    return await lot_origin.stock_balances(session, auth["company_id"], settings,
                                           lot_origin.stock_accounts(settings, entries))


@pytest.mark.asyncio
async def test_small_corrections_on_two_lines_move_what_the_lots_are_booked_at(client, session, auth):
    a, b = await _item(client, auth, 1.0), await _item(client, auth, 1.0)
    doc = await _sell(client, session, auth, a, b)
    assert await _doc_cogs(session, auth, doc) == 2.0
    assert (await _set_cost(client, auth, a, 1.004)).status_code == 200
    assert (await _set_cost(client, auth, b, 1.004)).status_code == 200
    # Each lot is on the books to the cent (1.00), so the sale's cost stays 2.00 and no cent
    # is taken from a stock account no lot holds it on.
    assert await _doc_cogs(session, auth, doc) == 2.0
    assert set((await _stock_left(session, auth)).values()) == {0}
    # A correction that moves a lot's booked cent reaches the invoice.
    assert (await _set_cost(client, auth, a, 1.006)).status_code == 200
    assert await _doc_cogs(session, auth, doc) == 2.01
    assert set((await _stock_left(session, auth)).values()) == {0}


# Two stored costs near the largest amount the books take sit 0.125 apart as binary floats,
# so a difference worked out in floats adjusts by 0.13 where the true difference is 0.10.
BIG, BIGGER = 900000000000000.10, 900000000000000.20


@pytest.mark.asyncio
@pytest.mark.parametrize("ship, qty, expected", [(True, 1, 0.10), (False, 1, 0.10), (False, 3, 0.10)])
async def test_a_correction_adjusts_cogs_by_the_exact_difference_of_the_stored_costs(
        client, session, auth, ship, qty, expected):
    item = await _item(client, auth, BIG, qty=qty)
    doc = await (_sell if ship else _invoice)(client, session, auth, item)
    assert (await _set_cost(client, auth, item, BIGGER)).status_code == 200
    adjustments = await _cogs_adjustments(session, auth, doc)
    assert round(sum(_cogs(je) for je in adjustments.values()), 2) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("cost,booked", [(1.004, 2.0), (1.005, 2.02), (0.335, 0.68)])
async def test_small_corrections_on_two_lines_move_each_lot_at_its_booked_cost(client, session, auth, cost, booked):
    from mfg_runs import balances
    from celerp.services.account_roles import lot_account

    a, b = await _item(client, auth, 1.0), await _item(client, auth, 1.0)
    doc = await _sell(client, session, auth, a, b)
    assert await _doc_cogs(session, auth, doc) == 2.0
    stock = lot_account(await _state(session, auth, a))
    before = await balances(session, auth)
    assert (await _set_cost(client, auth, a, cost)).status_code == 200
    assert (await _set_cost(client, auth, b, cost)).status_code == 200
    # Each lot is booked at its cost to the cent (1.004 at 1.00, 1.005 at 1.01, 0.335 at
    # 0.34), so cost of sales is their sum: a total of the raw costs rounded once would
    # move a cent that no lot carries.
    assert await _doc_cogs(session, auth, doc) == booked
    # Neither lot is in stock, so the value change the restatement books on the stock
    # account (against stock gains or shrinkage) is what the true-up moves to cost of sales.
    assert (await balances(session, auth)).get(stock, 0.0) == before.get(stock, 0.0) == 0.0


@pytest.mark.asyncio
async def test_a_small_correction_on_a_written_off_lot_moves_its_booked_cost(client, session, auth):
    from mfg_runs import balances
    from test_gl_impact_sources import _write_off
    from celerp.services.account_roles import lot_account

    item = await _item(client, auth, 1.0)
    stock = lot_account(await _state(session, auth, item))
    wo = await _write_off(client, auth["headers"], {"entity_id": item, "quantity": 1})
    assert (await _set_cost(client, auth, item, 0.335)).status_code == 200
    # The write-off now carries the lot at 0.34, its cost to the cent, not 1.00 less a
    # raw change of 0.665 rounded on its own (0.33).
    assert (await balances(session, auth)).get("6950") == 0.34
    assert (await client.post(f"/lists/{wo}/undo-write-off", headers=auth["headers"])).status_code == 200
    assert (await balances(session, auth)).get(stock) == 0.34


# -- Fail closed: nothing changes when the consequence is not exact ---------

async def _assert_refused(client, session, auth, root: str, watch: list[str], *, new_cost=120.0, fragment: str):
    before = {eid: await _cost(session, auth, eid) for eid in [root, *watch]}
    events = await _count(session, auth)
    r = await _set_cost(client, auth, root, new_cost)
    assert r.status_code == 409, r.text
    assert fragment in refusal_text(r.json()["detail"])
    assert {eid: await _cost(session, auth, eid) for eid in [root, *watch]} == before
    assert await _count(session, auth) == events


async def _split_one(client, auth, lot: str) -> str:
    r = await client.post(f"/items/{lot}/split", headers=auth["headers"], json={"children": [{"quantity": 1}]})
    assert r.status_code == 200, r.text
    return r.json()["children"][0]["id"]


@pytest.mark.asyncio
async def test_split_root_carries_its_correction_to_the_part(client, session, auth):
    """The lot keeps the cost typed for what it holds; the part split off gets the same
    correction per unit."""
    item = await _item(client, auth, 100.0, qty=2)
    part = await _split_one(client, auth, item)
    r = await _set_cost(client, auth, item, 60.0)
    assert r.status_code == 200, r.text
    assert (await _cost(session, auth, item), await _cost(session, auth, part)) == (60.0, 60.0)


@pytest.mark.asyncio
async def test_split_result_shares_the_merged_correction_by_its_split(client, session, auth):
    """A merge result split later shares a source's correction by the quantities of that split."""
    a, b = await _item(client, auth, 100.0, qty=2), await _item(client, auth, 50.0, qty=2)
    c = await _merge(client, auth, [a, b])
    part = await _split_one(client, auth, c)
    r = await _set_cost(client, auth, a, 120.0)
    assert r.status_code == 200, r.text
    assert [await _cost(session, auth, x) for x in (a, c, part)] == [120.0, 127.5, 42.5]


@pytest.mark.asyncio
async def test_split_meanwhile_refuses_and_writes_nothing(client, session, auth, monkeypatch):
    """A part split off the lot after the correction was planned and before its lots were
    locked is a lot the plan did not see: the correction is refused and nothing is written."""
    from celerp_inventory import services
    from celerp_inventory.routes import split_off_child

    item = await _item(client, auth, 100.0, qty=10)
    await _split_one(client, auth, item)
    planned = services._restatement
    calls = []

    async def split_between_plans(session_, company_id, *args, **kwargs):
        plan = await planned(session_, company_id, *args, **kwargs)
        if not calls:
            calls.append(plan)
            row = await session_.get(Projection, {"company_id": company_id, "entity_id": item})
            await split_off_child(session_, company_id=company_id, user_id=auth["user_id"], parent_proj=row,
                                  child_qty=1, action="ship")
        return plan

    monkeypatch.setattr(services, "_restatement", split_between_plans)
    events, cost = await _count(session, auth), await _cost(session, auth, item)
    r = await _set_cost(client, auth, item, 90.0)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["message_key"] == "inventory.err_restate_changed_meanwhile"
    assert calls, "the correction was never planned"
    assert await _count(session, auth) == events
    assert await _cost(session, auth, item) == cost


@pytest.mark.asyncio
async def test_manufacturing_eligibility_unchanged_for_split_lots(client, session, auth):
    """Manufacturing records a run's final cost only on lots whose cost is all on them or
    went whole into a merge or sale; a split lot stays outside that, whatever a person may
    now correct by hand."""
    from celerp_inventory.services import cost_can_be_restated

    item = await _item(client, auth, 100.0, qty=2)
    await _split_one(client, auth, item)
    state = await _state(session, auth, item)
    assert await cost_can_be_restated(session, auth["company_id"], item, state) is False


@pytest.mark.asyncio
async def test_partly_consumed_result_refuses_correction(client, session, auth):
    a, b = await _item(client, auth, 100.0), await _item(client, auth, 50.0)
    c = await _merge(client, auth, [a, b])
    from celerp.events.engine import emit_event
    await emit_event(session, company_id=auth["company_id"], entity_id=c, entity_type="item",
                     event_type="item.consumed", data={"quantity_consumed": 0.5},
                     actor_id=auth["user_id"], location_id=None, source="test",
                     idempotency_key=f"consume-{uuid.uuid4().hex}", metadata_={})
    await session.commit()
    await _assert_refused(client, session, auth, a, [c], fragment="cannot be carried")


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["missing", "cycle", "back_to_root", "unrecorded"])
async def test_broken_lineage_refuses_correction_atomically(client, session, auth, broken):
    a, b = await _item(client, auth, 100.0), await _item(client, auth, 50.0)
    c = await _merge(client, auth, [a, b])
    d = await _item(client, auth, 10.0)
    e = await _merge(client, auth, [c, d])
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": e})
    state = dict(row.state)
    if broken == "missing":
        state["merged_into"], state["status"] = "item:gone", "merged"
    elif broken == "back_to_root":
        state["merged_into"], state["status"] = a, "merged"
    elif broken == "unrecorded":
        state.pop("merged_into", None)
        state["status"] = "merged"
    else:
        state["merged_into"], state["status"] = c, "merged"
    row.state = state
    await session.commit()
    await _assert_refused(client, session, auth, a, [c, e], fragment="lineage")


@pytest.mark.asyncio
@pytest.mark.parametrize("corrected", ["known", "unknown"])
async def test_merge_result_cost_stays_unknown_until_every_source_cost_is_known(client, session, auth, corrected):
    """A merge result whose goods cost is unknown because one source had none moves by a
    correction of the other source and stays unknown; entering the missing source's cost
    makes the result's cost known."""
    a, b = await _item(client, auth, 100.0), await _item(client, auth, None)
    c = await _merge(client, auth, [a, b])
    assert (await _state(session, auth, c)).get("goods_cost_unknown") is True
    r = await _set_cost(client, auth, a if corrected == "known" else b, 120.0 if corrected == "known" else 50.0)
    assert r.status_code == 200, r.text
    state = await _state(session, auth, c)
    assert state["cost_total"] == (120.0 if corrected == "known" else 150.0)
    assert bool(state.get("goods_cost_unknown")) is (corrected == "known")


@pytest.mark.asyncio
@pytest.mark.parametrize("then_split", [False, True])
async def test_split_with_no_record_of_its_parts_refuses_correction(client, session, auth, then_split):
    """A lot reduced for a split whose record of the parts never followed cannot show where
    the units went, even when a later split records its own, so the correction is refused."""
    from celerp.events.engine import emit_event

    lot = await _item(client, auth, 100.0, qty=4)
    await emit_event(session, company_id=auth["company_id"], entity_id=lot, entity_type="item",
                     event_type="item.quantity.adjusted", data={"new_qty": 3, "cost_base": 75.0},
                     actor_id=auth["user_id"], location_id=None, source="test",
                     idempotency_key=f"split-{uuid.uuid4().hex}", metadata_={"reason": "split_parent"})
    await session.commit()
    watch = [await _split_one(client, auth, lot)] if then_split else []
    await _assert_refused(client, session, auth, lot, watch, fragment="cannot be traced exactly")


@pytest.mark.asyncio
async def test_history_that_cannot_be_replayed_refuses_correction(client, session, auth):
    """A lot whose recorded history cannot be replayed (an edit with no record of what
    changed) cannot show where its cost went, so the correction is refused."""
    item = await _item(client, auth, 100.0)
    r = await client.patch(f"/items/{item}", headers=auth["headers"],
                           json={"fields_changed": {"name": {"old": "Lot", "new": "Lot A"}}})
    assert r.status_code == 200, r.text
    edit = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == item,
        LedgerEntry.event_type == "item.updated"))).scalars().one()
    edit.data = {"name": "Lot A"}
    await session.commit()
    await _assert_refused(client, session, auth, item, [], fragment="cannot be traced exactly")


async def sold_by_hand(session, auth, item: str) -> None:
    """A lot an older release let a user mark sold by hand, with no sale document."""
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": item})
    row.state = {**row.state, "status": "sold"}
    await session.commit()


@pytest.mark.asyncio
async def test_sale_with_no_document_saves_the_cost_and_posts_nothing(client, session, auth):
    item = await _item(client, auth, 100.0)
    await sold_by_hand(session, auth, item)
    jes = await _count(session, auth, event_type="acc.journal_entry.created")
    r = await _set_cost(client, auth, item, 120.0)
    assert r.status_code == 200, r.text
    assert await _cost(session, auth, item) == 120.0
    assert await _count(session, auth, event_type="acc.journal_entry.created") == jes


async def _memo_converted(client, session, auth, item: str, *, older: bool = False) -> str:
    """The lot out on a memo, then the memo invoiced in full onto a draft invoice, or with
    *older* converted the way an older release did it; returns the invoice."""
    from memo_draw_support import legacy_convert

    sku = (await _state(session, auth, item))["sku"]
    r = await client.post("/docs", headers=auth["headers"], json={"doc_type": "memo", "line_items": [
        {"entity_id": item, "sku": sku, "name": sku, "quantity": 1, "unit_price": 150.0, "sell_by": "piece"}]})
    assert r.status_code == 200, r.text
    memo = r.json()["id"]
    for path, body in ((f"/docs/{memo}/finalize", {}), (f"/docs/{memo}/fulfill-lines", {"line_entity_ids": [item]})):
        r = await client.post(path, headers=auth["headers"], json=body)
        assert r.status_code == 200, r.text
    if older:
        return await legacy_convert(client, session, auth, memo, [])
    r = await client.post(f"/docs/{memo}/convert", headers=auth["headers"], json={})
    assert r.status_code == 200, r.text
    return r.json()["target_doc_id"]


@pytest.mark.asyncio
async def test_sale_without_an_exact_invoice_line_refuses_correction(client, session, auth):
    # Converted the way an older release did it: the lot marked sold to the memo itself.
    from celerp.events.engine import emit_event

    item = await _item(client, auth, 100.0)
    invoice = await _memo_converted(client, session, auth, item, older=True)
    memo = (await _state(session, auth, invoice))["source_memo_id"]
    await emit_event(session, company_id=auth["company_id"], entity_id=item, entity_type="item",
                     event_type="item.status.set", data={"new_status": "sold", "source_doc_id": memo},
                     actor_id=auth["user_id"], location_id=None, source="memo_convert",
                     idempotency_key=str(uuid.uuid4()), metadata_={})
    await session.commit()
    assert (await _state(session, auth, item))["status"] == "sold"
    await _assert_refused(client, session, auth, item, [], fragment="invoice line")


@pytest.mark.asyncio
async def test_sale_billed_from_a_converted_memo_is_corrected_on_its_invoice(client, session, auth):
    from gl_support import gl_totals

    item = await _item(client, auth, 100.0)
    invoice = await _memo_converted(client, session, auth, item)
    r = await client.post(f"/docs/{invoice}/finalize", headers=auth["headers"])
    assert r.status_code == 200, r.text
    assert (await _state(session, auth, item))["status"] == "sold"
    assert (await gl_totals(session, auth["company_id"], entry_id_part=f":{invoice}:"))["5100"] == 100.0

    r = await _set_cost(client, auth, item, 120.0)
    assert r.status_code == 200, r.text
    assert await _cost(session, auth, item) == 120.0
    assert (await gl_totals(session, auth["company_id"], entry_id_part=f":{invoice}:"))["5100"] == 120.0


# -- Every cost writer goes through the same operation ----------------------

@pytest.mark.asyncio
async def test_cost_permission_is_unchanged(client, session):
    from test_helpers import perm_setup

    ctx = await perm_setup(client, session)
    admin, operator = ctx["admin_h"], ctx["operator_h"]
    ids = []
    for cost in (100.0, 50.0):
        r = await client.post("/items", headers=admin, json={
            "sku": f"P-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 1, "sell_by": "piece",
            "status": "available", "cost_total": cost})
        ids.append(r.json()["id"])
    r = await merge_items(client, headers=admin,
                          json={"source_entity_ids": ids, "target_sku_from": ids[0]})
    c = r.json()["id"]
    body = {"fields_changed": {"cost_total": {"old": 100.0, "new": 120.0}}}
    assert (await client.patch(f"/items/{ids[0]}", headers=operator, json=body)).status_code == 403
    r = await client.post(f"/items/{ids[0]}/price", headers=operator,
                          json={"price_type": "cost_total", "new_price": 120.0})
    assert r.status_code == 403
    assert (await client.get(f"/items/{c}", headers=admin)).json()["cost_total"] == 150.0
    assert (await client.patch(f"/items/{ids[0]}", headers=admin, json=body)).status_code == 200
    assert (await client.get(f"/items/{c}", headers=admin)).json()["cost_total"] == 170.0


@pytest.mark.asyncio
async def test_csv_cost_upsert_restates_through_lineage(client, session, auth):
    a, b = await _item(client, auth, 100.0), await _item(client, auth, 50.0)
    c = await _merge(client, auth, [a, b])
    record = {"entity_id": a, "event_type": "item.patched", "source": "csv_import",
              "data": {"name": "Lot", "cost_total": 130.0},
              "idempotency_key": f"csv:item:{a}:patch:{uuid.uuid4().hex}"}
    r = await client.post("/items/import/batch", headers=auth["headers"], json={"records": [record]})
    assert r.status_code == 200, r.text
    assert r.json()["updated"] == 1, r.json()
    assert await _cost(session, auth, a) == 130.0
    assert await _cost(session, auth, c) == 180.0
    # The same import sent again adds nothing.
    r = await client.post("/items/import/batch", headers=auth["headers"], json={"records": [record]})
    assert r.json()["skipped"] == 1
    assert await _cost(session, auth, c) == 180.0


@pytest.mark.asyncio
async def test_csv_cost_upsert_that_cannot_reconcile_changes_nothing(client, session, auth):
    a, b = await _item(client, auth, 100.0, qty=2), await _item(client, auth, 50.0, qty=2)
    c = await _merge(client, auth, [a, b])
    r = await client.post(f"/items/{c}/split", headers=auth["headers"], json={"children": [{"quantity": 1}]})
    assert r.status_code == 200, r.text
    record = {"entity_id": a, "event_type": "item.patched", "source": "csv_import",
              "data": {"name": "Renamed", "cost_total": 130.0},
              "idempotency_key": f"csv:item:{a}:patch:{uuid.uuid4().hex}"}
    r = await client.post("/items/import/batch", headers=auth["headers"], json={"records": [record]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["updated"] == 0 and any("which was later split" in e["message"] for e in body["errors"]), body
    state = await _state(session, auth, a)
    assert state["cost_total"] == 100.0 and state["name"] == "Lot"


@pytest.mark.asyncio
@pytest.mark.parametrize("history", ["counted_down", "split"])
@pytest.mark.parametrize("caller", ["connector", "batch_import"])
async def test_callers_outside_the_cost_editor_keep_strict_cost_semantics(client, session, auth, history, caller):
    """Only the cost editor chooses how far a correction reaches. A store sync and an item
    import keep refusing a cost change on a lot whose stock moved, and post nothing."""
    from celerp_inventory.services import CostRestatementConflict, update_item_from_connector

    lot = await _item(client, auth, 100.0, qty=4)
    if history == "split":
        await _split_one(client, auth, lot)
    else:
        r = await client.post(f"/items/{lot}/adjust", headers=auth["headers"], json={"new_qty": 3})
        assert r.status_code == 200, r.text
    before, events = await _state(session, auth, lot), await _count(session, auth)
    if caller == "connector":
        with pytest.raises(CostRestatementConflict) as refused:
            await update_item_from_connector(session, lot, {"cost_price": 40.0}, f"conn-{uuid.uuid4().hex}",
                                             company_id=auth["company_id"])
        await session.rollback()
        assert refused.value.detail["message_key"] == "inventory.err_restate_cost_used"
    else:
        record = {"entity_id": lot, "event_type": "item.patched", "source": "csv_import",
                  "data": {"cost_total": 130.0}, "idempotency_key": f"csv:item:{lot}:patch:{uuid.uuid4().hex}"}
        r = await client.post("/items/import/batch", headers=auth["headers"], json={"records": [record]})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["updated"] == 0 and any("cannot be carried" in e["message"] for e in body["errors"]), body
    after = await _state(session, auth, lot)
    assert (after.get("cost_total"), after.get("cost_price")) == (before.get("cost_total"), before.get("cost_price"))
    assert await _count(session, auth) == events


# -- Zero-quantity unit cost: the API keeps it waiting, the CSV door refuses it ---

async def _set_unit_cost_at_zero(client, auth, item_id: str, path: str) -> None:
    if path == "price":
        r = await client.post(f"/items/{item_id}/price", headers=auth["headers"],
                              json={"price_type": "cost_price", "new_price": 12.5})
    elif path == "patch":
        r = await client.patch(f"/items/{item_id}", headers=auth["headers"],
                               json={"fields_changed": {"cost_price": {"old": None, "new": 12.5}}})
    else:
        record = {"entity_id": item_id, "event_type": "item.patched", "source": "csv_import",
                  "data": {"name": "Lot", "cost_price": 12.5},
                  "idempotency_key": f"csv:item:{item_id}:patch:{uuid.uuid4().hex}"}
        r = await client.post("/items/import/batch", headers=auth["headers"], json={"records": [record]})
        assert r.json()["updated"] == 1, r.json()
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_zero_quantity_unit_cost_typed_in_a_csv_is_refused(client, session, auth):
    # An owner's file is a door: a unit cost there needs units to apply to.
    item_id = await _item(client, auth, 40.0, qty=0)
    before = await _state(session, auth, item_id)
    record = {"entity_id": item_id, "event_type": "item.patched", "source": "csv_import",
              "data": {"name": "Lot", "cost_price": 12.5},
              "idempotency_key": f"csv:item:{item_id}:patch:{uuid.uuid4().hex}"}
    r = await client.post("/items/import/batch", headers=auth["headers"], json={"records": [record]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["updated"] == 0, body
    assert [e["params"]["refusal"]["message_key"] for e in body["errors"]] == \
        ["inventory.cost_unit_needs_quantity"], body
    after = await _state(session, auth, item_id)
    assert {k: after.get(k) for k in ("cost_price", "cost_total", "cost_base")} == \
        {k: before.get(k) for k in ("cost_price", "cost_total", "cost_base")}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["price", "patch"])
async def test_zero_quantity_unit_cost_survives_new_stock_and_sale(client, session, auth, path):
    # A lot that once had a cost basis, now empty: the new unit cost replaces it.
    item_id = await _item(client, auth, 40.0, qty=0)
    await _set_unit_cost_at_zero(client, auth, item_id, path)
    state = await _state(session, auth, item_id)
    assert state.get("cost_price") == 12.5
    assert state.get("cost_total") is None and state.get("cost_base") is None

    r = await client.post(f"/items/{item_id}/adjust", headers=auth["headers"], json={"new_qty": 4})
    assert r.status_code == 200, r.text
    item = (await client.get(f"/items/{item_id}", headers=auth["headers"])).json()
    assert item["cost_price"] == 12.5
    assert item["cost_total"] == 50.0

    doc_id = await _sell(client, session, auth, item_id)
    session.expire_all()
    fin = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": f"je:auto:{doc_id}:fin"})
    assert _cogs(fin.state) == 50.0


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["price", "patch", "csv"])
async def test_unit_cost_with_stock_sets_the_basis(client, session, auth, path):
    item_id = await _item(client, auth, None, qty=4)
    await _set_unit_cost_at_zero(client, auth, item_id, path)
    state = await _state(session, auth, item_id)
    assert state["cost_base"] == 50.0 and state["cost_total"] == 50.0
    assert "cost_price" not in state


@pytest.mark.asyncio
async def test_correction_follows_a_set_aside_lot_to_the_invoice_that_shipped_it(client, session, auth):
    item = await _item(client, auth, 100.0)
    with invoices_booking_one_lot_twice():
        waiting = await _invoice(client, session, auth, item)
        shipped = await _invoice(client, session, auth, item)
    assert await _doc_cogs(session, auth, waiting) == 100.0
    assert await _doc_cogs(session, auth, shipped) == 0.0  # the lot is already costed on waiting
    await _fulfil(client, shipped, auth, item)
    assert await _doc_cogs(session, auth, shipped) == 100.0
    assert await _doc_cogs(session, auth, waiting) == 0.0  # its cost moved with the goods
    assert (await _set_cost(client, auth, item, 120.0)).status_code == 200
    assert await _doc_cogs(session, auth, shipped) == 120.0
    assert await _doc_cogs(session, auth, waiting) == 0.0


@pytest.mark.parametrize("raised, lowered, values, whole, expected", [
    # Raised more than lowered: each return takes the share of the net correction it reaches, and
    # the returns of the lot in parts take back exactly what was raised and lowered.
    ("10", "4", ["3", "3"], False, [("5", "2"), ("5", "2")]),
    # Raised less than lowered (the net correction is a decrease): the same, the other way.
    ("2", "6", ["-2", "-2"], False, [("1", "3"), ("1", "3")]),
    # No correction booked: nothing comes back.
    ("0", "0", ["3"], True, [("0", "0")]),
    # Corrections that cancel out come back only when the lot goes back whole.
    ("5", "5", ["0"], False, [("0", "0")]),
    ("5", "5", ["0"], True, [("5", "5")]),
], ids=["raised-over-lowered", "raised-under-lowered", "zero", "equal-part", "equal-whole"])
def test_goods_sent_back_take_back_their_lots_cost_corrections_in_parts_that_add_up(raised, lowered, values, whole,
                                                                                  expected):
    from decimal import Decimal

    from celerp_inventory.services import restated_return

    done_value = done_gain = Decimal(0)
    got = []
    for value in values:
        back, loss = restated_return(Decimal(raised), Decimal(lowered), Decimal(value), done_value, done_gain, whole, "USD")
        got.append((back, loss))
        done_value, done_gain = done_value + back - loss, done_gain + back
    assert got == [(Decimal(b), Decimal(l)) for b, l in expected]
