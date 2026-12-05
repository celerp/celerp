# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Taking goods back on an invoice issued before invoices kept their cost allocation.

Such an invoice booked its cost of goods sold in one entry: at fulfilment, or later
by the one-time backfill. Goods it takes back return to stock carrying their cost, so
the invoice gives back that lot's share of the entry exactly once, and a lot sold
again elsewhere is costed once in total. When the share cannot be worked out from
what was posted, the take-back is refused and nothing changes.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from celerp.models.projections import Projection
from gl_support import gl_totals
from test_cost_restatement import _state
from test_sold_cost_correction import (
    _new_company, _set_backfill_marker, cogs_backfill, credit_note_return, doc_action, fulfil, invoice,
    legacy_fulfil, legacy_invoice, make, revert_lines,
)

pytestmark = pytest.mark.asyncio

COGS = "5100"


def _inventory(gl: dict[str, float]) -> float:
    return round(sum(v for code, v in gl.items() if code.startswith("1130")), 2)


async def _play(client, session, steps) -> tuple[dict, dict, dict[str, float]]:
    auth = await _new_company(session)
    ctx: dict = {}
    try:
        for step in steps:
            await step(client, session, auth, ctx)
    finally:
        await _set_backfill_marker(session)
    return auth, ctx, await gl_totals(session, auth["company_id"])


def set_available(*names: str, doc: str = "doc"):
    async def step(client, session, auth, ctx):
        r = await client.post(f"/docs/{ctx[doc]}/set-available", headers=auth["headers"],
                              json={"line_entity_ids": [ctx[n] for n in names]})
        assert r.status_code == 200, r.text
    return step


BACKFILLED = [make("a", 100.0), legacy_invoice("a"), fulfil("a"), cogs_backfill()]
FULFILMENT_BOOKED = [make("a", 100.0), legacy_invoice("a"), legacy_fulfil("a")]


@pytest.mark.parametrize("history", ["backfilled", "fulfilment_booked"])
async def test_goods_taken_back_and_sold_again_are_costed_once(client, session, history):
    start = BACKFILLED if history == "backfilled" else FULFILMENT_BOOKED
    auth, ctx, gl = await _play(client, session, [
        *start, revert_lines("a"), invoice("a", doc="B"), fulfil("a", doc="B")])
    assert gl[COGS] == 100.0
    assert COGS not in await gl_totals(session, auth["company_id"], entry_id_part=f":{ctx['doc']}:")
    assert _inventory(gl) == 0.0


@pytest.mark.parametrize("history", ["backfilled", "fulfilment_booked"])
async def test_set_as_available_gives_the_cost_back(client, session, history):
    start = BACKFILLED if history == "backfilled" else FULFILMENT_BOOKED
    _, _, gl = await _play(client, session, [*start, set_available("a")])
    assert gl.get(COGS) is None
    assert _inventory(gl) == 100.0


@pytest.mark.parametrize("history", ["backfilled", "fulfilment_booked"])
async def test_goods_taken_back_and_shipped_again_on_the_same_invoice(client, session, history):
    start = BACKFILLED if history == "backfilled" else FULFILMENT_BOOKED
    _, _, gl = await _play(client, session, [*start, revert_lines("a"), fulfil("a")])
    assert gl[COGS] == 100.0
    assert _inventory(gl) == 0.0


async def test_void_after_the_take_back_leaves_one_sale(client, session):
    auth, ctx, gl = await _play(client, session, [
        *BACKFILLED, revert_lines("a"), invoice("a", doc="B"), fulfil("a", doc="B"), doc_action("void")])
    assert gl[COGS] == 100.0
    await doc_action("unvoid")(client, session, auth, ctx)
    assert (await gl_totals(session, auth["company_id"]))[COGS] == 100.0


async def test_modern_invoice_control(client, session):
    _, _, gl = await _play(client, session, [
        make("a", 100.0), invoice("a"), fulfil("a"), revert_lines("a"), invoice("a", doc="B"), fulfil("a", doc="B")])
    assert gl[COGS] == 100.0
    assert _inventory(gl) == 0.0


