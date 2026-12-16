# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Where a refund Stripe made ends up depends only on the payment's newest allocation, whatever
order Celerp handles the deliveries in.

Payment pi_split is split over in_a and in_b. Allocation 1 routes refund re_route to in_a,
allocation 2 routes it to in_b. The four deliveries (the payment read at allocation 1 and at 2,
the refund read at 1 and at 2) are handled in every order. However they interleave, the refund
is given back once, on in_b, and nothing is left waiting with the unmatched refunds; a reversal
delivered afterwards takes it back where it then is. A refund a person applied is theirs and
stays (test_split_payment_import::test_refund_routing_converges_on_the_current_allocation,
applied_keeps_its_invoice)."""
from __future__ import annotations

import itertools

import pytest

from company_backup_support import _data_dir  # noqa: F401  (fixture)
from migration_support import real_client, real_engine  # noqa: F401
from stripe_connector_support import doc_of, invoice, stripe_company, stripe_relay, sync, turned_on  # noqa: F401
from test_split_payment_import import _period_lock, _refund, _refunded, _split, _unmatched

pytestmark = pytest.mark.asyncio

_STEPS = ("pay1", "pay2", "refund1", "refund2")
_ORDERS = ["-".join(o) for o in itertools.permutations(_STEPS)]


def _deliveries(co) -> dict:
    moved = _split(co, shares=(("in_a", 50000), ("in_b", 40000)))
    return {
        "pay1": {**_split(co), "allocation_seq": 1},
        "pay2": {**moved, "allocation_seq": 2},
        "refund1": {**_refund(co, "re_route", "in_a"), "allocation_seq": 1},
        "refund2": {**_refund(co, "re_route", "in_b"), "shares": moved["shares"], "allocation_seq": 2},
    }


async def _imported(co) -> None:
    await turned_on(co)
    co.relay.add(invoice("in_a", number="EX-A", status="open", amount=60000))
    co.relay.add(invoice("in_b", number="EX-B", status="open", amount=40000))
    assert (await sync(co)).ok


async def _where(co) -> tuple[float, float]:
    return (sum(_refunded(await doc_of(co, "in_a")).values()),
            sum(_refunded(await doc_of(co, "in_b")).values()))


@pytest.mark.parametrize("then", ["applied", "reversed"])
@pytest.mark.parametrize("order", _ORDERS)
async def test_refund_follows_the_current_allocation(stripe_company, order, then):
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _imported(co)
    sent = _deliveries(co)
    for step in order.split("-"):
        handle = receive_payment if step.startswith("pay") else receive_refund
        assert await handle(sent[step]) is True, step
    assert await _where(co) == (0.0, 100.0), f"{order}: in_a, in_b gave back {await _where(co)}"
    assert (await _unmatched(co))["refunds"] == [], f"{order}: the refund still waits"
    if then == "reversed":
        assert await receive_refund({**sent["refund2"], "transition": "reversed"}) is True
        assert await _where(co) == (0.0, 0.0), f"{order}: after the reversal {await _where(co)}"
        assert (await _unmatched(co))["refunds"] == []


async def test_a_move_a_period_lock_refuses_is_never_half_done(stripe_company):
    """The refund is booked on in_a while allocation 1 is current; the payment then moves to
    allocation 2, and the refund's delivery read there routes it to in_b while the books are
    locked. Nothing moves: in_a still holds the refund, in_b holds none, and the delivery is not
    acknowledged, so Celerp Connect delivers it again. Once the lock is lifted it moves whole."""
    from celerp.services.payments import receive_payment, receive_refund
    co = stripe_company
    await _imported(co)
    sent = _deliveries(co)
    for step in ("pay1", "refund1", "pay2"):
        handle = receive_payment if step.startswith("pay") else receive_refund
        assert await handle(sent[step]) is True, step
    assert await _where(co) == (100.0, 0.0)
    await _period_lock(co, "2099-12-31")
    assert await receive_refund(sent["refund2"]) is False
    assert await _where(co) == (100.0, 0.0)
    assert (await _unmatched(co))["refunds"] == []
    await _period_lock(co, None)
    assert await receive_refund(sent["refund2"]) is True
    assert await _where(co) == (0.0, 100.0)
    assert (await _unmatched(co))["refunds"] == []
