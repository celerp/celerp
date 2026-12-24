# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Correcting the cost of a lot after it was sold or merged.

The books after a late correction must equal the books of the same history with
the correction made just before the lot first left (sold, merged): every
account's total, with the opening inventory reconciled in both and the source of
the lot's value change (opening equity, stock gains or shrinkage) taken as one. Each test builds
both histories in two companies and compares them; where the second history
cannot be reproduced exactly, the correction is refused and nothing changes.
"""
from __future__ import annotations

from celerp.accounting_roles import period_locked_refusal

import contextlib
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text

from celerp.accounting_roles import INVENTORY_VALUE_ROLES, SEEDED_TARGETS, AccountRole as R
from celerp.events.engine import emit_event
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from celerp.services import auto_je
from test_cost_restatement import (
    _cogs_adjustments, _doc_cogs, _fulfil, _invoice, _item, _merge, _set_cost, _state, sold_by_hand,
)
from ui.i18n import date_text, refusal_text, t
from stock_books import assert_settled, book_older_opening
from test_consignment_in_sale import _consign
from test_landed_cost_merge_lineage import _like, _transform
from test_landed_cost_pools import _po_into
from test_landed_cost_removals import _writeoff
from test_posting_roles_older_stock import _without_accounting
from test_quantity_cost_invariant import _audit_count, _located_item
from test_receipt_accounting import _doc, _finalize, _receive, _return
from test_helpers import TZ, company_auth, invoices_booking_one_lot_twice

# The accounts a finalize entry posts cost of goods sold to on a seeded chart.
_COGS_ACCOUNTS = {SEEDED_TARGETS[R.COGS], *(SEEDED_TARGETS[r] for r in INVENTORY_VALUE_ROLES)}

EDIT = "edit"   # where the late correction falls in a history


async def _new_company(session) -> dict:
    return await company_auth(session, uuid.uuid4(), uuid.uuid4())


# Where a lot's value change comes from: opening equity when the lot is costed while
# on hand (its opening inventory), stock gains or shrinkage when a sold lot is
# corrected. The histories compared differ only in which of these sources it is.
_VALUE_SOURCES = {SEEDED_TARGETS[r] for r in (R.RETAINED_EARNINGS, R.STOCK_GAIN, R.STOCK_SHRINKAGE)}


async def _trial_balance(session, auth) -> dict[str, float]:
    """Every account's posted total (debit positive), opening inventory reconciled, with
    the sources of a lot's value change pooled as one."""
    await book_older_opening(session, auth["company_id"], auth["user_id"])
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
    ))).scalars().all()
    totals: dict[str, float] = {}
    for row in rows:
        if (row.state or {}).get("status") != "posted":
            continue
        for e in row.state.get("entries", []):
            account = "value sources" if e["account"] in _VALUE_SOURCES else e["account"]
            totals[account] = totals.get(account, 0.0) + float(e.get("debit") or 0) - float(e.get("credit") or 0)
    return {acct: round(v, 2) for acct, v in sorted(totals.items()) if round(v, 2)}


@dataclass(frozen=True)
class Typed:
    """A cost typed into the cost editor: the field it went into (cost_price: per unit) and
    the scope the person chose (None: the editor's default)."""
    value: object
    field: str = "cost_total"
    scope: str | None = None


async def _correct(client, auth, item_id: str, new_cost, key: str | None = None):
    typed = new_cost if isinstance(new_cost, Typed) else Typed(new_cost)
    return await _set_cost(client, auth, item_id, typed.value, key=key, scope=typed.scope, field=typed.field)


async def _run(client, session, auth, steps, lot: str, new_cost, at: int) -> tuple[dict, object]:
    """Play the history with the correction inserted before step `at`."""
    ctx: dict = {}
    response = None
    for i, step in enumerate([*steps[:at], EDIT, *steps[at:]]):
        if step == EDIT:
            response = await _correct(client, auth, ctx[lot], new_cost)
        else:
            await step(client, session, auth, ctx)
    return ctx, response


async def _oracle(client, session, steps, lot: str, new_cost, *, before: int, late: int | None = None,
                  early_cost=None, raw: tuple[str, ...] = ()):
    """The correction made late (before step `late`, default after everything) books
    the same totals as the correction made before step `before`. ``early_cost`` is what
    the early correction types when the lot then held more than it does late (the same
    cost per unit over the whole lot). ``raw`` names accounts whose own totals must match
    too (the trial balance pools the value sources). Returns the late world's (auth, ctx, response)."""
    late = len(steps) if late is None else late
    early_auth, late_auth = await _new_company(session), await _new_company(session)
    early_cost = new_cost if early_cost is None else early_cost
    _, early = await _run(client, session, early_auth, steps, lot, early_cost, before)
    assert early.status_code == 200, early.text
    ctx, response = await _run(client, session, late_auth, steps, lot, new_cost, late)
    assert response.status_code == 200, response.text
    assert await _trial_balance(session, late_auth) == await _trial_balance(session, early_auth)
    for account in raw:
        assert await _raw(session, late_auth, account) == await _raw(session, early_auth, account), account
    return late_auth, ctx, response


async def _raw(session, auth, account: str) -> float:
    """One account's posted total (debit positive)."""
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
    ))).scalars().all()
    return round(sum(float(e.get("debit") or 0) - float(e.get("credit") or 0)
                     for row in rows if (row.state or {}).get("status") == "posted"
                     for e in row.state.get("entries", []) if e["account"] == account), 2)


# -- History steps ---------------------------------------------------------

def make(name: str, cost, qty: float = 1, **extra):
    async def step(client, session, auth, ctx):
        if extra:
            data = {"sku": f"SC-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": qty,
                    "sell_by": "piece", "status": "available", **extra}
            if cost is not None:
                data["cost_total"] = cost
            r = await client.post("/items", headers=auth["headers"], json=data)
            assert r.status_code == 200, r.text
            ctx[name] = r.json()["id"]
        else:
            ctx[name] = await _item(client, auth, cost, qty)
    return step


def consign(name: str, unit_cost: float, qty: float = 1):
    """A lot of ``qty`` units received on a consignment at ``unit_cost`` each."""
    async def step(client, session, auth, ctx):
        _, ctx[name] = await _consign(client, session, auth, qty=qty, cost_price=unit_cost)
    return step


def merge(name: str, *sources: str):
    async def step(client, session, auth, ctx):
        ctx[name] = await _merge(client, auth, [ctx[s] for s in sources])
    return step


def invoice(*names: str, doc: str = "doc"):
    async def step(client, session, auth, ctx):
        ctx[doc] = await _invoice(client, session, auth, *(ctx[n] for n in names))
    return step


def fulfil(*names: str, doc: str = "doc"):
    async def step(client, session, auth, ctx):
        await _fulfil(client, ctx[doc], auth, *(ctx[n] for n in names))
    return step


def sell(*names: str, doc: str = "doc"):
    async def step(client, session, auth, ctx):
        await invoice(*names, doc=doc)(client, session, auth, ctx)
        await fulfil(*names, doc=doc)(client, session, auth, ctx)
    return step


async def _last_split_child(session, auth, parent: str) -> str:
    """The part the parent's latest split made (a partial sale splits the sold part off)."""
    session.expire_all()
    row = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == parent,
        LedgerEntry.event_type == "item.split").order_by(LedgerEntry.id.desc()).limit(1))).scalars().one()
    return row.data["child_ids"][-1]


def invoice_part(name: str, qty: float, doc: str = "doc"):
    """Finalize an invoice for ``qty`` of the lot, on one line."""
    async def step(client, session, auth, ctx):
        lot = await _state(session, auth, ctx[name])
        r = await client.post("/docs", headers=auth["headers"], json={
            "doc_type": "invoice", "ref_id": f"INV-{uuid.uuid4().hex[:6]}", "total": 500.0,
            "line_items": [{"sku": lot["sku"], "name": "Lot", "quantity": qty, "unit_price": 500.0 / qty,
                            "entity_id": ctx[name]}]})
        assert r.status_code == 200, r.text
        ctx[doc] = r.json()["id"]
        r = await client.post(f"/docs/{ctx[doc]}/finalize", headers=auth["headers"])
        assert r.status_code == 200, r.text
    return step


def sell_part(name: str, qty: float, sold: str, doc: str = "doc"):
    """Invoice and ship ``qty`` of the lot; the part shipped is ``sold``, the lot keeps the rest."""
    async def step(client, session, auth, ctx):
        await invoice_part(name, qty, doc=doc)(client, session, auth, ctx)
        await _fulfil(client, ctx[doc], auth, ctx[name])
        ctx[sold] = await _last_split_child(session, auth, ctx[name])
    return step


def split(name: str, *parts: tuple[str, float]):
    """Split parts (name, quantity) off the lot by hand."""
    async def step(client, session, auth, ctx):
        r = await client.post(f"/items/{ctx[name]}/split", headers=auth["headers"],
                              json={"children": [{"quantity": q} for _, q in parts]})
        assert r.status_code == 200, r.text
        for (part, _), child in zip(parts, r.json()["children"]):
            ctx[part] = child["id"]
    return step