def unrecorded_cost(name: str, cost_total: float):
    """The lot's cost changed by a release that recorded no event for it."""
    async def step(client, session, auth, ctx):
        row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": ctx[name]})
        row.state = {**row.state, "cost_total": cost_total}
        await session.commit()
    return step


async def test_share_that_cannot_be_worked_out_refuses_and_changes_nothing(client, session):
    """The backfill booked the lot at a cost a release changed without recording it, so no
    replay of the lot's events reproduces what the backfill holds."""
    auth, ctx, before = await _play(client, session, [*BACKFILLED[:-1], unrecorded_cost("a", 130.0), BACKFILLED[-1]])
    r = await client.post(f"/docs/{ctx['doc']}/revert-lines", headers=auth["headers"],
                          json={"line_entity_ids": [ctx["a"]]})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["message_key"] == "documents.cogs_share_unknown"
    # The request's own session ends uncommitted; the test client shares this one.
    await session.rollback()
    lot = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_id == ctx["a"]))).scalars().one()
    assert (lot.state["status"], lot.state.get("status_doc_id")) == ("sold", ctx["doc"])
    assert await gl_totals(session, auth["company_id"]) == before


# -- CI-e: cost of sales reverses only through goods received back (decision P0-E) -----------

def credit_note_only(name: str, doc: str = "doc"):
    """A credit note for one unit of ``name`` at 500.00, issued, no goods received back."""
    async def step(client, session, auth, ctx):
        lot = await _state(session, auth, ctx[name])
        r = await client.post("/docs", headers=auth["headers"], json={
            "doc_type": "credit_note", "original_doc_id": ctx[doc], "ref_id": f"CN-{uuid.uuid4().hex[:6]}",
            "line_items": [{"sku": lot["sku"], "name": "Lot", "quantity": 1, "unit_price": 500.0}],
            "total": 500.0})
        assert r.status_code == 200, r.text
        ctx["cn"] = r.json()["id"]
        r = await client.post(f"/docs/{ctx['cn']}/finalize", headers=auth["headers"])
        assert r.status_code == 200, r.text
    return step


def _books(gl: dict[str, float]) -> tuple[float, float]:
    return round(gl.get(COGS, 0.0), 2), _inventory(gl)


UNSHIPPED = {
    "modern": [make("a", 200.0, qty=2), invoice("a")],
    "backfilled": [make("a", 200.0, qty=2), legacy_invoice("a"), cogs_backfill()],
}


@pytest.mark.parametrize("history", sorted(UNSHIPPED))
async def test_a_unit_credited_before_shipping_is_not_costed_as_sold(client, session, history):
    """Lot a of 2 units costing 200.00, invoiced 2 and not shipped, its cost booked by the
    finalize or by the one-time backfill. A credit note credits 1 unit before anything
    ships, then the other unit ships. The credited unit never left: cost of sales 100.00
    and stock 100.00 in either history."""
    _, _, gl = await _play(client, session, [*UNSHIPPED[history], credit_note_only("a"), fulfil("a")])
    assert _books(gl) == (100.0, 100.0), gl


@pytest.mark.parametrize("history", sorted(UNSHIPPED))
async def test_a_credit_before_shipping_and_nothing_shipped_yet(client, session, history):
    """Neighbour: the same credit with nothing shipped yet; both histories agree."""
    out = {}
    for h, start in UNSHIPPED.items():
        _, _, gl = await _play(client, session, [*start, credit_note_only("a")])
        out[h] = _books(gl)
    assert out[history] == out["modern"], out


SHIPPED = {
    "modern": [make("a", 100.0), make("b", 60.0), invoice("a", "b"), fulfil("a", "b")],
    "backfilled": [make("a", 100.0), make("b", 60.0), legacy_invoice("a", "b"), fulfil("a", "b"), cogs_backfill()],
    "fulfilment_booked": [make("a", 100.0), make("b", 60.0), legacy_invoice("a", "b"), legacy_fulfil("a", "b")],
}


