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


async def _handle(sent: dict, step: str) -> bool:
    from celerp.services.payments import receive_payment, receive_refund
    return await (receive_payment if step.startswith("pay") else receive_refund)(sent[step])


async def _handled(sent: dict, steps) -> None:
    """Handle the deliveries in turn as Celerp Connect sends them: one not acknowledged (a
    refund read from an allocation its payment has not reached) is delivered again after each
    later delivery and once more at the end, by when every one is acknowledged."""
    waiting: list[str] = []
    for step in steps:
        acknowledged = await _handle(sent, step)
        waiting = [w for w in waiting if not await _handle(sent, w)]
        if not acknowledged:
            waiting.append(step)
    waiting = [w for w in waiting if not await _handle(sent, w)]
    assert waiting == [], f"{steps}: never acknowledged {waiting}"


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
    """The refund is booked on in_a while allocation A is current. Its reading at B arrives
    before the payment reaches B: not acknowledged, nothing changes. Once B is current, the
    books are locked: the move is refused, nothing changes (in_a still holds the refund, nothing
    waits) and it is not acknowledged, however often delivered. Once the lock is lifted it moves
    to in_b, once."""
    co = stripe_company
    await _three_imported(co)
    sent = _generations(co)
    steps = [("pay1", True, "A", "in_a"), ("refund1", True, "A", "in_a"), ("refund2", False, "A", "in_a"),
             ("pay2", True, "B", "in_a"), ("lock", None, "B", "in_a"), ("refund2", False, "B", "in_a"),
             ("refund2", False, "B", "in_a"), ("unlock", None, "B", "in_a"), ("refund2", True, "B", "in_b"),
             ("refund2", True, "B", "in_b"), ("refund1", True, "B", "in_b")]
    for i, (step, answer, allocation, refunded) in enumerate(steps):
        if step in ("lock", "unlock"):
            await _period_lock(co, "2099-12-31" if step == "lock" else None)
        else:
            assert await _handle(sent, step) is answer, f"#{i} {step}"
        refunded = None if (step, i) == ("pay1", 0) else refunded
        assert await _books(co) == _expected(allocation, refunded), f"#{i} {step}: {await _books(co)}"
        assert await _kept(co) == [], f"#{i} {step}: {await _kept(co)}"


# ── Admission: only the payment's current allocation moves a refund ─────────────
# Three allocations of pi_split, each routing re_route to one invoice: A to in_a, B to in_b,
# C to in_c. A refund delivery read from an allocation older than the current one changes
# nothing and is acknowledged; one read from a newer allocation than the current one changes
# nothing and is not acknowledged (Celerp Connect delivers it again); one read from the current
# allocation books or moves it there. Every step is checked: the answer, what each invoice holds
# of the payment and gave back, and the refund rows kept with the unmatched refunds.

# in_a's share is the same in each, so only a refund delivery moves a refund booked there (a share
# Stripe changes takes its refunds back with it, _take_off_leaving).
_ALLOCATIONS = {"A": ((("in_a", 60000), ("in_b", 30000)), "in_a"),
                "B": ((("in_a", 60000), ("in_b", 40000)), "in_b"),
                "C": ((("in_a", 60000), ("in_b", 30000), ("in_c", 10000)), "in_c")}
_TOTALS = {"in_a": 600.0, "in_b": 900.0, "in_c": 100.0}


def _generations(co) -> dict:
    """pay<n> and refund<n>: the payment and its refund read at allocation seq n (A, B, A, C
    for n = 1, 2, 3, 4); refund0 and pay0 read from no allocation (a relay before it), routed
    as B; and malformed readings of both."""
    sent = {}
    for n, name in ((1, "A"), (2, "B"), (3, "A"), (4, "C"), (0, "B")):
        shares, routed = _ALLOCATIONS[name]
        pay = _split(co, shares=shares)
        refund = {**_refund(co, "re_route", routed), "shares": pay["shares"]}
        sent[f"pay{n}"], sent[f"refund{n}"] = (({**pay, "allocation_seq": n}, {**refund, "allocation_seq": n}) if n
                                               else (pay, refund))
        sent[f"reversal{n}"] = {**sent[f"refund{n}"], "transition": "reversed"}
    sent["pay_bad"] = {**sent["pay2"], "allocation_seq": "2"}
    sent["refund_bad"] = {**sent["refund2"], "allocation_seq": -2}
    return sent


