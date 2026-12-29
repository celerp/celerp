# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Every way an older invoice's goods can come back, for every way its cost was booked and
every way its lots' inventory account was recorded.

An invoice issued before invoices kept their cost allocation booked its cost of goods sold
in one entry (at fulfilment, or later by the one-time backfill). Whatever recorded each
lot's account (before the sale, or after it by an upgrade), taking goods back, crediting
them, voiding, restoring or setting the invoice back to draft leaves each inventory account
holding the lots on it and cost of goods sold holding the lots still out, or is refused as
a share that cannot be worked out, changing nothing. The axes are read from the code: a new
recognition family or a new recorder of lot accounts with no case here fails at collection.
"""
from __future__ import annotations

import ast
import inspect

import pytest

from celerp.services import auto_je, cash_basis, lot_origin, withholding_correction
from gl_support import gl_totals
from test_cost_restatement import _state
from test_legacy_cogs_takeback import A_B, COGS, HALF_CENT, _play, normalized_by_upgrade, on_purchased, placed_elsewhere
from test_sold_cost_correction import cogs_backfill, fulfil, legacy_fulfil

pytestmark = pytest.mark.asyncio

LOTS = ("a", "b")

# The entries that book an older invoice's cost of goods sold, by recognition root.
SALES = {
    "cogs-backfill": [fulfil(*LOTS), cogs_backfill()],
    "fulfill": [legacy_fulfil(*LOTS)],
}
# Recognition families that are not an older invoice's booking of its cost.
NOT_LEGACY_BOOKING = {
    "fin": "an invoice that keeps its allocation",
    "bill": "a purchase",
    "cogs-adj": "a take-back or cost correction posted against a booking",
    withholding_correction.FIX: "a bill's withheld tax booked after an upgrade",
    cash_basis.MOVE: "cash-basis tax moved from pending to due",
    cash_basis.CUTOFF: "cash-basis tax left pending at a cut-off",
}
_FAMILIES = {*auto_je._RECOGNITION_FAMILIES, auto_je._FULFILLMENT_COGS.pattern.split("(")[0]}
if set(SALES) != _FAMILIES - set(NOT_LEGACY_BOOKING):
    raise AssertionError(f"recognition families {sorted(_FAMILIES)} need a sale case or a reason they book none")


def _recorders() -> set[str]:
    """The recorded_by label of every lot_origin._record call site."""
    labels = set()
    for node in ast.walk(ast.parse(inspect.getsource(lot_origin))):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_record":
            why = node.args[4]
            labels.add(why.value if isinstance(why, ast.Constant) else getattr(lot_origin, why.id))
    return labels


def recorded_by(why: str):
    """Each lot's account as the recorder ``why`` records it, before the sale: the lot's
    account recorded by lot_origin._record with that label, and nothing else."""
    async def step(client, session, auth, ctx):
        from test_posting_roles_lots import _forget_origin

        for n in LOTS:
            code = (await _state(session, auth, ctx[n]))["inventory_account_code"]
            await _forget_origin(session, auth, ctx[n])
            await lot_origin._record(session, auth["company_id"], ctx[n], code, why, None)
        await session.commit()
        session.expire_all()
    return step


# Per origin: steps before the sale, steps after it.
ORIGINS = {
    lot_origin.PLACED_BY: ([], [placed_elsewhere(*LOTS)]),
    "normalized": ([on_purchased(*LOTS)], [normalized_by_upgrade(*LOTS)]),
    "none": ([], []),
    "mixed": ([], [placed_elsewhere("a")]),
}
for _why in _recorders() - set(ORIGINS):
    ORIGINS[_why] = ([recorded_by(_why)], [])
if missing := {lot_origin.PLACED_BY, "normalized"} - _recorders():
    raise AssertionError(f"origin cases for recorders that no longer exist: {sorted(missing)}")

BACK = ("set-available", {"line_entity_ids": LOTS})
ACTIONS = {
    "take back one": [("set-available", {"line_entity_ids": ("b",)})],
    "credit note": [("credit-note", "b")],
    "void": [BACK, ("void", {})],
    "unvoid": [BACK, ("void", {}), ("unvoid", {})],
    "back to draft": [BACK, ("revert-to-draft", {})],
}


async def _act(client, session, auth, ctx, action: str, body):
    headers = auth["headers"]
    if action == "credit-note":
        lot = await _state(session, auth, ctx[body])
        r = await client.post("/docs", headers=headers, json={
            "doc_type": "credit_note", "original_doc_id": ctx["doc"], "ref_id": "CN-grid",
            "line_items": [{"sku": lot["sku"], "name": "Lot", "quantity": 1, "unit_price": 500.0}], "total": 500.0})
        if r.status_code != 200:
            return r
        cn = r.json()["id"]
        r = await client.post(f"/docs/{cn}/finalize", headers=headers)
        if r.status_code != 200:
            return r
        return await client.post(f"/docs/{cn}/receive-return", headers=headers,
                                 json={"items": [{"sku": lot["sku"], "quantity": 1}]})
    if "line_entity_ids" in body:
        body = {"line_entity_ids": [ctx[n] for n in body["line_entity_ids"]]}
    return await client.post(f"/docs/{ctx['doc']}/{action}", headers=headers, json=body)


# The lots' costs: whole amounts (a 300.00, b 100.00), and lots of 3 at 0.335 whose cost
# (1.005) ends in half a cent, booked as 1.01 each; with what they cost together.
COSTS = {"whole": (A_B, 400.0), "half_cent": (HALF_CENT, 2.02)}


async def _books(session, auth, total: float) -> tuple[dict, dict, float, float]:
    """Each inventory account's balance, the value of the goods on hand on each (a credit
    note's return comes back as a lot of its own), cost of goods sold, and the cost of the
    goods not on hand: the lots cost ``total`` and nothing else came in or went out."""
    from sqlalchemy import select

    from celerp.models.projections import Projection
    from celerp.services.lot_origin import held_value
    from celerp.services.money import round_money, to_stored_float

    session.expire_all()
    gl = await gl_totals(session, auth["company_id"])
    held: dict[str, float] = {}
    for row in (await session.execute(select(Projection).where(
            Projection.company_id == auth["company_id"], Projection.entity_type == "item"))).scalars():
        if (value := held_value(row)) is not None and value:
            code = row.state["inventory_account_code"]
            held[code] = to_stored_float(round_money(held.get(code, 0.0), "USD") + round_money(value, "USD"))
    inventory = {c: round(v, 2) for c, v in gl.items() if (c.startswith("113") or c in held) and round(v, 2)}
    return inventory, held, round(gl.get(COGS, 0.0), 2), round(total - sum(held.values()), 2)


# Histories that cannot happen, with why. An older fulfilment entry relieved the half-cent lots'
# raw cost rounded once (2.01 of the 2.02 they came in at), so a cent stays on their account with
# both lots sold: the upgrade does not normalize an account whose books differ from its goods
# (lot_origin), it places them, which the PLACED_BY origin covers.
UNREACHABLE = {("half_cent", "fulfill", "normalized"): "the upgrade places these lots, it does not normalize them"}
CELLS = [(c, r, o, a) for c in sorted(COSTS) for r in sorted(SALES) for o in sorted(ORIGINS) for a in sorted(ACTIONS)
         if (c, r, o) not in UNREACHABLE]


@pytest.mark.parametrize("costs,root,origin,action", CELLS, ids=["-".join(cell) for cell in CELLS])
async def test_older_invoice_goods_come_back_whole_or_are_refused(client, session, costs, root, origin, action):
    """Lots a and b on an older invoice, at whole costs or at costs ending in half a cent:
    whatever booked its cost and whatever recorded the lots' account, each action leaves the
    books matching the goods, or refuses as a share that cannot be worked out and changes
    nothing."""
    before, after = ORIGINS[origin]
    lots, total = COSTS[costs]
    auth, ctx, _gl = await _play(client, session, [
        *lots[:2], *before, lots[2], *SALES[root], *after])
    for step, body in ACTIONS[action]:
        prior = await gl_totals(session, auth["company_id"])
        r = await _act(client, session, auth, ctx, step, body)
        if r.status_code != 200:
            detail = r.json().get("detail")
            key = detail.get("message_key") if isinstance(detail, dict) else None
            assert key == "documents.cogs_share_unknown", (step, r.status_code, r.text)
            assert await gl_totals(session, auth["company_id"]) == prior
            return
    inventory, held, cogs, out = await _books(session, auth, total)
    assert inventory == held, (inventory, held)
    assert cogs == out, (cogs, out)