@pytest.mark.parametrize("ending", ["revert_b", "revert_b_reship"])
@pytest.mark.parametrize("history", sorted(SHIPPED))
async def test_a_price_only_credit_on_shipped_goods_keeps_their_cost(client, session, history, ending):
    """Neighbour (P0-E): lots a (100.00) and b (60.00) shipped. A credit note credits a with
    no goods back, then b is taken back (and shipped again). a never came back, so its
    cost stays sold: cost of sales 100.00 (160.00 after re-shipping b)."""
    tail = [revert_lines("b")] + ([fulfil("b")] if ending == "revert_b_reship" else [])
    _, _, gl = await _play(client, session, [*SHIPPED[history], credit_note_only("a"), *tail])
    assert _books(gl) == ((100.0, 60.0) if ending == "revert_b" else (160.0, 0.0)), gl


@pytest.mark.parametrize("history", sorted(SHIPPED))
async def test_shipped_goods_received_back_reverse_their_cost(client, session, history):
    """Neighbour (P0-E): a is received back on the credit note, then b is taken back.
    Only the received unit and b leave cost of sales: 0.00, stock 160.00."""
    _, _, gl = await _play(client, session, [*SHIPPED[history], credit_note_return("a"), revert_lines("b")])
    assert _books(gl) == (0.0, 160.0), gl


# -- Older-stock placement moved the sold goods onto another inventory account (#442) ------

def placed_elsewhere(*names: str):
    """The lots as a release before lots recorded their account left them, then placed
    automatically: the account their sale relieved stops serving its role, a new account
    takes it over, and the older-stock placement records the lots on the new one."""
    async def step(client, session, auth, ctx):
        from sqlalchemy import delete

        from celerp.models.ledger import LedgerEntry
        from celerp.services.lot_origin import RECORDED, place_older_stock
        from test_posting_roles_lots import _new_inventory_account, _remap

        cid, ids = auth["company_id"], [ctx[n] for n in names]
        rows = (await session.execute(select(Projection).where(
            Projection.company_id == cid, Projection.entity_id.in_(ids))
            .execution_options(populate_existing=True))).scalars().all()
        ctx["relieved"] = {r.state["inventory_account_code"] for r in rows}.pop()
        for row in rows:
            row.state = {k: v for k, v in row.state.items() if k != "inventory_account_code"}
        await session.execute(delete(LedgerEntry).where(
            LedgerEntry.company_id == cid, LedgerEntry.entity_id.in_(ids), LedgerEntry.event_type == RECORDED))
        await session.commit()
        role = "inventory_opening" if ctx["relieved"] == "1130-OB" else "inventory_purchased"
        await _remap(session, auth, await _new_inventory_account(client, auth, "1139"), role)
        assert await place_older_stock(session, cid)
        await session.commit()
        session.expire_all()
        (ctx["placed"],) = {(await _state(session, auth, i))["inventory_account_code"] for i in ids}
        assert ctx["placed"] != ctx["relieved"]
    return step


PLACED_SALE = [make("a", 300.0), make("b", 100.0), legacy_invoice("a", "b"), legacy_fulfil("a", "b"),
               placed_elsewhere("a", "b")]
PLACED_BACKFILLED = [make("a", 300.0), make("b", 100.0), legacy_invoice("a", "b"), fulfil("a", "b"), cogs_backfill(),
                     placed_elsewhere("a", "b")]