async def _three_imported(co) -> None:
    await turned_on(co)
    for i, (iid, total) in enumerate(_TOTALS.items()):
        co.relay.add(invoice(iid, number=f"EX-{i}", status="open", amount=int(total * 100)))
    assert (await sync(co)).ok


async def _kept(co) -> list[tuple]:
    """re_route's rows with the unmatched refunds: (transition, document, allocation_seq,
    applied by a person, cycle closed)."""
    from migration_support import maker
    from sqlalchemy import text
    async with maker(co.engine)() as s:
        return [tuple(r) for r in (await s.execute(text(
            "SELECT transition, document, allocation_seq, applied_document IS NOT NULL, closed_at IS NOT NULL "
            "FROM unmatched_refunds WHERE refund_id = 're_route' ORDER BY transition"))).all()]


async def _books(co) -> dict:
    """Per invoice: (what it still owes, what it gave back of the refund)."""
    return {i: (float((d := await doc_of(co, i))["amount_outstanding"]), sum(_refunded(d).values()))
            for i in _TOTALS}


def _expected(allocation: str | None, refunded: str | None) -> dict:
    """The books when the payment is split as *allocation* (None: not recorded) and the refund
    is given back on *refunded* (None: nowhere)."""
    shares = dict(_ALLOCATIONS[allocation][0]) if allocation else {}
    return {i: (t - shares.get(i, 0) / 100 + (100.0 if i == refunded else 0.0), 100.0 if i == refunded else 0.0)
            for i, t in _TOTALS.items()}


# Each step: (delivery, its answer, the payment's allocation after it, where the refund is given
# back, the kept rows). K(doc, seq) is the applied refund kept for doc of in_<doc> read at seq.
def K(doc: str, seq: int | None) -> tuple:
    return ("applied", f"doc:stripe:invoice:{doc}", seq, False, False)


_CELLS = {
    # The delayed intermediate refund (B) arrives after A was restored and confirmed: older than
    # the current allocation, so the refund stays on in_a (though read newer than its booking).
    "a-b-a, intermediate last": [
        ("pay1", True, "A", None, []), ("refund1", True, "A", "in_a", []), ("pay2", True, "B", "in_a", []),
        ("pay3", True, "A", "in_a", []), ("refund3", True, "A", "in_a", []), ("refund2", True, "A", "in_a", [])],
    # A then B then C, the intermediate refund delayed past C: it never visits in_b.
    "a-b-c, delayed intermediates": [
        ("pay1", True, "A", None, []), ("refund1", True, "A", "in_a", []), ("pay2", True, "B", "in_a", []),
        ("pay4", True, "C", "in_a", []), ("refund2", True, "C", "in_a", []), ("refund4", True, "C", "in_c", []),
        ("pay3", True, "C", "in_c", []), ("refund3", True, "C", "in_c", [])],
    # The refund read at B arrives before the payment reaches B: nothing moves and it waits
    # unacknowledged; delivered again once B is current, it moves to in_b.
    "future route before its allocation": [
        ("pay1", True, "A", None, []), ("refund1", True, "A", "in_a", []), ("refund2", False, "A", "in_a", []),
        ("pay2", True, "B", "in_a", []), ("refund2", True, "B", "in_b", []), ("refund1", True, "B", "in_b", [])],
    # A future reading that happens to match where the refund is now is not acknowledged either.
    # The payment moves to B (the refund follows its delivery), then back to A: in_b's share
    # changes, so the refund is taken back with it and kept as booked, until the reading of A,
    # delivered again, books it on in_a.
    "future matching, then stale": [
        ("pay1", True, "A", None, []), ("refund1", True, "A", "in_a", []), ("refund3", False, "A", "in_a", []),
        ("pay2", True, "B", "in_a", []), ("refund2", True, "B", "in_b", []), ("refund3", False, "B", "in_b", []),
        ("pay3", True, "A", None, [K("in_b", 2)]), ("refund3", True, "A", "in_a", []),
        ("refund2", True, "A", "in_a", []), ("pay2", True, "A", "in_a", [])],
    # Kept before any payment, a stale reading never regresses the kept route; booked once its
    # allocation is current; an older reading then changes nothing.
    "pending, then booked": [
        ("refund2", True, None, None, [K("in_b", 2)]), ("refund1", True, None, None, [K("in_b", 2)]),
        ("pay1", True, "A", None, [K("in_b", 2)]), ("refund1", True, "A", None, [K("in_b", 2)]),
        ("pay2", True, "B", "in_b", []), ("refund1", True, "B", "in_b", []), ("refund2", True, "B", "in_b", [])],
    # A reversal read from an older allocation follows the booking wherever it is.
    "reversal with old routing": [
        ("pay1", True, "A", None, []), ("refund1", True, "A", "in_a", []), ("pay2", True, "B", "in_a", []),
        ("refund2", True, "B", "in_b", []), ("reversal1", True, "B", None, None),
        ("refund1", True, "B", None, None), ("refund2", True, "B", None, None)],
    # A relay before allocation_seq, after a versioned delivery: its payment changes nothing, its
    # refund of a split payment is kept, not booked, until a versioned reading routes it, and
    # never moves one booked.
    "unversioned after versioned": [
        ("pay1", True, "A", None, []), ("pay0", True, "A", None, []),
        ("refund0", True, "A", None, [K("in_b", None)]), ("refund1", True, "A", "in_a", []),
        ("refund0", True, "A", "in_a", []), ("pay2", True, "B", "in_a", []), ("refund2", True, "B", "in_b", [])],
    # A malformed allocation_seq is no reading from before allocation_seq: the refund is refused,
    # the payment changes nothing.
    "malformed allocation_seq": [
        ("pay1", True, "A", None, []), ("refund_bad", False, "A", None, []), ("pay_bad", True, "A", None, []),
        ("refund1", True, "A", "in_a", []), ("refund_bad", False, "A", "in_a", [])],
}