def adjust(name: str, qty: float):
    """Count the lot by hand to ``qty``."""
    async def step(client, session, auth, ctx):
        r = await client.post(f"/items/{ctx[name]}/adjust", headers=auth["headers"], json={"new_qty": qty})
        assert r.status_code == 200, r.text
    return step


def doc_action(action: str, doc: str = "doc", **body):
    async def step(client, session, auth, ctx):
        r = await client.post(f"/docs/{ctx[doc]}/{action}", headers=auth["headers"], json=body)
        assert r.status_code == 200, r.text
    return step


def revert_lines(*names: str, doc: str = "doc"):
    async def step(client, session, auth, ctx):
        r = await client.post(f"/docs/{ctx[doc]}/revert-lines", headers=auth["headers"],
                              json={"line_entity_ids": [ctx[n] for n in names]})
        assert r.status_code == 200, r.text
    return step


def mark_sold(name: str):
    async def step(client, session, auth, ctx):
        await sold_by_hand(session, auth, ctx[name])
    return step


def reconcile_opening_inventory():
    async def step(client, session, auth, ctx):
        await book_older_opening(session, auth["company_id"], auth["user_id"])
    return step


def manual_inventory_je(amount: float):
    """A posted journal entry putting stock value on the books outside any item."""
    async def step(client, session, auth, ctx):
        r = await client.post("/accounting/journal-entries", headers=auth["headers"], json={
            "ts": "2026-01-01", "memo": "Stock count", "idempotency_token": uuid.uuid4().hex, "entries": [
                {"account": "1130-P", "debit": amount, "credit": 0},
                {"account": "3100", "debit": 0, "credit": amount}]})
        assert r.status_code == 200, r.text
    return step


# Invoices issued before invoices kept their cost allocation: the finalize entry
# carried no cost of goods sold, which was posted at fulfillment (or later, by
# the one-time backfill).

def legacy_invoice(*names: str, doc: str = "doc", part: float | None = None):
    """An invoice finalized the way releases before COGS-at-finalize did (of ``part`` of
    the one lot named when given)."""
    async def step(client, session, auth, ctx):
        issue = invoice(*names, doc=doc) if part is None else invoice_part(names[0], part, doc=doc)
        await issue(client, session, auth, ctx)
        je_id = f"je:auto:{ctx[doc]}:fin"
        row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": je_id})
        cogs_free = [e for e in row.state["entries"] if e["account"] not in _COGS_ACCOUNTS]
        row.state = {**row.state, "entries": cogs_free}
        await session.flush()
        created = (await session.execute(select(LedgerEntry).where(
            LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == je_id,
            LedgerEntry.event_type == "acc.journal_entry.created"))).scalars().one()
        created.data = {**created.data, "entries": cogs_free}
        created.metadata_ = {k: v for k, v in created.metadata_.items() if k != "cogs_allocations"}
        await session.commit()
        assert await auto_je.recognized_cogs(session, auth["company_id"], ctx[doc]) is None
    return step


def legacy_fulfil(*names: str, doc: str = "doc", cycle: int = 0):
    """Fulfilment that booked the lots' cost of sale on its own entry."""
    async def step(client, session, auth, ctx):
        await fulfil(*names, doc=doc)(client, session, auth, ctx)
        lot_costs = {ctx[n]: auto_je.lot_cost_of_sale(await _state(session, auth, ctx[n])) for n in names}
        await auto_je.create_for_doc_fulfilled(session, company_id=auth["company_id"], user_id=auth["user_id"],
                                               doc_id=ctx[doc], lot_costs=lot_costs, cycle=cycle)
        await session.commit()
    return step


async def _clear_backfill_marker(session) -> None:
    from celerp.migrations._data_reconcile import get_meta
    from celerp.services.cogs_backfill import COGS_BACKFILL_KEY
    conn = await session.connection()
    await conn.run_sync(lambda c: get_meta(c, COGS_BACKFILL_KEY))
    await session.execute(text("DELETE FROM instance_meta WHERE key = :k"), {"k": COGS_BACKFILL_KEY})


async def _set_backfill_marker(session) -> None:
    from celerp.migrations._data_reconcile import set_meta
    from celerp.services.cogs_backfill import COGS_BACKFILL_KEY
    conn = await session.connection()
    await conn.run_sync(lambda c: set_meta(c, COGS_BACKFILL_KEY, "done"))
    await session.commit()


def cogs_backfill():
    """The one-time startup posting of COGS for invoices that never had it."""
    async def step(client, session, auth, ctx):
        from celerp.services.cogs_backfill import run_cogs_backfill
        await _clear_backfill_marker(session)
        await run_cogs_backfill(session)
        await session.commit()
    return step