@pytest.mark.parametrize("sale", [PLACED_SALE, PLACED_BACKFILLED], ids=["fulfilment_booked", "backfilled"])
@pytest.mark.parametrize("taken_back, cogs", [(("a", "b"), 0.0), (("b",), 300.0)])
async def test_goods_placed_on_another_account_since_their_sale_can_be_taken_back(
        client, session, sale, taken_back, cogs):
    """Lots a (300.00) and b (100.00) shipped on an older invoice whose cost of sales (booked at
    fulfilment, or by the one-time backfill) relieved account A; the placement then recorded
    both on account B. Taking goods back gives back only their share of the cost, onto B,
    where they now sit; A keeps what the sale relieved, so each inventory account holds the
    goods recorded on it."""
    auth, ctx, gl = await _play(client, session, [*sale, set_available(*taken_back)])
    returned = 400.0 - cogs
    assert round(gl.get(COGS, 0.0), 2) == cogs, gl
    assert gl.get(ctx["placed"], 0.0) == returned, gl
    assert gl.get(ctx["relieved"], 0.0) == 0.0, gl
    # Running the true-up again changes nothing.
    from celerp.services import auto_je
    await auto_je.reconcile_doc_cogs(session, company_id=auth["company_id"], user_id=auth["user_id"],
                                     doc_id=ctx["doc"], cycle_tag="again", ts=None, trigger="test")
    await session.commit()
    assert await gl_totals(session, auth["company_id"]) == gl


HALF_CENT = [make("a", None, qty=3, cost_price=0.335), make("b", None, qty=3, cost_price=0.335),
             legacy_invoice("a", "b")]


# The fulfilment entry relieved the two lots' raw cost summed and rounded once (2.010 -> 2.01), the
# backfill each line as money (1.01 + 1.01): the cent the fulfilment entry left on the relieved
# account stays there as posted, and the take-back moves only a's booked cost.
@pytest.mark.parametrize("booking,relieved,cogs", [([legacy_fulfil("a", "b")], 0.01, 1.00),
                                                   ([fulfil("a", "b"), cogs_backfill()], 0.0, 1.01)],
                         ids=["fulfilment_booked", "backfilled"])
async def test_half_cent_lot_costs_placed_on_another_account_come_back_to_the_cent(client, session, booking,
                                                                                    relieved, cogs):
    """Lots a and b of 3 at 0.335 (1.005 each, 1.01 as money) shipped on an older invoice; a is
    then placed on a new account and b stays on the relieved one. Taking a back is accepted and
    returns 1.01 onto the new account; the relieved account holds only what its entry left (b is
    still out) and cost of sales keeps the rest of the relief."""
    auth, ctx, gl = await _play(client, session, [*HALF_CENT, *booking, placed_elsewhere("a"), set_available("a")])
    assert round(gl.get(ctx["placed"], 0.0), 2) == 1.01, gl
    assert round(gl.get(ctx["relieved"], 0.0), 2) == relieved, gl
    assert round(gl.get(COGS, 0.0), 2) == cogs, gl
    from celerp.services import auto_je
    await auto_je.reconcile_doc_cogs(session, company_id=auth["company_id"], user_id=auth["user_id"],
                                     doc_id=ctx["doc"], cycle_tag="again", ts=None, trigger="test")
    await session.commit()
    assert await gl_totals(session, auth["company_id"]) == gl


async def test_a_sold_lot_repriced_since_its_sale_is_taken_back_at_what_the_books_hold(client, session):
    """Lot a sold on an older invoice at 100.00, then corrected to 130.00 while sold (the
    correction books its own 30.00): taken back, it gives back the 130.00 its sale and the
    correction booked, so cost of sales ends at nothing and the stock holds the lot."""
    auth, ctx, gl = await _play(client, session, [*FULFILMENT_BOOKED, repriced("a", 130.0), revert_lines("a")])
    assert (round(gl.get(COGS, 0.0), 2), _inventory(gl)) == (0.0, 130.0), gl


def demo_lots(*names: str):
    """The gemstones demo company, seeded as a new company is, and ``names`` its first
    demo lots on hand at distinct costs."""
    async def step(client, session, auth, ctx):
        from celerp.services.demo import seed_demo_items

        await seed_demo_items(session, auth["company_id"], auth["user_id"], vertical="gemstones")
        await session.commit()
        rows = (await session.execute(select(Projection).where(
            Projection.company_id == auth["company_id"], Projection.entity_type == "item"))).scalars().all()
        costs: dict[float, str] = {}
        for row in sorted(rows, key=lambda r: r.entity_id):
            cost = float(row.state.get("cost_total") or 0)
            if row.state.get("status") == "available" and cost and row.state.get("inventory_account_code"):
                costs.setdefault(cost, row.entity_id)
        for name, item_id in zip(names, costs.values()):
            ctx[name] = item_id
        assert all(n in ctx for n in names)
    return step