@pytest.mark.parametrize("cell", sorted(_CELLS))
async def test_refund_admission_follows_the_current_allocation(stripe_company, cell):
    co = stripe_company
    await _three_imported(co)
    sent = _generations(co)
    for i, (step, answer, allocation, refunded, kept) in enumerate(_CELLS[cell]):
        assert await _handle(sent, step) is answer, f"{cell} #{i} {step}: answer"
        assert await _books(co) == _expected(allocation, refunded), f"{cell} #{i} {step}: {await _books(co)}"
        if kept is None:  # the cycle closed: whatever is kept of it is closed
            assert all(r[4] for r in await _kept(co)), f"{cell} #{i} {step}: {await _kept(co)}"
        else:
            assert await _kept(co) == kept, f"{cell} #{i} {step}: {await _kept(co)}"


# ── Admission across companies ────────────────────────────────────────────────
# The company pi_split was made to is reset while its shares wait unmatched; people of two other
# companies record the share of in_c and the share of in_a on their invoices. The refund read at
# allocation 1 routes it to in_c, so it is booked in the first; allocation 2 routes it to in_a,
# so its delivery moves it to the second, one company per transaction: taken back and kept in
# the first, then booked in the second.

def _cross_deliveries(co) -> dict:
    shares = {1: (("in_a", 60000), ("in_c", 30000)), 2: (("in_a", 60000), ("in_b", 10000), ("in_c", 30000)),
              3: (("in_a", 60000), ("in_c", 30000))}
    routed = {1: "in_c", 2: "in_a", 3: "in_c"}
    sent = {}
    for n in shares:
        pay = {**_split(co, shares=shares[n]), "allocation_seq": n}
        sent[f"pay{n}"] = pay
        sent[f"refund{n}"] = {**_refund(co, "re_route", routed[n]), "shares": pay["shares"], "allocation_seq": n}
    return sent


async def _cross_booked(co, monkeypatch):
    from test_split_payment_import import _reset, _second_company
    sent = _cross_deliveries(co)
    await turned_on(co)
    assert await _handle(sent, "pay1") is True
    others = (await _second_company(co, "Second Studio"), await _second_company(co, "Third Studio"))
    await _reset(co, monkeypatch)
    for other, share in zip(others, ("in_c", "in_a")):
        r = await co.api.post("/payments/unmatched/record", headers=other.headers,
                              json={"reference": f"pi_split:{share}", "entity_id": other.invoice})
        assert r.status_code == 200, r.text
    assert await _handle(sent, "refund1") is True
    assert await _cross_state(co, others) == (100.0, 0.0, [])
    return sent, others