async def _snapshot(session, auth) -> tuple:
    """Everything a company has written: ledger rows and every projection's state."""
    session.expire_all()
    ledger = (await session.execute(select(func.count()).select_from(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"]))).scalar()
    rows = (await session.execute(select(Projection.entity_id, Projection.state, Projection.version).where(
        Projection.company_id == auth["company_id"]))).all()
    return ledger, sorted((eid, repr(state), version) for eid, state, version in rows)


async def _refused(client, session, auth, item_id: str, new_cost, *fragments: str):
    before = await _snapshot(session, auth)
    r = await _correct(client, auth, item_id, new_cost)
    assert r.status_code == 409, r.text
    for fragment in fragments:
        assert fragment in refusal_text(r.json()["detail"]), r.json()["detail"]
    assert await _snapshot(session, auth) == before
    return r.json()["detail"]


# -- 1-3: a sold lot's cost is added, cleared, or changed -------------------

@pytest.mark.asyncio
async def test_customer_case_cost_added_to_a_lot_sold_without_one(client, session):
    auth, ctx, response = await _oracle(client, session, [make("a", None), sell("a")], "a", 100.0, before=1)
    assert await _doc_cogs(session, auth, ctx["doc"]) == 100.0
    doc_number = (await _state(session, auth, ctx["doc"]))["doc_number"]
    sku = (await _state(session, auth, ctx["a"]))["sku"]
    assert response.json()["cost_correction"] == {
        "lots": [{"label": sku, "before": None, "after": 100.0}],
        "cogs_adjusted": [{"doc_number": doc_number, "amount": "100.00"}], "cogs_unposted": []}


@pytest.mark.asyncio
async def test_cost_cleared_on_a_sold_lot(client, session):
    auth, ctx, _ = await _oracle(client, session, [make("a", 100.0), sell("a")], "a", None, before=1)
    assert await _doc_cogs(session, auth, ctx["doc"]) == 0.0


@pytest.mark.asyncio
async def test_cost_changed_on_a_sold_lot(client, session):
    auth, ctx, _ = await _oracle(client, session, [make("a", 100.0), sell("a")], "a", 130.0, before=1)
    assert await _doc_cogs(session, auth, ctx["doc"]) == 130.0


@pytest.mark.asyncio
async def test_cost_added_through_the_price_endpoint(client, session):
    auth = await _new_company(session)
    item = await _item(client, auth, None)
    ctx: dict = {"a": item}
    await sell("a")(client, session, auth, ctx)
    r = await client.post(f"/items/{item}/price", headers=auth["headers"],
                          json={"price_type": "cost_total", "new_price": 80.0})
    assert r.status_code == 200, r.text
    assert r.json()["cost_correction"]["cogs_adjusted"][0]["amount"] == "80.00"
    assert await _doc_cogs(session, auth, ctx["doc"]) == 80.0


# -- 4: merged without a cost ----------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("b_cost", [None, 50.0])
@pytest.mark.parametrize("result_sold", [False, True])
async def test_cost_added_to_a_merged_source(client, session, b_cost, result_sold):
    steps = [make("a", None), make("b", b_cost), merge("c", "a", "b")]
    if result_sold:
        steps.append(sell("c"))
    auth, ctx, _ = await _oracle(client, session, steps, "a", 30.0, before=2)
    # A merge result costs the sum of its parts' recorded costs, a part with none adding nothing.
    assert (await _state(session, auth, ctx["c"])).get("cost_total") == 30.0 + (b_cost or 0)


@pytest.mark.asyncio
async def test_cost_cleared_on_a_merged_source_refuses(client, session):
    auth = await _new_company(session)
    ctx: dict = {}
    for step in (make("a", 100.0), make("b", 50.0), merge("c", "a", "b")):
        await step(client, session, auth, ctx)
    sku = (await _state(session, auth, ctx["a"]))["sku"]
    await _refused(client, session, auth, ctx["a"], None, sku, "sum of its parts", "merge result's cost instead")


@pytest.mark.asyncio
async def test_correction_never_drives_a_merge_result_negative(client, session):
    auth = await _new_company(session)
    ctx: dict = {}
    for step in (make("a", 100.0), make("b", 50.0), merge("c", "a", "b")):
        await step(client, session, auth, ctx)
    assert (await _set_cost(client, auth, ctx["c"], 20.0)).status_code == 200
    await _refused(client, session, auth, ctx["a"], 10.0, "cannot absorb")


# -- 5, 6: consignment-in and non-stock lots -------------------------------

@pytest.mark.asyncio
async def test_cost_corrected_on_a_sold_consignment_lot(client, session):
    # Consigned goods sell only at a known cost (what is owed to the consignor), so the
    # correction here changes a recorded cost rather than adding a missing one.
    await _oracle(client, session, [consign("a", 50.0), sell("a")], "a", 70.0, before=1)


@pytest.mark.asyncio
async def test_cost_added_to_a_sold_service_line(client, session):
    await _oracle(client, session, [make("a", None, inventory_type="service"), sell("a")], "a", 40.0, before=1)


# -- 7: sold by hand, with no sale document --------------------------------

@pytest.mark.asyncio
async def test_lot_marked_sold_by_hand_saves_the_cost_and_posts_nothing(client, session):
    auth = await _new_company(session)
    ctx: dict = {}
    for step in (make("a", None), mark_sold("a")):
        await step(client, session, auth, ctx)
    jes = await _trial_balance(session, auth)
    response = await _set_cost(client, auth, ctx["a"], 60.0)
    assert response.status_code == 200, response.text
    assert await _trial_balance(session, auth) == jes
    assert (await _state(session, auth, ctx["a"]))["cost_total"] == 60.0
    sku = (await _state(session, auth, ctx["a"]))["sku"]
    assert response.json()["cost_correction"] == {"lots": [{"label": sku, "before": None, "after": 60.0}],
                                                  "cogs_adjusted": [], "cogs_unposted": [sku]}


# -- 8, 19: invoices issued before COGS-at-finalize ------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("cost", [None, 100.0])
async def test_legacy_invoice_whose_fulfilment_booked_cogs(client, session, cost):
    steps = [make("a", cost), make("b", 20.0), legacy_invoice("a", "b"), legacy_fulfil("a", "b")]
    auth, ctx, _ = await _oracle(client, session, steps, "a", 130.0, before=2)
    assert await _doc_cogs(session, auth, ctx["doc"]) == 150.0


@pytest.mark.asyncio
@pytest.mark.parametrize("cost", [None, 100.0])
async def test_legacy_invoice_whose_cogs_the_backfill_posted_is_not_posted_again(client, session, cost):
    steps = [make("a", cost), legacy_invoice("a"), fulfil("a"), cogs_backfill(), cogs_backfill()]
    auth, ctx, _ = await _oracle(client, session, steps, "a", 130.0, before=1, late=4)
    assert await _doc_cogs(session, auth, ctx["doc"]) == 130.0


@pytest.mark.asyncio
async def test_legacy_invoice_waiting_for_its_cogs_refuses(client, session):
    auth = await _new_company(session)
    ctx: dict = {}
    for step in (make("a", 100.0), legacy_invoice("a"), fulfil("a")):
        await step(client, session, auth, ctx)
    await _clear_backfill_marker(session)
    await session.commit()
    try:
        await _refused(client, session, auth, ctx["a"], 120.0, "has not posted yet", "next time Celerp starts")
    finally:
        await _set_backfill_marker(session)


@pytest.mark.asyncio
async def test_legacy_revert_to_draft_books_cogs_once(client, session):
    """An invoice whose fulfilment booked its COGS, reverted to draft and issued again,
    recognizes its goods once."""
    auth = await _new_company(session)
    ctx: dict = {}
    for step in (make("a", 100.0), legacy_invoice("a"), legacy_fulfil("a"), revert_lines("a"),
                 doc_action("revert-to-draft"), doc_action("finalize"), fulfil("a")):
        await step(client, session, auth, ctx)
    assert await _doc_cogs(session, auth, ctx["doc"]) == 100.0


@pytest.mark.asyncio
async def test_legacy_void_reverses_cogs_booked_at_fulfilment(client, session):
    auth = await _new_company(session)
    ctx: dict = {}
    for step in (make("a", 100.0), legacy_invoice("a"), legacy_fulfil("a"), revert_lines("a")):
        await step(client, session, auth, ctx)
    # The goods came back, so the invoice gave back the cost its fulfilment booked.
    assert await _doc_cogs(session, auth, ctx["doc"]) == 0.0
    fulfilment = f"je:auto:{ctx['doc']}:fulfill"
    await doc_action("void")(client, session, auth, ctx)
    assert (await _state(session, auth, fulfilment))["status"] == "void"
    assert await _doc_cogs(session, auth, ctx["doc"]) == 0.0
    await doc_action("unvoid")(client, session, auth, ctx)
    assert (await _state(session, auth, f"{fulfilment}:unvoid:1"))["status"] == "posted"
    assert await _doc_cogs(session, auth, ctx["doc"]) == 0.0


# -- 9: several lines, one shipped -----------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("corrected", ["a", "b"])
async def test_invoice_with_one_of_two_lines_shipped(client, session, corrected):
    steps = [make("a", None), make("b", None), invoice("a", "b"), fulfil("a")]
    await _oracle(client, session, steps, corrected, 45.0, before=2)


# -- 10-12: the invoice changes after the correction -----------------------

@pytest.mark.asyncio
async def test_revert_and_reissue_after_the_correction(client, session):
    steps = [make("a", None), sell("a"), revert_lines("a"), doc_action("revert-to-draft"),
             doc_action("finalize"), fulfil("a")]
    await _oracle(client, session, steps, "a", 100.0, before=1, late=2)


@pytest.mark.asyncio
async def test_correct_revert_correct_again_reissue(client, session):
    """Two corrections across a revert book what the last cost says."""
    auth = await _new_company(session)
    ctx: dict = {}
    for step in (make("a", None), sell("a")):
        await step(client, session, auth, ctx)
    assert (await _set_cost(client, auth, ctx["a"], 100.0)).status_code == 200
    for step in (revert_lines("a"), doc_action("revert-to-draft")):
        await step(client, session, auth, ctx)
    assert (await _set_cost(client, auth, ctx["a"], 70.0)).status_code == 200
    for step in (doc_action("finalize"), fulfil("a")):
        await step(client, session, auth, ctx)
    assert await _doc_cogs(session, auth, ctx["doc"]) == 70.0
    early = await _new_company(session)
    ectx: dict = {}
    for step in (make("a", 70.0), sell("a")):
        await step(client, session, early, ectx)
    assert await _trial_balance(session, auth) == await _trial_balance(session, early)


@pytest.mark.asyncio
async def test_void_and_restore_after_the_correction(client, session):
    steps = [make("a", None), sell("a"), revert_lines("a"), doc_action("void"), doc_action("unvoid"), fulfil("a")]
    await _oracle(client, session, steps, "a", 100.0, before=1, late=2)


def credit_note_return(name: str, doc: str = "doc", qty: float = 1):
    async def step(client, session, auth, ctx):
        lot = await _state(session, auth, ctx[name])
        r = await client.post("/docs", headers=auth["headers"], json={
            "doc_type": "credit_note", "original_doc_id": ctx[doc], "ref_id": f"CN-{uuid.uuid4().hex[:6]}",
            "line_items": [{"sku": lot["sku"], "name": "Lot", "quantity": qty, "unit_price": 500.0 / qty}],
            "total": 500.0})
        assert r.status_code == 200, r.text
        ctx["cn"] = r.json()["id"]
        assert (await client.post(f"/docs/{ctx['cn']}/finalize", headers=auth["headers"])).status_code == 200
        r = await client.post(f"/docs/{ctx['cn']}/receive-return", headers=auth["headers"],
                              json={"items": [{"sku": lot["sku"], "quantity": qty}]})
        assert r.status_code == 200, r.text
    return step


@pytest.mark.asyncio
async def test_return_after_the_correction(client, session):
    steps = [make("a", None), sell("a"), credit_note_return("a")]
    await _oracle(client, session, steps, "a", 100.0, before=1, late=2)


@pytest.mark.asyncio
async def test_correction_after_a_return_refuses(client, session):
    auth = await _new_company(session)
    ctx: dict = {}
    for step in (make("a", 100.0), sell("a"), credit_note_return("a")):
        await step(client, session, auth, ctx)
    sku = (await _state(session, auth, ctx["a"]))["sku"]
    await _refused(client, session, auth, ctx["a"], 120.0, sku, "later returned", "journal entry")


# -- 13: replay ------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_same_correction_sent_twice_posts_once(client, session):
    auth = await _new_company(session)
    ctx: dict = {}
    for step in (make("a", None), sell("a")):
        await step(client, session, auth, ctx)
    key = f"restate-{uuid.uuid4().hex}"
    first = await _set_cost(client, auth, ctx["a"], 100.0, key=key)
    assert first.status_code == 200, first.text
    before = await _snapshot(session, auth)
    again = await _set_cost(client, auth, ctx["a"], 100.0, key=key)
    assert again.status_code == 200, again.text
    assert again.json() == first.json()
    assert await _snapshot(session, auth) == before
    assert await _doc_cogs(session, auth, ctx["doc"]) == 100.0


# -- 14: the current period is locked ---------------------------------------

@pytest.mark.asyncio
async def test_locked_current_period_refuses_and_writes_nothing(client, session):
    from celerp.services.business_time import business_date_at

    auth = await _new_company(session)
    ctx: dict = {}
    for step in (make("a", None), sell("a")):
        await step(client, session, auth, ctx)
    from celerp.services.company_lock import locked_company
    company = await locked_company(session, auth["company_id"])
    lock_date = business_date_at(datetime.now(timezone.utc), TZ)
    company.settings = {**company.settings, "lock_date": lock_date}
    await session.commit()
    before = await _snapshot(session, auth)
    r = await _set_cost(client, auth, ctx["a"], 100.0)
    assert r.status_code == 422, r.text
    assert refusal_text(r.json()["detail"]) == refusal_text(period_locked_refusal(date_text(date.fromisoformat(lock_date))))
    assert await _snapshot(session, auth) == before


# -- 15: opening inventory clamp -------------------------------------------

@pytest.mark.asyncio
async def test_books_carrying_more_stock_than_the_catalog(client, session):
    steps = [manual_inventory_je(1000.0), make("a", None), make("b", 10.0), reconcile_opening_inventory(), sell("a")]
    await _oracle(client, session, steps, "a", 100.0, before=4)


# -- 16: invalid and extreme costs -----------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [-5.0, "abc"])
async def test_invalid_cost_on_a_sold_lot_writes_nothing(client, session, bad):
    auth = await _new_company(session)
    ctx: dict = {}
    for step in (make("a", None), sell("a")):
        await step(client, session, auth, ctx)
    before = await _snapshot(session, auth)
    r = await _set_cost(client, auth, ctx["a"], bad)
    assert r.status_code in (409, 422), r.text
    assert await _snapshot(session, auth) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("cost", [0.005, 100.004, 123456789.13])
async def test_rounded_and_large_costs(client, session, cost):
    await _oracle(client, session, [make("a", None), sell("a")], "a", cost, before=1)


# -- 17: a sold lot still allocated on another invoice ---------------------

@pytest.mark.asyncio
async def test_sold_lot_also_allocated_on_another_open_invoice(client, session):
    steps = [make("a", None), invoice("a", doc="waiting"), sell("a")]
    with invoices_booking_one_lot_twice():
        auth, ctx, _ = await _oracle(client, session, steps, "a", 100.0, before=1)
    # The lot's cost went with it to the invoice that shipped it; the one that had set
    # it aside is costed when goods ship on it.
    assert await _doc_cogs(session, auth, ctx["doc"]) == 100.0
    assert await _doc_cogs(session, auth, ctx["waiting"]) == 0.0


# -- 18: who may correct a cost --------------------------------------------

@pytest.mark.asyncio
async def test_correction_on_a_sold_lot_needs_the_cost_permission(client, session):
    from test_helpers import perm_setup

    ctx_p = await perm_setup(client, session)
    admin, operator = ctx_p["admin_h"], ctx_p["operator_h"]
    auth = {"headers": admin}
    item = await _item(client, auth, None)
    r = await client.post("/docs", headers=admin, json={
        "doc_type": "invoice", "ref_id": f"INV-{uuid.uuid4().hex[:6]}", "total": 500.0,
        "line_items": [{"sku": (await client.get(f"/items/{item}", headers=admin)).json()["sku"],
                        "name": "Lot", "quantity": 1, "unit_price": 500.0, "entity_id": item}]})
    doc = r.json()["id"]
    assert (await client.post(f"/docs/{doc}/finalize", headers=admin)).status_code == 200
    await _fulfil(client, doc, auth, item)
    events = (await session.execute(select(func.count()).select_from(LedgerEntry))).scalar()
    body = {"fields_changed": {"cost_total": {"old": None, "new": 100.0}}}
    assert (await client.patch(f"/items/{item}", headers=operator, json=body)).status_code == 403
    session.expire_all()
    assert (await session.execute(select(func.count()).select_from(LedgerEntry))).scalar() == events


# -- Disposed lots stay refused ---------------------------------------------

@pytest.mark.asyncio
async def test_written_off_lot_refuses_and_writes_nothing(client, session):
    auth = await _new_company(session)
    item = await _item(client, auth, None)
    await emit_event(session, company_id=auth["company_id"], entity_id=item, entity_type="item",
                     event_type="item.status.set", data={"new_status": "disposed"},
                     actor_id=auth["user_id"], location_id=None, source="test",
                     idempotency_key=f"dispose-{uuid.uuid4().hex}", metadata_={})
    await session.commit()
    await _refused(client, session, auth, item, 100.0, "without a closed inventory adjustment")


# -- Hardening at the same seam --------------------------------------------

@pytest.mark.asyncio
async def test_negative_cost_is_refused_on_any_lot(client, session):
    auth = await _new_company(session)
    item = await _item(client, auth, 10.0)
    detail = await _refused(client, session, auth, item, -1.0, "cannot be negative")
    assert (await _state(session, auth, item))["sku"] in refusal_text(detail)


@pytest.mark.asyncio
async def test_half_a_cent_recognized_at_finalize_is_kept_at_fulfilment(client, session):
    auth = await _new_company(session)
    ctx: dict = {}
    for step in (make("a", 0.005), sell("a")):
        await step(client, session, auth, ctx)
    assert await _doc_cogs(session, auth, ctx["doc"]) == 0.01
    assert await _cogs_adjustments(session, auth, ctx["doc"]) == {}


# == Corrections after stock movements ======================================
# A lot whose stock was split, partly sold, counted short, reduced by hand or partly
# written off takes a retrospective correction carried through each surviving
# movement; a history that cannot be attributed exactly is refused, naming the lot or
# movement, and offers remaining-stock revaluation while the lot holds stock.

def located(name: str, cost: float, qty: float):
    """A lot of ``qty`` costing ``cost`` in its own warehouse (``name@``), ready to be counted."""
    async def step(client, session, auth, ctx):
        ctx[name], ctx[name + "@"] = await _located_item(client, session, auth, qty, cost)
    return step


def audit(name: str, counted: float, lst: str = "count"):
    """A stock count of the lot's warehouse finding ``counted``, adjusted."""
    async def step(client, session, auth, ctx):
        ctx[lst], _ = await _audit_count(client, auth, ctx[name], ctx[name + "@"], counted)
    return step


def undo_audit(lst: str = "count"):
    async def step(client, session, auth, ctx):
        r = await client.post(f"/lists/{ctx[lst]}/undo-adjust", headers=auth["headers"])
        assert r.status_code == 200, r.text
    return step


def writeoff(name: str, qty: float):
    """Write ``qty`` of the lot off (the part is split off and written off)."""
    async def step(client, session, auth, ctx):
        await _writeoff(client, auth, ctx[name], qty)
    return step


def revert_doc_lines(doc: str = "doc"):
    """Take back every shipped line of the document, by the lots its lines name now."""
    async def step(client, session, auth, ctx):
        lines = (await _state(session, auth, ctx[doc]))["line_items"]
        r = await client.post(f"/docs/{ctx[doc]}/revert-lines", headers=auth["headers"],
                              json={"line_entity_ids": [ln["entity_id"] for ln in lines if ln.get("entity_id")]})
        assert r.status_code == 200, r.text
    return step


def receive(name: str, qty: float, price: float, po: str = "po", **extra):
    """Receive ``qty`` at ``price`` on a purchase order into the lot."""
    async def step(client, session, auth, ctx):
        ctx[po] = await _po_into(client, auth, ctx[name], qty, price, **extra)
    return step


def receive_unbilled(name: str, qty: float, price: float, po: str = "po", **extra):
    """Receive ``qty`` at ``price`` into the lot on an order that is made into the bill later."""
    async def step(client, session, auth, ctx):
        ctx[po] = await _doc(client, auth, "purchase_order", [{"item_id": ctx[name], "name": "Lot",
                                                              "quantity": qty, "unit_price": price}], **extra)
        r = await _receive(client, auth, ctx[po], {"po_line_index": 0, "item_id": ctx[name], "name": "Lot",
                                                   "quantity_received": qty})
        assert r.status_code == 200, r.text
    return step


def bill(po: str = "po"):
    """Make the received order into its bill, which spreads its landed cost over the goods."""
    async def step(client, session, auth, ctx):
        await _finalize(client, auth, ctx[po])
    return step


def undo_merge(name: str):
    async def step(client, session, auth, ctx):
        r = await client.post(f"/items/{ctx[name]}/undo-merge", headers=auth["headers"])
        assert r.status_code == 200, r.text
    return step


def send_back(name: str, qty: float, po: str = "po"):
    async def step(client, session, auth, ctx):
        r = await _return(client, auth, ctx[po], ctx[name], qty)
        assert r.status_code == 200, r.text
    return step


def like(name: str, of: str, cost: float, qty: float):
    """Other stock of the same product as ``of``, unrelated to it (``qty`` costing ``cost``)."""
    async def step(client, session, auth, ctx):
        ctx[name] = await _like(client, session, auth, ctx[of], qty, cost)
    return step


def transform(name: str, child: str):
    async def step(client, session, auth, ctx):
        ctx[child] = await _transform(client, auth, ctx[name])
    return step


def consume(name: str, qty: float):
    async def step(client, session, auth, ctx):
        await emit_event(session, company_id=auth["company_id"], entity_id=ctx[name], entity_type="item",
                         event_type="item.consumed", data={"quantity_consumed": qty},
                         actor_id=auth["user_id"], location_id=None, source="test",
                         idempotency_key=f"consume-{uuid.uuid4().hex}", metadata_={})
        await session.commit()
    return step


def set_cost(name: str, value):
    """A cost typed on the lot on its own (a deliberate later edit)."""
    async def step(client, session, auth, ctx):
        r = await _set_cost(client, auth, ctx[name], value)
        assert r.status_code == 200, r.text
    return step


def patch_quantity(name: str, old: float, new: float):
    """A quantity change written as an item update, the way an import or a connector writes it."""
    async def step(client, session, auth, ctx):
        await emit_event(session, company_id=auth["company_id"], entity_id=ctx[name], entity_type="item",
                         event_type="item.updated",
                         data={"fields_changed": {"quantity": {"old": old, "new": new}}},
                         actor_id=auth["user_id"], location_id=None, source="test",
                         idempotency_key=f"patch-{uuid.uuid4().hex}", metadata_={})
        await session.commit()
    return step


def revalue(name: str, value):
    """The stock the lot holds revalued on its own, leaving its earlier movements as they were."""
    async def step(client, session, auth, ctx):
        r = await _correct(client, auth, ctx[name], Typed(value, scope="remaining"))
        assert r.status_code == 200, r.text
    return step


def rewrite_record(lot: str, event_type: str, edit):
    """The lot's latest ``event_type`` record as ``edit`` (record data, an id no item has) rewrites it."""
    async def step(client, session, auth, ctx):
        row = (await session.execute(select(LedgerEntry).where(
            LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == ctx[lot],
            LedgerEntry.event_type == event_type).order_by(LedgerEntry.id.desc()).limit(1))).scalars().one()
        row.data = edit(row.data, f"item:{uuid.uuid4().hex}")
        await session.commit()
    return step


def _name_other_parent(data, ghost):  # the part's own record names another parent than the split that made it
    return {**data, "parent_id": ghost}


def _name_unrecorded_part(data, ghost):  # the split names, in its child ids only, a part that has no record
    return {**data, "child_ids": [*data["child_ids"], ghost]}


def _replace_last_part(data, ghost):  # child ids and detail agree on a part that has no record
    detail = data["children_detail"]
    return {**data, "child_ids": [*data["child_ids"][:-1], ghost],
            "children_detail": [*detail[:-1], {**detail[-1], "child_id": ghost}]}


def _drop_part_quantity(data, ghost):  # the detail no longer says what the lot held before the part
    detail = data["children_detail"]
    return {**data, "children_detail": [*detail[:-1], {k: v for k, v in detail[-1].items() if k != "qty_before"}]}


def _raise_cost(data, ghost):  # the part's record of the cost the split gave it disagrees with the split
    return {**data, "new_price": float(data["new_price"]) + 1}


def _drop_new_quantity(data, ghost):  # the lot's reduction by the split no longer says what it kept
    return {**data, "new_qty": None}


async def _play(client, session, steps) -> tuple[dict, dict]:
    auth = await _new_company(session)
    ctx: dict = {}
    for step in steps:
        await step(client, session, auth, ctx)
    return auth, ctx


async def _costs(session, auth, ctx, *names: str) -> list:
    return [(await _state(session, auth, ctx[n])).get("cost_total") for n in names]


async def _cost_events(session, auth, entity_id: str) -> int:
    session.expire_all()
    return (await session.execute(select(func.count()).select_from(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == entity_id,
        LedgerEntry.event_type == "item.cost_adjusted"))).scalar()


_SHRINK = SEEDED_TARGETS[R.STOCK_SHRINKAGE]


# -- partial sales -----------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("late, early", [(Typed(1080.0), Typed(1200.0)),
                                         (Typed(12.0, "cost_price"), Typed(12.0, "cost_price"))],
                         ids=["total", "unit"])
async def test_partial_sale_then_correct_remaining_lot(client, session, late, early):
    """100 units at 10, 10 sold, the 90 left corrected to 12 each: the lot holds 1,080, the
    sold part and its invoice's cost of sale 120, as if 12 had been known all along."""
    steps = [make("a", 1000.0, qty=100), sell_part("a", 10, "a1")]
    auth, ctx, _ = await _oracle(client, session, steps, "a", late, before=1, early_cost=early)
    a = await _state(session, auth, ctx["a"])
    assert (a["quantity"], a["cost_total"]) == (90, 1080.0)
    assert await _costs(session, auth, ctx, "a1") == [120.0]
    assert await _doc_cogs(session, auth, ctx["doc"]) == 120.0
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_lowering_correction_after_partial_sale(client, session):
    steps = [make("a", 1000.0, qty=100), sell_part("a", 10, "a1")]
    auth, ctx, _ = await _oracle(client, session, steps, "a", 810.0, before=1, early_cost=900.0)
    assert await _costs(session, auth, ctx, "a", "a1") == [810.0, 90.0]
    assert await _doc_cogs(session, auth, ctx["doc"]) == 90.0
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_split_child_sale_and_parent_allocation_correct_once(client, session):
    """The invoice names the lot it was raised on and ships a part split off it: the sale
    takes the correction once, and an open invoice still holding units of the lot is
    repriced for those units only."""
    steps = [make("a", 1000.0, qty=100), sell_part("a", 10, "a1"), invoice_part("a", 5, doc="doc2")]
    auth, ctx, response = await _oracle(client, session, steps, "a", 1080.0, before=1, early_cost=1200.0)
    assert (await _doc_cogs(session, auth, ctx["doc"]), await _doc_cogs(session, auth, ctx["doc2"])) == (120.0, 60.0)
    numbers = {(await _state(session, auth, ctx[d]))["doc_number"]: d for d in ("doc", "doc2")}
    amounts = {numbers[c["doc_number"]]: c["amount"] for c in response.json()["cost_correction"]["cogs_adjusted"]}
    assert amounts == {"doc": "20.00", "doc2": "10.00"}
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_consigned_partial_sale_correction(client, session):
    steps = [consign("a", 50.0, qty=10), sell_part("a", 2, "a1")]
    unit = Typed(70.0, "cost_price")
    auth, ctx, _ = await _oracle(client, session, steps, "a", unit, before=1, early_cost=unit)
    assert await _costs(session, auth, ctx, "a", "a1") == [560.0, 140.0]


@pytest.mark.asyncio
async def test_legacy_invoice_partial_sale_correction(client, session):
    steps = [make("a", 100.0, qty=10), legacy_invoice("a", part=2), fulfil("a"), cogs_backfill()]
    auth, ctx, _ = await _oracle(client, session, steps, "a", 96.0, before=1, early_cost=120.0)
    assert await _doc_cogs(session, auth, ctx["doc"]) == 24.0


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", ["split", "decreased"])
async def test_split_correction_with_accounting_off(client, session, moved):
    """With Accounting off the correction reaches the part split off the lot, or passes a
    decrease by hand, and posts nothing. (A sale is not possible there: an invoice needs
    the lot's inventory account.)"""
    auth = await _new_company(session)
    await _without_accounting(session, auth)
    ctx: dict = {}
    await make("a", 100.0, qty=10)(client, session, auth, ctx)
    await (split("a", ("a1", 2)) if moved == "split" else adjust("a", 8))(client, session, auth, ctx)
    journals = await _count_journals(session, auth)
    r = await _correct(client, auth, ctx["a"], 96.0)
    assert r.status_code == 200, r.text
    assert await _costs(session, auth, ctx, *(("a", "a1") if moved == "split" else ("a",))) == (
        [96.0, 24.0] if moved == "split" else [96.0])
    assert await _count_journals(session, auth) == journals


async def _count_journals(session, auth) -> int:
    session.expire_all()
    return (await session.execute(select(func.count()).select_from(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry"))).scalar()


@pytest.mark.asyncio
async def test_partial_sale_correction_in_locked_period_writes_nothing(client, session):
    from celerp.services.business_time import business_date_at
    from celerp.services.company_lock import locked_company

    auth, ctx = await _play(client, session, [make("a", 100.0, qty=10), sell_part("a", 2, "a1")])
    company = await locked_company(session, auth["company_id"])
    lock_date = business_date_at(datetime.now(timezone.utc), TZ)
    company.settings = {**company.settings, "lock_date": lock_date}
    await session.commit()
    before = await _snapshot(session, auth)
    r = await _correct(client, auth, ctx["a"], 96.0)
    assert r.status_code == 422, r.text
    assert refusal_text(r.json()["detail"]) == refusal_text(period_locked_refusal(date_text(date.fromisoformat(lock_date))))
    assert await _snapshot(session, auth) == before


# -- splits and merges -------------------------------------------------------

@pytest.mark.asyncio
async def test_split_children_in_stock_take_the_unit_correction(client, session):
    steps = [make("a", 1000.0, qty=10), split("a", ("b", 2), ("c", 3))]
    auth, ctx, _ = await _oracle(client, session, steps, "a", 600.0, before=1, early_cost=1200.0)
    assert await _costs(session, auth, ctx, "a", "b", "c") == [600.0, 240.0, 360.0]
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_repeated_and_nested_splits_read_every_split_event(client, session):
    """The lot's later split replaces the children its record lists; every part still
    takes its share, and a part split again passes it on."""
    steps = [make("a", 1000.0, qty=10), split("a", ("b", 2)), split("a", ("c", 3)), split("b", ("d", 1))]
    auth, ctx, _ = await _oracle(client, session, steps, "a", 600.0, before=1, early_cost=1200.0)
    assert await _costs(session, auth, ctx, "a", "b", "c", "d") == [600.0, 120.0, 360.0, 120.0]
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_split_part_merged_with_unrelated_stock_is_additive(client, session):
    """30 units costing 300 merged with stock costing 1,400: a correction of 60 on those 30
    takes the merged lot from 1,700 to 1,760."""
    steps = [make("a", 1000.0, qty=100), split("a", ("p", 30)), like("u", "a", 1400.0, qty=20), merge("m", "p", "u")]
    auth, ctx, _ = await _oracle(client, session, steps, "a", 840.0, before=1, early_cost=1200.0)
    assert await _costs(session, auth, ctx, "a", "m") == [840.0, 1760.0]
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_merged_lot_split_later_distributes_by_its_split(client, session):
    steps = [make("a", 1000.0, qty=10), split("a", ("p", 4)), like("u", "a", 600.0, qty=6), merge("m", "p", "u"),
             split("m", ("q", 5))]
    auth, ctx, _ = await _oracle(client, session, steps, "a", 720.0, before=1, early_cost=1200.0)
    assert await _costs(session, auth, ctx, "a", "m", "q") == [720.0, 540.0, 540.0]
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_converging_paths_emit_one_successor_correction(client, session):
    """Two parts of the lot merged back together: the merge result takes both shares in
    one correction."""
    steps = [make("a", 1000.0, qty=10), split("a", ("b", 2), ("c", 3)), merge("m", "b", "c")]
    auth, ctx, _ = await _oracle(client, session, steps, "a", 600.0, before=1, early_cost=1200.0)
    assert await _costs(session, auth, ctx, "a", "m") == [600.0, 600.0]
    assert await _cost_events(session, auth, ctx["m"]) == 1
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_landed_pools_unchanged_after_split_correction(client, session):
    auth, ctx = await _play(client, session, [make("a", None, qty=0), receive("a", 3, 0.5, shipping=1.0),
                                              split("a", ("p", 1))])
    pools = [(await _state(session, auth, ctx[n])).get("landed_costs") for n in ("a", "p")]
    part_goods = (await _state(session, auth, ctx["p"]))["cost_base"]
    # The editor's total is the goods cost; the stored total adds the landed pools to it.
    typed = round((await _state(session, auth, ctx["a"]))["cost_base"] + 0.4, 2)
    r = await _correct(client, auth, ctx["a"], typed)
    assert r.status_code == 200, r.text
    assert [(await _state(session, auth, ctx[n])).get("landed_costs") for n in ("a", "p")] == pools
    assert (await _state(session, auth, ctx["a"]))["cost_base"] == typed
    # The lot holds 2 units and the part 1: the part's goods take the same 0.20 a unit.
    assert (await _state(session, auth, ctx["p"]))["cost_base"] == round(part_goods + 0.2, 2)
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_correction_after_an_undone_merge(client, session):
    """A merge that was undone left the lot its own stock and cost, so the correction is the
    lot's alone; the undone merge result takes none of it and cannot be corrected itself."""
    auth, ctx = await _play(client, session, [make("a", 100.0), make("b", 50.0), merge("c", "a", "b"),
                                              undo_merge("c")])
    # The undone result holds nothing of its own to correct.
    assert (await _refused(client, session, auth, ctx["c"], 200.0))["params"]["remaining"] is False
    before = await _costs(session, auth, ctx, "b", "c")
    r = await _correct(client, auth, ctx["a"], 120.0)
    assert r.status_code == 200, r.text
    assert await _costs(session, auth, ctx, "a") == [120.0]
    assert await _costs(session, auth, ctx, "b", "c") == before
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_returned_after_partial_sale_keeps_refusing(client, session):
    """Stock sold off the lot and later returned on a credit note cannot be told apart from
    the lot's other stock, so the correction is refused and nothing is written."""
    auth, ctx = await _play(client, session, [make("a", 100.0, qty=10), sell_part("a", 2, "a1"),
                                              credit_note_return("a1", qty=2)])
    detail = await _refused(client, session, auth, ctx["a"], 96.0)
    assert detail["message_key"] == "inventory.err_restate_returned", detail


@pytest.mark.asyncio
async def test_landed_allocation_after_split_keeps_pools(client, session):
    """Freight a bill spread over the lot and its part after the split changes their landed
    pools only: the correction moves the goods cost and leaves every pool as the bill set it."""
    auth, ctx = await _play(client, session, [make("a", None, qty=0), receive_unbilled("a", 3, 0.5, shipping=1.0),
                                              split("a", ("p", 1)), bill()])
    pools = [(await _state(session, auth, ctx[n])).get("landed_costs") for n in ("a", "p")]
    assert all(pools), pools
    part_goods = (await _state(session, auth, ctx["p"]))["cost_base"]
    typed = round((await _state(session, auth, ctx["a"]))["cost_base"] + 0.4, 2)
    r = await _correct(client, auth, ctx["a"], typed)
    assert r.status_code == 200, r.text
    assert [(await _state(session, auth, ctx[n])).get("landed_costs") for n in ("a", "p")] == pools
    assert [(await _state(session, auth, ctx[n]))["cost_base"] for n in ("a", "p")] == [typed, round(part_goods + 0.2, 2)]
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_correcting_a_split_child_leaves_parent_and_siblings(client, session):
    """A correction flows down to what was split off the corrected lot, never back up to
    the lot it came from or across to the other parts."""
    auth, ctx = await _play(client, session, [make("a", 1000.0, qty=10), split("a", ("b", 2), ("c", 3))])
    before = await _costs(session, auth, ctx, "a", "c")
    r = await _correct(client, auth, ctx["b"], 260.0)
    assert r.status_code == 200, r.text
    assert await _costs(session, auth, ctx, "b") == [260.0]
    assert await _costs(session, auth, ctx, "a", "c") == before
    adjusted = (await session.execute(select(func.count()).select_from(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id.in_([ctx["a"], ctx["c"]]),
        LedgerEntry.event_type == "item.cost_adjusted"))).scalar_one()
    assert adjusted == 0
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
@pytest.mark.parametrize("cost, qty, parts, typed", [
    (100.0, 3, (1,), 70.0), (10.0, 7, (2, 2), 3.0), (1000.0, 9, (1, 1, 1), 1000.01), (10.0, 6, (4, 1), 2.0)])
async def test_split_correction_rounds_to_currency_precision(client, session, cost, qty, parts, typed):
    """The parts' correction is the per-unit change over all their units rounded once and
    shared by quantity to the cent; the lot keeps exactly what was typed."""
    from celerp.services.money import allocate_pro_rata, round_money

    names = [f"p{i}" for i in range(len(parts))]
    auth, ctx = await _play(client, session, [make("a", cost, qty=qty), split("a", *zip(names, parts))])
    [old] = await _costs(session, auth, ctx, "a")
    held = qty - sum(parts)
    before = await _costs(session, auth, ctx, *names)
    r = await _correct(client, auth, ctx["a"], typed)
    assert r.status_code == 200, r.text
    per_unit = (Decimal(str(typed)) - Decimal(str(old))) / Decimal(str(held))
    shares = allocate_pro_rata(round_money(per_unit * sum(parts), "USD"), [Decimal(p) for p in parts], "USD")
    assert await _costs(session, auth, ctx, "a") == [typed]
    assert await _costs(session, auth, ctx, *names) == [float(Decimal(str(b)) + s) for b, s in zip(before, shares)]
    await assert_settled(client, session, auth)


# -- counts, manual decreases and write-offs ---------------------------------

@pytest.mark.asyncio
async def test_audit_shortage_then_correct_books_the_original_destination(client, session):
    steps = [located("a", 100.0, 10), audit("a", 4)]
    auth, ctx, _ = await _oracle(client, session, steps, "a", 48.0, before=1, early_cost=120.0, raw=(_SHRINK,))
    assert await _costs(session, auth, ctx, "a") == [48.0]
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_undone_audit_gets_no_shortage_correction(client, session):
    """A count undone leaves nothing to correct; the count that stands takes its share."""
    steps = [located("a", 100.0, 10), audit("a", 4, "first"), undo_audit("first"), audit("a", 8, "second")]
    auth, ctx, _ = await _oracle(client, session, steps, "a", 96.0, before=1, early_cost=120.0, raw=(_SHRINK,))
    assert await _costs(session, auth, ctx, "a") == [96.0]
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_audit_undo_after_shortage_correction(client, session):
    steps = [located("a", 100.0, 10), audit("a", 4), undo_audit()]
    auth, ctx, _ = await _oracle(client, session, steps, "a", 48.0, before=1, late=2, early_cost=120.0,
                                 raw=(_SHRINK,))
    a = await _state(session, auth, ctx["a"])
    assert (a["quantity"], a["cost_total"]) == (10, 120.0)
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_shortage_correction_holds_the_count_against_an_undo(client, session, monkeypatch):
    """The count a correction carries a shortage through is locked with the lots, so an
    undo of that count waits for the correction instead of slipping between its readings."""
    from celerp_inventory import services

    auth, ctx = await _new_company(session), {}
    for step in (located("a", 100.0, 10), audit("a", 4)):
        await step(client, session, auth, ctx)
    locked: list[str] = []
    real = services.lock_projections

    async def spy(session_, company_id, entity_ids):
        locked.extend(entity_ids)
        return await real(session_, company_id, entity_ids)

    monkeypatch.setattr(services, "lock_projections", spy)
    r = await _correct(client, auth, ctx["a"], 48.0)
    assert r.status_code == 200, r.text
    assert ctx["count"] in locked


@pytest.mark.asyncio
async def test_manual_decrease_uses_its_recorded_accounts(client, session):
    steps = [make("a", 100.0, qty=10), adjust("a", 4)]
    auth, ctx, _ = await _oracle(client, session, steps, "a", 48.0, before=1, early_cost=120.0, raw=(_SHRINK,))
    assert await _costs(session, auth, ctx, "a") == [48.0]
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_shortage_correction_copies_original_dimensions(client, session):
    """The lines moving a shortage's share carry everything the decrease's own lines
    carried besides their amounts: accounts, roles and any dimension on them."""
    auth, ctx = await _play(client, session, [make("a", 100.0, qty=10), adjust("a", 4)])
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
    ))).scalars().all()
    [decrease] = [row.state for row in rows if f"{ctx['a']}:value-changed:" in row.entity_id]
    original = sorted(({k: v for k, v in e.items() if k not in ("debit", "credit")} for e in decrease["entries"]),
                      key=lambda line: line["account"])
    r = await _correct(client, auth, ctx["a"], 48.0)
    assert r.status_code == 200, r.text
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
    ))).scalars().all()
    [moved] = [row.state for row in rows if f"{ctx['a']}:shortage-moved:" in row.entity_id]
    assert sorted(({k: v for k, v in e.items() if k not in ("debit", "credit")} for e in moved["entries"]),
                  key=lambda line: line["account"]) == original
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_shortage_whose_entry_is_not_posted_refuses_correction(client, session):
    """With Accounting on, a decrease whose own entry is no longer posted leaves nowhere
    known to carry its share to, so the correction is refused and nothing changes."""
    auth, ctx = await _play(client, session, [make("a", 100.0, qty=10), adjust("a", 4)])
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
    ))).scalars().all()
    [decrease] = [row for row in rows if f"{ctx['a']}:value-changed:" in row.entity_id]
    decrease.state = {**decrease.state, "status": "void"}
    await session.commit()
    r = await _correct(client, auth, ctx["a"], 48.0)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["message_key"].startswith("inventory.err_restate_history")
    assert await _costs(session, auth, ctx, "a") == [40.0]


