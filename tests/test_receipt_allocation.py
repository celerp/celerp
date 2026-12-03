"""Every amount an online payment received stays posted on an invoice, kept among the
unmatched payments, or recorded by a person, including amounts whose invoice does not
exist: what is posted plus what is kept equals what was received at every delivery,
and a payment keeps its provider identity whichever invoice holds each share of it."""
from __future__ import annotations

import ast
import pathlib
import uuid

import pytest

from migration_support import real_client, real_engine  # noqa: F401
from stripe_connector_support import doc_of, invoice, stripe_company, stripe_relay, sync, turned_on  # noqa: F401
from test_split_payment_import import _split, _unmatched

ROOT = pathlib.Path(__file__).resolve().parents[1]


async def _open(co, *rows):
    await turned_on(co)
    for i, number, amount in rows:
        co.relay.add(invoice(i, number=number, status="open", amount=amount))
    assert (await sync(co)).ok


async def _accounted(co, invoices, receipt="pi_split") -> float:
    """What the payment *receipt* has posted on *invoices* plus what is kept unmatched for it."""
    held = 0.0
    for i in invoices:
        held += sum(float(p["amount"]) for p in (await doc_of(co, i)).get("payments") or []
                    if p.get("reference") == receipt and p.get("status") != "deleted")
    kept = (await _unmatched(co))["items"]
    return round(held + sum(float(p["amount"]) for p in kept if p["reference"].split(":")[0] == receipt), 2)


@pytest.mark.asyncio
async def test_a_share_for_an_invoice_not_imported_is_kept_unmatched(stripe_company):
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _open(co, ("in_a", "EX-A", 60000))
    assert await receive_payment(_split(co, 100000, (("in_a", 60000), ("in_z", 40000)))) is True
    kept = (await _unmatched(co))["items"]
    assert [(p["reference"], p["amount"]) for p in kept] == [("pi_split:in_z", 400.0)]
    assert await _accounted(co, ["in_a"]) == 1000.0


@pytest.mark.asyncio
async def test_a_changed_allocation_replays_its_current_state(stripe_company):
    """The balance part Stripe later applies to an invoice leaves the unmatched payments;
    the earlier allocation is never kept beside the current one."""
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _open(co, ("in_a", "EX-A", 60000), ("in_b", "EX-B", 40000))
    assert await receive_payment(_split(co, 100000, (("in_a", 60000),))) is True
    assert await _accounted(co, ["in_a", "in_b"]) == 1000.0
    assert await receive_payment(_split(co, 100000, (("in_a", 60000), ("in_b", 25000)))) is True
    kept = (await _unmatched(co))["items"]
    assert [(p["reference"], p["amount"]) for p in kept] == [("pi_split:balance", 150.0)]
    assert await _accounted(co, ["in_a", "in_b"]) == 1000.0


@pytest.mark.asyncio
async def test_a_share_a_person_records_keeps_the_provider_payment(stripe_company):
    """Recorded on an invoice that holds another share of the same payment, it is a second
    posting of that payment there, never taken for a repeat of the first."""
    from celerp.services.payments import receive_payment
    co = stripe_company
    await _open(co, ("in_a", "EX-A", 60000), ("in_b", "EX-B", 100000))
    assert await receive_payment(_split(co, 100000, (("in_a", 70000), ("in_b", 30000)))) is True
    r = await co.api.post("/payments/unmatched/record", headers=co.headers,
                          json={"reference": "pi_split:in_a", "entity_id": "doc:stripe:invoice:in_b"})
    assert r.status_code == 200, r.text
    payments = [(p["reference"], p.get("allocation"), p["amount"])
                for p in (await doc_of(co, "in_b"))["payments"] if p["status"] == "active"]
    assert payments == [("pi_split", "pi_split:in_b", 300.0), ("pi_split", "pi_split:in_a", 700.0)]
    assert await _accounted(co, ["in_a", "in_b"]) == 1000.0
    # Delivered again: nothing moves, the recorded share stays where the person put it.
    assert await receive_payment(_split(co, 100000, (("in_a", 70000), ("in_b", 30000)))) is True
    assert await _accounted(co, ["in_a", "in_b"]) == 1000.0