async def _cross_state(co, others) -> tuple:
    """(given back on the in_c holder's invoice, on the in_a holder's, re_route's kept rows)."""
    given = []
    for other in others:
        r = await co.api.get(f"/docs/{other.invoice}", headers=other.headers)
        assert r.status_code == 200, r.text
        given.append(sum(_refunded(r.json()).values()))
    return (*given, await _kept(co))


async def test_a_move_between_companies_stopped_between_its_commits_keeps_the_newer_route(stripe_company, monkeypatch):
    """The move is stopped after the first company took the refund back and kept it, before the
    second booked it. Nothing is given back anywhere, the refund waits under the route that moved
    it, an older reading changes nothing, and the delivery sent again books it once."""
    from celerp.services import payments
    co = stripe_company
    sent, others = await _cross_booked(co, monkeypatch)
    assert await _handle(sent, "pay2") is True
    assert await _cross_state(co, others) == (100.0, 0.0, [])
    original = payments.receive_refund
    calls = []

    async def stopped(payload):
        calls.append(payload)
        if len(calls) > 1:
            raise RuntimeError("stopped between the two companies' commits")
        return await original(payload)
    monkeypatch.setattr(payments, "receive_refund", stopped)
    with pytest.raises(RuntimeError):
        await payments.receive_refund(sent["refund2"])
    monkeypatch.setattr(payments, "receive_refund", original)
    kept = [("applied", "doc:stripe:invoice:in_a", 2, False, False)]
    assert await _cross_state(co, others) == (0.0, 0.0, kept)
    assert await _handle(sent, "refund1") is True
    assert await _cross_state(co, others) == (0.0, 0.0, kept)
    assert await _handle(sent, "refund2") is True
    assert await _cross_state(co, others) == (0.0, 100.0, [])
    assert await _handle(sent, "refund1") is True
    assert await _cross_state(co, others) == (0.0, 100.0, [])


async def test_a_move_between_companies_is_admitted_after_the_source_company_is_locked(stripe_company, monkeypatch):
    """The reading at allocation 2 is current when its delivery starts and decides to move the
    refund; while it waits for the first company's lock the payment's delivery at allocation 3
    lands, routing it back where it is booked. Admitted again under that lock, the delivery is
    superseded: acknowledged, the refund stays where it is and nothing waits."""
    from celerp.services import payments
    co = stripe_company
    sent, others = await _cross_booked(co, monkeypatch)
    assert await _handle(sent, "pay2") is True
    original = payments._lock_company_of
    landed = []

    async def lock(session, company):
        if str(company) == others[0].cid and not landed:
            landed.append(await payments.receive_payment(sent["pay3"]))
        return await original(session, company)
    monkeypatch.setattr(payments, "_lock_company_of", lock)
    assert await _handle(sent, "refund2") is True
    monkeypatch.setattr(payments, "_lock_company_of", original)
    assert landed == [True]
    assert await _cross_state(co, others) == (100.0, 0.0, [])
    assert await _handle(sent, "refund3") is True
    assert await _cross_state(co, others) == (100.0, 0.0, [])


@pytest.mark.parametrize("legacy", [True, False])
async def test_versioned_refund_on_an_unversioned_split_is_booked_by_its_own_allocation(stripe_company, legacy):
    """A split payment the relay delivered before it numbered allocations has none; a refund
    read from its allocation 3 arrives, then allocation 2 and a refund read from it, then
    allocation 3. A refund is booked only while the allocation it was read from is the payment's
    current one: the version-3 refund waits kept (acknowledged, so never sent again) until
    allocation 3 arrives and is then booked on in_a, as allocation 3 routes it, with nothing left
    open among the unmatched refunds. The same deliveries starting from allocation 1 end the same."""
    co = stripe_company
    await _three_imported(co)
    sent = _generations(co)
    waiting = []
    for step in (["pay0"] if legacy else ["pay1"]) + ["refund3", "pay2", "refund2", "pay3"]:
        acknowledged = await _handle(sent, step)
        waiting = [w for w in waiting if not await _handle(sent, w)]  # the relay sends unacknowledged ones again
        if not acknowledged:
            waiting.append(step)
    waiting = [w for w in waiting if not await _handle(sent, w)]
    assert waiting == [], f"never acknowledged {waiting}"
    assert await _books(co) == _expected("A", "in_a"), await _kept(co)
    assert all(r[3] or r[4] for r in await _kept(co)), await _kept(co)
