# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Where a refund Stripe made ends up depends only on the payment's newest allocation, whatever
order Celerp handles the deliveries in.

Payment pi_split is split over in_a and in_b. Allocation 1 routes refund re_route to in_a,
allocation 2 routes it to in_b. The four deliveries (the payment read at allocation 1 and at 2,
the refund read at 1 and at 2) are handled in every order. However they interleave, the refund
is given back once, on in_b, and nothing is left waiting with the unmatched refunds. Its reversal,
read at either allocation and handled at any point among them, leaves nothing given back and
nothing waiting. A refund a person applied is theirs: it stays where they put it whatever the
deliveries say, and its reversal takes it back there."""
from __future__ import annotations

import itertools

import pytest

from company_backup_support import _data_dir  # noqa: F401  (fixture)
from migration_support import real_client, real_engine  # noqa: F401
from stripe_connector_support import doc_of, invoice, stripe_company, stripe_relay, sync, turned_on  # noqa: F401
from test_split_payment_import import _apply, _period_lock, _refund, _refunded, _split, _unmatched

pytestmark = pytest.mark.asyncio

_STEPS = ("pay1", "pay2", "refund1", "refund2")
_ORDERS = ["-".join(o) for o in itertools.permutations(_STEPS)]


# Allocation 2 keeps a share on in_a, or takes in_a's share off entirely.
_MOVES = {"shares_move": (("in_a", 50000), ("in_b", 40000)), "share_off": (("in_b", 90000),)}


def _deliveries(co, move: str = "shares_move") -> dict:
    moved = _split(co, shares=_MOVES[move])
    sent = {
        "pay1": {**_split(co), "allocation_seq": 1},
        "pay2": {**moved, "allocation_seq": 2},
        "refund1": {**_refund(co, "re_route", "in_a"), "allocation_seq": 1},
        "refund2": {**_refund(co, "re_route", "in_b"), "shares": moved["shares"], "allocation_seq": 2},
    }
    return {**sent, "reversal1": {**sent["refund1"], "transition": "reversed"},
            "reversal2": {**sent["refund2"], "transition": "reversed"}}


async def _imported(co) -> None:
    await turned_on(co)
    co.relay.add(invoice("in_a", number="EX-A", status="open", amount=60000))
    co.relay.add(invoice("in_b", number="EX-B", status="open", amount=90000))
    assert (await sync(co)).ok


async def _handled(sent: dict, steps) -> None:
    from celerp.services.payments import receive_payment, receive_refund
    for step in steps:
        handle = receive_payment if step.startswith("pay") else receive_refund
        assert await handle(sent[step]) is True, step


async def _where(co) -> tuple[float, float]:
    return (sum(_refunded(await doc_of(co, "in_a")).values()),
            sum(_refunded(await doc_of(co, "in_b")).values()))


@pytest.mark.parametrize("move", sorted(_MOVES))
@pytest.mark.parametrize("order", _ORDERS)
async def test_refund_follows_the_current_allocation(stripe_company, order, move):
    co = stripe_company
    await _imported(co)
    await _handled(_deliveries(co, move), order.split("-"))
    assert await _where(co) == (0.0, 100.0), f"{order}: in_a, in_b gave back {await _where(co)}"
    assert (await _unmatched(co))["refunds"] == [], f"{order}: the refund still waits"


@pytest.mark.parametrize("reversal", ["reversal1", "reversal2"])
@pytest.mark.parametrize("at", range(len(_STEPS) + 1))
@pytest.mark.parametrize("order", _ORDERS)
async def test_a_reversal_wherever_it_falls_leaves_nothing_given_back(stripe_company, order, at, reversal):
    """The refund's reversal, read at allocation 1 or 2, handled before, between or after the
    four deliveries: once all are in, nothing is given back on either invoice and nothing waits."""
    co = stripe_company
    await _imported(co)
    steps = order.split("-")
    await _handled(_deliveries(co), [*steps[:at], reversal, *steps[at:]])
    assert await _where(co) == (0.0, 0.0), f"{steps[:at]} {reversal} {steps[at:]}: {await _where(co)}"
    assert (await _unmatched(co))["refunds"] == [], f"{steps[:at]} {reversal} {steps[at:]}: still waits"


_PERSON_ORDERS = ["-".join(o) for o in itertools.permutations(("pay1", "refund1", "refund2"))]


@pytest.mark.parametrize("then", ["", "reversal1", "reversal2"])
@pytest.mark.parametrize("target", ["in_a", "in_b"])
@pytest.mark.parametrize("order", _PERSON_ORDERS)
async def test_a_refund_a_person_applied_stays_where_they_put_it(stripe_company, order, target, then):
    """The payment reaches allocation 2 before the refund read at allocation 1 arrives, so the
    refund waits and a person applies it to *target*. The remaining deliveries, in any order,
    never move it; its reversal, read at either allocation, takes it back there."""
    co = stripe_company
    await _imported(co)
    sent = _deliveries(co)
    await _handled(sent, ["pay2", "refund1"])
    assert [r["refund_id"] for r in (await _unmatched(co))["refunds"]] == ["re_route"]
    assert (await _apply(co, "re_route", f"doc:stripe:invoice:{target}")).status_code == 200
    placed = (100.0, 0.0) if target == "in_a" else (0.0, 100.0)
    assert await _where(co) == placed
    await _handled(sent, order.split("-"))
    assert await _where(co) == placed, f"{order}: {await _where(co)}"
    if then:
        await _handled(sent, [then])
        assert await _where(co) == (0.0, 0.0), f"{order} {then}: {await _where(co)}"
        assert all(r["refund_id"] != "re_route" or r.get("closed_at") for r in (await _unmatched(co))["refunds"])


@pytest.mark.parametrize("order", ["older_first", "newer_first"])
async def test_a_refund_kept_before_its_invoices_were_imported_follows_the_newest_routing(stripe_company, order):
    """The payment and both readings of its refund arrive before either invoice is imported, so
    all of it waits. Importing the invoices leaves the shares to the payment's next delivery,
    which reads allocation 2: the refund is given back once, on in_b, whichever reading came first."""
    from celerp.services.payments import receive_payment
    co = stripe_company
    await turned_on(co)
    sent = _deliveries(co)
    await _handled(sent, ["pay1", *(("refund1", "refund2") if order == "older_first" else ("refund2", "refund1"))])
    co.relay.add(invoice("in_a", number="EX-A", status="open", amount=60000))
    co.relay.add(invoice("in_b", number="EX-B", status="open", amount=90000))
    assert (await sync(co)).ok
    assert await receive_payment({**_split(co), "allocation_seq": 2}) is True
    assert await _where(co) == (0.0, 100.0), f"{order}: {await _where(co)}"
    assert (await _unmatched(co))["refunds"] == []


async def test_a_move_a_period_lock_refuses_is_never_half_done(stripe_company):
    """The refund is booked on in_a while allocation 1 is current; its delivery read from
    allocation 2 then routes it to in_b while the books are locked. Nothing moves: in_a still
    holds the refund, nothing waits, and the delivery is not acknowledged, so Celerp Connect
    delivers it again. Once the lock is lifted it is taken off in_a and waits for the payment
    to reach allocation 2, then lands on in_b, once."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _imported(co)
    sent = _deliveries(co)
    await _handled(sent, ["pay1", "refund1"])
    assert await _where(co) == (100.0, 0.0)
    await _period_lock(co, "2099-12-31")
    assert await receive_refund(sent["refund2"]) is False
    assert await _where(co) == (100.0, 0.0)
    assert (await _unmatched(co))["refunds"] == []
    await _period_lock(co, None)
    assert await receive_refund(sent["refund2"]) is True
    assert await _where(co) == (0.0, 0.0)
    assert [r["refund_id"] for r in (await _unmatched(co))["refunds"]] == ["re_route"]
    assert await receive_payment(sent["pay2"]) is True
    assert await _where(co) == (0.0, 100.0)
    assert (await _unmatched(co))["refunds"] == []