@pytest.mark.asyncio
async def test_the_balance_reconciliation_counts_every_posted_share(stripe_company):
    from celerp.db import SessionLocal
    from celerp.services.payments import receive_payment
    from celerp_accounting.stripe_payouts import _source_entries
    co = stripe_company
    await _open(co, ("in_a", "EX-A", 60000), ("in_b", "EX-B", 40000))
    assert await receive_payment(_split(co, 100000, (("in_a", 60000), ("in_b", 40000)))) is True
    async with SessionLocal() as session:
        found = await _source_entries(session, uuid.UUID(co.cid), {
            "type": "charge", "source": "ch_x", "payment_intent": "pi_split", "amount": 100000})
    assert found == ["je:auto:doc:stripe:invoice:in_a:pay:0", "je:auto:doc:stripe:invoice:in_b:pay:0"]


def _writes_outside_allocate(path: pathlib.Path) -> list[str]:
    """Statements creating or deleting unmatched payments, or changing what one holds,
    anywhere but payments._allocate."""
    source = path.read_text()
    found = []

    def visit(node, owner, stmt):
        for child in ast.iter_child_nodes(node):
            name = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else owner
            inner = child if isinstance(child, ast.stmt) else stmt
            fn = getattr(child, "func", None)
            called = getattr(fn, "id", getattr(fn, "attr", None))
            if isinstance(child, ast.Call) and owner != "_allocate" and (
                    called == "UnmatchedPayment" or called in ("insert", "delete", "update") and any(
                        isinstance(a, ast.Name) and a.id == "UnmatchedPayment" for a in child.args)):
                # An update that only says where a person recorded it, or when it was released, moves no money.
                if called != "update" or "amount_minor" in (ast.get_source_segment(source, inner) or ""):
                    found.append(f"{path.name}:{child.lineno} in {owner}")
            visit(child, name, inner)
    visit(ast.parse(source), None, None)
    return found


def test_every_write_of_an_unmatched_payment_goes_through_the_allocation():
    """The class guard: an unmatched payment is created, resized or removed only by
    payments._allocate, which keeps posted plus kept equal to the amount received. A
    person recording one, or putting it back, only changes where it is recorded."""
    files = [p for d in ("celerp", "default_modules") for p in (ROOT / d).rglob("*.py")
             if "/tests/" not in str(p) and "/migrations/" not in str(p)]
    assert [w for p in files for w in _writes_outside_allocate(p)] == []


def test_the_guard_sees_a_write_outside_the_allocation(tmp_path):
    bad = tmp_path / "writer.py"
    bad.write_text("async def f(s):\n    await s.execute(delete(UnmatchedPayment))\n"
                   "    await s.execute(update(UnmatchedPayment).values(amount_minor=1))\n"
                   "    await s.execute(update(UnmatchedPayment).values(recorded_company=None))\n")
    assert _writes_outside_allocate(bad) == ["writer.py:2 in f", "writer.py:3 in f"]


def test_every_delivery_that_can_find_its_payment_moved_takes_it_again():
    """Class guard: a receive_* that can reach ``raise _Moved`` (a person moved the payment or
    its refund while it ran) carries _again_when_moved, so the race answers by taking the
    delivery again, never by a failed delivery."""
    import ast
    from pathlib import Path

    tree = ast.parse((Path(__file__).resolve().parents[1] / "celerp/services/payments.py").read_text(encoding="utf-8"))
    fns = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    calls = {k: {c.func.id for c in ast.walk(v) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
             for k, v in fns.items()}
    moving = {k for k, v in fns.items() if any(isinstance(r, ast.Raise) and isinstance(r.exc, ast.Call)
                                              and getattr(r.exc.func, "id", "") == "_Moved" for r in ast.walk(v))}
    while grown := {k for k, c in calls.items() if k not in moving and c & moving}:
        moving |= grown
    receivers = {k for k in moving if k.startswith("receive_")}
    assert receivers, "no delivery reaches _Moved: the guard no longer sees the raise"
    bare = [k for k in receivers if "_again_when_moved" not in {getattr(d, "id", "") for d in fns[k].decorator_list}]
    assert not bare, bare