@pytest.mark.asyncio
async def test_partial_writeoff_then_correct(client, session):
    steps = [make("a", 100.0, qty=10), writeoff("a", 4)]
    auth, ctx, _ = await _oracle(client, session, steps, "a", 72.0, before=1, early_cost=120.0, raw=("6950",))
    assert await _costs(session, auth, ctx, "a") == [72.0]
    await assert_settled(client, session, auth)


# -- reversals ---------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("reversal", ["revert_lines", "void", "credit_note"])
async def test_reversal_after_split_correction_keeps_corrected_value(client, session, reversal):
    """Ten units sold at 10 corrected to 12: a later permitted reversal brings them back at
    12 and takes the corrected cost of sale off."""
    undo = {"revert_lines": [revert_doc_lines()],
            "void": [revert_doc_lines(), doc_action("void")],
            "credit_note": [credit_note_return("a1", qty=2)]}[reversal]
    steps = [make("a", 100.0, qty=10), sell_part("a", 2, "a1"), *undo]
    auth, _, _ = await _oracle(client, session, steps, "a", 96.0, before=1, late=2, early_cost=120.0)
    await assert_settled(client, session, auth)


def undo_writeoff():
    """Undo the company's write-off: the part it disposed of comes back as its own lot."""
    async def step(client, session, auth, ctx):
        session.expire_all()
        [wo] = (await session.execute(select(Projection.entity_id).where(
            Projection.company_id == auth["company_id"], Projection.entity_type == "list",
            Projection.state["result"].as_string() == "written_off"))).scalars().all()
        r = await client.post(f"/lists/{wo}/undo-write-off", headers=auth["headers"])
        assert r.status_code == 200, r.text
    return step