async def test_demo_company_placed_goods_taken_back_keep_each_inventory_account_whole(client, session):
    """On the demo company: two demo lots shipped on an older invoice, placed onto another
    account since, one taken back. Every inventory account then holds exactly the goods
    on hand that record it, and cost of sales keeps the lot still sold."""
    from test_posting_roles_lot_origin import _books_match_lots

    auth, ctx, gl = await _play(client, session, [
        demo_lots("a", "b"), legacy_invoice("a", "b"), legacy_fulfil("a", "b"), placed_elsewhere("a", "b"),
        set_available("b")])
    still_sold = (await _state(session, auth, ctx["a"]))["cost_total"]
    assert round(gl.get(COGS, 0.0), 2) == round(float(still_sold), 2), gl
    await _books_match_lots(session, auth, ctx["relieved"], ctx["placed"], "1130-P", "1130-OB")


@pytest.mark.parametrize("ending, restore, held, cogs", [
    ("void", "unvoid", 400.0, 0.0), ("revert-to-draft", "finalize", 0.0, 400.0)])
async def test_placed_goods_keep_their_account_through_void_and_draft(
        client, session, ending, restore, held, cogs):
    """The placed sale above, its goods taken back, is voided or set back to draft: the
    goods sit in stock on the account the placement recorded, and that account keeps
    their value, not the one the sale relieved. Restored, the invoice books as before
    the void (its goods back in stock), or, issued again, recognizes the goods' cost at
    issue from the account they sit on, as any invoice does."""
    from test_posting_roles_lot_origin import _books_match_lots

    auth, ctx, _gl = await _play(client, session, [*PLACED_SALE, set_available("a", "b")])
    await doc_action(ending)(client, session, auth, ctx)
    books = await _books_match_lots(session, auth, ctx["relieved"], ctx["placed"])
    assert books == {ctx["relieved"]: 0.0, ctx["placed"]: 400.0}
    await doc_action(restore)(client, session, auth, ctx)
    gl = await gl_totals(session, auth["company_id"])
    assert (gl.get(ctx["relieved"], 0.0), gl.get(ctx["placed"], 0.0), round(gl.get(COGS, 0.0), 2)) == (0.0, held, cogs)


@pytest.mark.parametrize("ending, held, cogs", [
    (("void",), 400.0, 0.0), (("revert-to-draft",), 400.0, 0.0), (("void", "unvoid"), 0.0, 400.0)])
async def test_placed_goods_issued_again_can_still_be_voided_or_set_back_to_draft(
        client, session, ending, held, cogs):
    """The placed sale above, its goods taken back, set back to draft and issued again,
    recognizes the goods' cost at issue. Voided or set back to draft once more, the goods
    sit in stock on the account the placement recorded, holding their value; restored
    after the void, it recognizes their cost at issue again. The account the first sale
    relieved stays at nothing throughout."""
    auth, ctx, _gl = await _play(client, session, [*PLACED_SALE, set_available("a", "b")])
    for step in ("revert-to-draft", "finalize", *ending):
        await doc_action(step)(client, session, auth, ctx)
    gl = await gl_totals(session, auth["company_id"])
    assert (gl.get(ctx["relieved"], 0.0), gl.get(ctx["placed"], 0.0), round(gl.get(COGS, 0.0), 2)) == (0.0, held, cogs)


# -- What the sale booked is history: later moves and cost edits never re-settle it (#442) --

def moved(*names: str, code: str = "1138"):
    """The lots moved, as the user does, onto another inventory account."""
    async def step(client, session, auth, ctx):
        from test_posting_roles_lots import _new_inventory_account

        ctx["moved"] = await _new_inventory_account(client, auth, code)
        r = await client.post("/accounting/older-stock/move", headers=auth["headers"], json={
            "item_ids": [ctx[n] for n in names], "code": code, "key": uuid.uuid4().hex})
        assert r.status_code == 200, r.text
    return step


def repriced(name: str, cost_total: float):
    async def step(client, session, auth, ctx):
        r = await client.patch(f"/items/{ctx[name]}", headers=auth["headers"],
                               json={"fields_changed": {"cost_total": {"old": None, "new": cost_total}}})
        assert r.status_code == 200, r.text
    return step


@pytest.mark.parametrize("when, ending", [
    *[("before_ending", e) for e in [("void",), ("void", "unvoid"), ("revert-to-draft",),
                                     ("revert-to-draft", "finalize"), ("void", "unvoid", "void")]],
    # Issued again, the invoice holds the goods, so they are moved only once it lets them go.
    *[("after_ending", e) for e in [("void",), ("revert-to-draft",), ("void", "unvoid", "void"),
                                    ("revert-to-draft", "finalize", "void")]]])
async def test_placed_goods_moved_to_another_account_are_settled_once(client, session, ending, when):
    """The placed sale above, its goods taken back onto the placed account B, then moved by
    the user onto C, before or after the invoice is voided, restored, set back to draft or
    issued again. The settlement anchors to what the sale and the placement booked, so the
    move is never settled a second time: A and B end at nothing, C holds the goods on hand,
    and cost of sales holds only goods the invoice still recognizes."""
    actions = [doc_action(a) for a in ending]
    steps = [*PLACED_SALE, set_available("a", "b")]
    steps += [moved("a", "b"), *actions] if when == "before_ending" else [*actions, moved("a", "b")]
    auth, ctx, gl = await _play(client, session, steps)
    if when == "after_ending":
        # Anything that triggers the true-up again leaves the books as they are.
        from celerp.services import auto_je
        await auto_je.reconcile_doc_cogs(session, company_id=auth["company_id"], user_id=auth["user_id"],
                                         doc_id=ctx["doc"], cycle_tag="again", ts=None, trigger="test")
        await session.commit()
        gl = await gl_totals(session, auth["company_id"])
    cogs = round(gl.get(COGS, 0.0), 2)
    assert (gl.get(ctx["relieved"], 0.0), gl.get(ctx["placed"], 0.0)) == (0.0, 0.0), gl
    assert round(gl.get(ctx["moved"], 0.0) + cogs, 2) == 400.0, gl


@pytest.mark.parametrize("ending", [("void",), ("void", "unvoid"), ("revert-to-draft", "finalize")])
async def test_goods_repriced_after_the_take_back_settle_at_the_cost_the_sale_booked(client, session, ending):
    """The placed sale, its goods taken back, then b repriced from 100.00 to 150.00 while
    in stock: the cost edit revalues b on B by itself. Voided, restored or issued again,
    the invoice settles b at the 100.00 its sale booked, so A stays at nothing and B holds
    exactly the goods on hand at their new cost."""
    from test_posting_roles_lot_origin import _books_match_lots

    auth, ctx, gl = await _play(client, session, [
        *PLACED_SALE, set_available("a", "b"), repriced("b", 150.0), *[doc_action(a) for a in ending]])
    assert gl.get(ctx["relieved"], 0.0) == 0.0, gl
    if ending == ("void",):
        await _books_match_lots(session, auth, ctx["relieved"], ctx["placed"])
    assert round(gl.get(ctx["placed"], 0.0) + gl.get(COGS, 0.0), 2) == 450.0, gl


def _accounts(gl: dict[str, float]) -> dict[str, float]:
    """Every balance a test asserts, account by account: cost of sales and each inventory account."""
    return {code: round(v, 2) for code, v in gl.items() if (code == COGS or code.startswith("113")) and round(v, 2)}


A_B = [make("a", 300.0), make("b", 100.0), legacy_invoice("a", "b")]