@pytest.mark.asyncio
async def test_writeoff_undo_after_partial_writeoff_correction_keeps_corrected_value(client, session):
    """Four of ten units at 10 written off, the lot corrected to 12 a unit, then the
    write-off undone: the four come back at 12, as if the cost had been right before."""
    steps = [make("a", 100.0, qty=10), writeoff("a", 4), undo_writeoff()]
    auth, ctx, _ = await _oracle(client, session, steps, "a", 72.0, before=1, late=2, early_cost=120.0,
                                 raw=("6950",))
    session.expire_all()
    [part] = (await session.execute(select(Projection.entity_id).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "item",
        Projection.entity_id != ctx["a"]))).scalars().all()
    restored = await _state(session, auth, part)
    assert (restored["status"], restored["quantity"], restored["cost_total"]) == ("available", 4, 48.0)
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
async def test_merge_undo_refused_after_correction_on_merged_successor(client, session):
    """A part split off the lot and merged with other stock: the correction carried into the
    merge result is something that happened to it after the merge, so the merge can no
    longer be undone and the refusal writes nothing."""
    auth, ctx = await _play(client, session, [make("a", 100.0, qty=10), split("a", ("p", 4)),
                                              like("b", "a", 50.0, qty=5), merge("m", "p", "b")])
    r = await _correct(client, auth, ctx["a"], 72.0)
    assert r.status_code == 200, r.text
    assert await _costs(session, auth, ctx, "a", "m") == [72.0, 98.0]
    session.expire_all()
    events = (await session.execute(select(func.count()).select_from(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"]))).scalar()
    r = await client.post(f"/items/{ctx['m']}/undo-merge", headers=auth["headers"])
    assert r.status_code == 409, r.text
    session.expire_all()
    assert (await session.execute(select(func.count()).select_from(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"]))).scalar() == events
    assert await _costs(session, auth, ctx, "a", "m") == [72.0, 98.0]
    await assert_settled(client, session, auth)


# -- history that cannot be attributed exactly --------------------------------

_BLOCKED = {
    # name: (history, typed on lot "a", whether the lot still holds stock to revalue)
    "transform": ([make("a", 1000.0, qty=10), transform("a", "t")], 1200.0, False),
    "consumed": ([make("a", 1000.0, qty=10), consume("a", 2)], 960.0, True),
    "supplier_return": ([make("a", None, qty=0), receive("a", 10, 10.0), send_back("a", 2)], 96.0, True),
    "replenished": ([make("a", 100.0, qty=10), adjust("a", 6), adjust("a", 9)], 108.0, True),
    "mixed_acquisition": ([make("a", 100.0, qty=10), receive("a", 10, 10.0), split("a", ("p", 5))], 180.0, True),
    "descendant_edited": ([make("a", 1000.0, qty=10), split("a", ("b", 2)), set_cost("b", 250.0)], 960.0, True),
    "unknown_cost": ([make("a", None, qty=10), split("a", ("b", 2))], 960.0, True),
    "contradictory_split": ([make("a", 1000.0, qty=10), split("a", ("b", 2)),
                            rewrite_record("b", "item.split_from", _name_other_parent)],
                            960.0, True),
    "split_names_unrecorded_part": ([make("a", 1000.0, qty=10), split("a", ("b", 2)),
                                     rewrite_record("a", "item.split", _name_unrecorded_part)], 960.0, True),
    "split_part_without_record": ([make("a", 1000.0, qty=10), split("a", ("b", 2)),
                                   rewrite_record("a", "item.split", _replace_last_part)], 960.0, True),
    "split_part_quantity_missing": ([make("a", 1000.0, qty=10), split("a", ("b", 2)),
                                     rewrite_record("a", "item.split", _drop_part_quantity)], 960.0, True),
    "split_part_cost_misrecorded": ([make("a", 1000.0, qty=10), split("a", ("b", 2)),
                                     rewrite_record("b", "item.pricing.set", _raise_cost)], 960.0, True),
    "split_keeps_no_quantity": ([make("a", 1000.0, qty=10), split("a", ("b", 2)),
                                 rewrite_record("a", "item.quantity.adjusted", _drop_new_quantity)], 960.0, True),
    "empty_lot": ([make("a", 1000.0, qty=10), split("a", ("b", 2)), adjust("a", 0)], 0.0, False),
    "quantity_patched": ([make("a", 1000.0, qty=10), split("a", ("b", 2)), patch_quantity("a", 8, 6)],
                         960.0, True),
    "prior_revaluation": ([make("a", 1000.0, qty=10), split("a", ("b", 2)), revalue("a", 880.0)], 960.0, True),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(_BLOCKED))
async def test_blocked_history_refuses_and_offers_revaluation(client, session, case):
    history, typed, holds_stock = _BLOCKED[case]
    auth, ctx = await _play(client, session, history)
    detail = await _refused(client, session, auth, ctx["a"], typed)
    assert detail["message_key"].startswith("inventory.err_"), detail
    assert detail["params"].get("movement"), detail
    assert bool(detail["params"].get("remaining")) is holds_stock, detail


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["partial_sale", "replenished", "descendant_edited", "consumed"])
async def test_remaining_stock_revaluation_changes_only_held_stock(client, session, case):
    """Revaluing what the lot holds sets its value and leaves every sale, part and
    reduction as it was."""
    history, typed, _ = {"partial_sale": ([make("a", 100.0, qty=10), sell_part("a", 2, "a1")], 96.0, True),
                         **_BLOCKED}[case]
    auth, ctx = await _play(client, session, history)
    others = [n for n in ctx if n not in ("a", "doc", "po") and not n.endswith("@")]
    before = await _costs(session, auth, ctx, *others)
    cogs = await _doc_cogs(session, auth, ctx["doc"]) if "doc" in ctx else None
    r = await _correct(client, auth, ctx["a"], Typed(typed, scope="remaining"))
    assert r.status_code == 200, r.text
    assert await _costs(session, auth, ctx, "a") == [typed]
    assert await _costs(session, auth, ctx, *others) == before
    if cogs is not None:
        assert await _doc_cogs(session, auth, ctx["doc"]) == cogs
    await assert_settled(client, session, auth)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["sold", "merged", "disposed", "empty"])
async def test_remaining_revaluation_refused_for_stock_not_held(client, session, case):
    history = {"sold": [make("a", 100.0), sell("a")],
               "merged": [make("a", 100.0), make("b", 50.0), merge("c", "a", "b")],
               "disposed": [make("a", 100.0, qty=1), writeoff("a", 1)],
               "empty": [make("a", 100.0, qty=10), adjust("a", 0)]}[case]
    auth, ctx = await _play(client, session, history)
    detail = await _refused(client, session, auth, ctx["a"], Typed(120.0, scope="remaining"))
    assert detail["message_key"] == "inventory.err_revalue_not_held", detail


@pytest.mark.asyncio
async def test_remaining_revaluation_reprices_open_allocations(client, session):
    """An open invoice holding units of the lot is repriced at the new value; the sale
    already shipped keeps its cost."""
    auth, ctx = await _play(client, session, [make("a", 100.0, qty=10), sell_part("a", 2, "a1"),
                                              invoice_part("a", 3, doc="doc2")])
    r = await _correct(client, auth, ctx["a"], Typed(96.0, scope="remaining"))
    assert r.status_code == 200, r.text
    assert (await _doc_cogs(session, auth, ctx["doc"]), await _doc_cogs(session, auth, ctx["doc2"])) == (20.0, 36.0)
    assert await _costs(session, auth, ctx, "a", "a1") == [96.0, 20.0]
    await assert_settled(client, session, auth)


# -- atomicity, replay and the notice ------------------------------------------

@pytest.mark.asyncio
async def test_failure_after_emission_rolls_back_everything(client, session, monkeypatch):
    from celerp_inventory import services

    auth, ctx = await _play(client, session, [make("a", 100.0, qty=10), sell_part("a", 2, "a1")])
    calls = []

    async def fail(*args, **kwargs):
        calls.append(kwargs)
        raise RuntimeError("posting failed")

    monkeypatch.setattr(services, "book_lot_value", fail)
    before = await _snapshot(session, auth)
    with contextlib.suppress(RuntimeError):
        r = await _correct(client, auth, ctx["a"], 96.0)
        assert r.status_code >= 500, r.text
    assert calls, "the correction never reached its posting"
    assert await _snapshot(session, auth) == before


@pytest.mark.asyncio
async def test_same_key_returns_original_consequences(client, session):
    auth, ctx = await _play(client, session, [make("a", 100.0, qty=10), sell_part("a", 2, "a1")])
    key = f"restate-{uuid.uuid4().hex}"
    first = await _correct(client, auth, ctx["a"], 96.0, key=key)
    assert first.status_code == 200, first.text
    before = await _snapshot(session, auth)
    again = await _correct(client, auth, ctx["a"], 96.0, key=key)
    assert again.status_code == 200, again.text
    assert again.json() == first.json()
    assert await _snapshot(session, auth) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("by", ["route", "route_scope", "service"])
async def test_same_key_different_request_refused(client, session, by):
    """A key already used for one correction never answers a different one as done."""
    from celerp_inventory.services import CostRestatementConflict, restate_item_cost

    auth, ctx = await _play(client, session, [make("a", 100.0, qty=10)])
    key = f"restate-{uuid.uuid4().hex}"
    if by == "service":
        async def restate(value):
            return await restate_item_cost(
                session, auth["company_id"], ctx["a"], event_type="item.pricing.set",
                data={"price_type": "cost_total", "new_price": value}, actor_id=auth["user_id"],
                source="test", idempotency_key=key)
        await restate(120.0)
        await session.commit()
        with pytest.raises(CostRestatementConflict):
            await restate(130.0)
        await session.rollback()
    else:
        assert (await _correct(client, auth, ctx["a"], 120.0, key=key)).status_code == 200
        before = await _snapshot(session, auth)
        other = Typed(130.0) if by == "route" else Typed(120.0, scope="remaining")
        r = await _correct(client, auth, ctx["a"], other, key=key)
        assert r.status_code == 409, r.text
        assert await _snapshot(session, auth) == before
    assert await _costs(session, auth, ctx, "a") == [120.0]


@pytest.mark.asyncio
async def test_correction_notice_names_lots_and_destinations(client, session):
    auth, ctx = await _play(client, session, [make("a", 100.0, qty=10), sell_part("a", 2, "a1")])
    r = await _correct(client, auth, ctx["a"], 96.0)
    assert r.status_code == 200, r.text
    notice = r.json()["cost_correction"]
    sold = [lot for lot in notice["lots"] if (lot.get("before"), lot.get("after")) == (20.0, 24.0)]
    assert len(sold) == 1 and sold[0].get("label"), notice
    assert [c["amount"] for c in notice["cogs_adjusted"]] == ["4.00"], notice


@pytest.mark.asyncio
async def test_cost_refusal_hides_values_without_cost_visibility(client, session):
    """Someone who may set costs but not see them learns which lots changed and why a
    correction was refused, never the costs themselves."""
    from celerp.services.company_lock import locked_company

    auth, ctx = await _play(client, session, [make("a", 100.0, qty=10), sell_part("a", 2, "a1"),
                                              make("e", 1000.0, qty=10), split("e", ("b", 2)), set_cost("b", 250.0)])
    company = await locked_company(session, auth["company_id"])
    company.settings = {**company.settings, "role_grants": {**company.settings.get("role_grants", {}),
                                                            "view_inventory_costs": []}}
    await session.commit()
    r = await _correct(client, auth, ctx["a"], 96.0)
    assert r.status_code == 200, r.text
    lots = r.json()["cost_correction"]["lots"]
    assert lots and all("before" not in lot and "after" not in lot for lot in lots), lots
    detail = await _refused(client, session, auth, ctx["e"], 960.0)
    shown = refusal_text(detail) + repr(detail["params"])
    assert not any(v in shown for v in ("250", "960", "1000", "800")), detail



async def test_a_cost_scope_sent_without_a_cost_is_refused(client, session, auth):
    """How far a cost change reaches means nothing without a cost: sent with another field,
    or with a sell price, it is refused and nothing changes."""
    ctx: dict = {}
    await make("lot", 100, 10)(client, session, auth, ctx)
    before = await _state(session, auth, ctx["lot"])
    r = await client.patch(f"/items/{ctx['lot']}", headers=auth["headers"],
                           json={"fields_changed": {"name": {"old": "Lot", "new": "Renamed"}}, "cost_scope": "remaining"})
    assert r.status_code == 422, r.text
    r = await client.post(f"/items/{ctx['lot']}/price", headers=auth["headers"],
                          json={"price_type": "retail_price", "new_price": 50, "cost_scope": "remaining"})
    assert r.status_code == 422, r.text
    session.expire_all()
    assert await _state(session, auth, ctx["lot"]) == before