@pytest.mark.parametrize("sale, after, cogs", [
    # The owner's sequence: sold 300/100, a taken back, a repriced to 350 in stock, b (still
    # sold) corrected to 110, then b taken back too.
    ([legacy_fulfil("a", "b")], [revert_lines("b")], 0.0),
    # b taken back before the invoice is voided, restored, or set back to draft and issued again.
    ([legacy_fulfil("a", "b")], [revert_lines("b"), doc_action("void")], 0.0),
    ([legacy_fulfil("a", "b")], [revert_lines("b"), doc_action("void"), doc_action("unvoid")], 0.0),
    ([legacy_fulfil("a", "b")], [revert_lines("b"), doc_action("revert-to-draft"), doc_action("finalize"),
                                 doc_action("void")], 0.0),
    # Two fulfilments, each booking its own lot.
    ([legacy_fulfil("a"), legacy_fulfil("b", cycle=1)], [revert_lines("b")], 0.0),
], ids=["revert-b", "void", "void-unvoid", "draft-finalize-void", "two-fulfilments"])
async def test_a_lot_repriced_in_stock_does_not_change_what_a_sold_lots_correction_booked(
        client, session, sale, after, cogs):
    """Each lot's cost as the sale booked it comes from that lot's own recognition and its own
    corrections, never from the lots' state at the latest correction: a's 350 in stock is not
    what the sale booked for a. The take-back is accepted and every account ends exact: cost
    of sales gives back 300 + 110 and inventory holds a at 350 and b at 110."""
    auth, ctx, gl = await _play(client, session, [
        *A_B, *sale, revert_lines("a"), repriced("a", 350.0), repriced("b", 110.0), *after])
    inventory = {c: v for c, v in _accounts(gl).items() if c != COGS}
    assert round(gl.get(COGS, 0.0), 2) == cogs, gl
    assert list(inventory.values()) == [round(460.0 - cogs, 2)], gl


async def test_a_lot_moved_to_another_account_in_stock_does_not_change_what_the_sale_booked(client, session):
    """The placed sale above: a taken back and moved by the user onto C, b corrected while
    sold, then b taken back. The sale booked a on the account it left, so the move is not read
    into it: cost of sales and the relieved account end at nothing, C holds a, the placed
    account holds b at its corrected cost."""
    auth, ctx, gl = await _play(client, session, [
        *PLACED_SALE, revert_lines("a"), moved("a"), repriced("b", 110.0), revert_lines("b")])
    accounts = _accounts(gl)
    assert accounts.pop(ctx["moved"]) == 300.0, gl
    assert accounts == {ctx["placed"]: 110.0}, gl


async def test_a_partial_return_and_a_correction_book_each_lot_once(client, session):
    """a (2 units at 300) sold with b; one unit of a returned by credit note, b corrected while
    sold, then b taken back: cost of sales holds the unit of a still sold, at the 150 the sale
    booked."""
    auth, ctx, gl = await _play(client, session, [
        make("a", 300.0, qty=2), make("b", 100.0), legacy_invoice("a", "b"), legacy_fulfil("a", "b"),
        credit_note_return("a"), repriced("b", 110.0), revert_lines("b")])
    assert round(gl.get(COGS, 0.0), 2) == 150.0, gl


@pytest.mark.parametrize("sale", [[fulfil("a", "b"), cogs_backfill()], [legacy_fulfil("a", "b")]],
                         ids=["backfilled", "fulfilment_booked"])
async def test_both_legacy_families_take_back_a_lot_at_its_booked_cost_after_another_is_repriced(
        client, session, sale):
    """One lifecycle over both ways an older invoice booked its cost of sales (the one-time
    backfill and fulfilment): sold a at 300 and b at 100, a taken back, a repriced to 350 in
    stock, then b taken back. The sale's allocation is read at the cost each lot was booked at,
    so a's later 350 does not refuse b's return: cost of sales ends at nothing and inventory
    holds a at 350 and b at 100."""
    auth, ctx, gl = await _play(client, session, [
        *A_B, *sale, revert_lines("a"), repriced("a", 350.0), revert_lines("b")])
    assert round(gl.get(COGS, 0.0), 2) == 0.0, gl
    assert _inventory(gl) == 450.0, gl


async def test_every_cogs_reconstruction_reads_the_lots_as_booked():
    """compute_doc_cogs costs goods as they stand now, which is right only when an entry is
    being booked (an invoice issued, the one-time backfill and the check before it). Every
    other call rebuilds what an earlier entry booked and must read the lots as that entry
    booked them (``booked=``, from _states_when_booked); a new branch that rebuilds from the
    lots now fails here."""
    import ast
    import inspect
    from celerp.services import auto_je, cogs_backfill
    booking = {"create_for_doc_finalized", "run_cogs_backfill", "legacy_cogs_refusal"}
    calls = []
    for module in (auto_je, cogs_backfill):
        for fn in ast.walk(ast.parse(inspect.getsource(module))):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name != "compute_doc_cogs":
                for call in ast.walk(fn):
                    if isinstance(call, ast.Call) and getattr(call.func, "id", None) == "compute_doc_cogs":
                        calls.append((fn.name, any(k.arg == "booked" for k in call.keywords)))
    assert ("_legacy_cogs_truth", True) in calls, calls
    assert [c for c in calls if c[0] not in booking and not c[1]] == [], calls


def on_purchased(*names: str):
    """The lots valued on purchased inventory, where an older release relieved every sale."""
    async def step(client, session, auth, ctx):
        for n in names:
            row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": ctx[n]},
                                    populate_existing=True)
            row.state = {**row.state, "inventory_account_code": "1130-P"}
        await session.commit()
    return step


def normalized_by_upgrade(*names: str):
    """The company as a release that stored no lot account left it, then upgraded: its
    start normalizes the older stock, recording each lot's account (recorded_by
    "normalized", no placement) after the sale was booked."""
    async def step(client, session, auth, ctx):
        from celerp.models.ledger import LedgerEntry
        from celerp.services.lot_origin import RECORDED
        from test_posting_roles_lots import _forget_origin
        from test_posting_roles_older_stock import _older_release
        from test_posting_roles_rollout import _startup

        for n in names:
            await _forget_origin(session, auth, ctx[n])
        await _older_release(session, auth)
        await _startup(session)
        recorded = (await session.execute(select(LedgerEntry.metadata_).where(
            LedgerEntry.company_id == auth["company_id"], LedgerEntry.event_type == RECORDED,
            LedgerEntry.entity_id.in_([ctx[n] for n in names])))).scalars().all()
        assert [m.get("recorded_by") for m in recorded] == ["normalized"] * len(names), recorded
    return step


@pytest.mark.parametrize("sale", [[fulfil("a", "b"), cogs_backfill()], [legacy_fulfil("a", "b")]],
                         ids=["backfilled", "fulfilment_booked"])
@pytest.mark.parametrize("taken_back, cogs", [(("a",), 100.0), (("a", "b"), 0.0)])
async def test_goods_on_an_upgraded_older_invoice_settle_on_the_account_the_upgrade_recorded(
        client, session, sale, taken_back, cogs):
    """Lots a (300.00) and b (100.00) shipped on an invoice whose cost of sales was booked (at
    fulfilment, or by the one-time backfill) on a release that stored no lot account; the
    upgrade then recorded both on purchased inventory. Taking goods back returns their cost
    there, and running it again changes nothing."""
    auth, ctx, gl = await _play(client, session, [
        *A_B, on_purchased("a", "b"), *sale, normalized_by_upgrade("a", "b"),
        set_available(*taken_back)])
    assert round(gl.get(COGS, 0.0), 2) == cogs, gl
    assert gl.get("1130-P", 0.0) == 400.0 - cogs, gl
    from celerp.services import auto_je
    await auto_je.reconcile_doc_cogs(session, company_id=auth["company_id"], user_id=auth["user_id"],
                                     doc_id=ctx["doc"], cycle_tag="again", ts=None, trigger="test")
    await session.commit()
    assert await gl_totals(session, auth["company_id"]) == gl
