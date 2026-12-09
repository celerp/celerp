# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""An amount booked apart (lots, revenue accounts, funds, a bill's charge lines), taken back as a
running total in small steps, against an oracle written from the contract alone (exact fractions;
it never calls money.py): at every running total the parts sum to it, each part stands within one
minor unit of its contract figure, no part ever gives back what an earlier total gave it (a part
booked the other way grows the other way), no part passes its booked value while the booked total
is not reached, a part named first (a linked line) holds its name up to its booked value, the
whole returns every part exactly, and the same total reached in any pieces lands on one state.

Ordinary largest-remainder rounding breaks the step rule: booked 5 / 3 / 1 cents, a running total
of 4 gives 2 / 1 / 1 and 5 gives 3 / 2 / 0, so the third part gives back a cent. The domain is
enumerated exhaustively over every running total, unit by unit, for up to three parts booked
between -2 and 6 minor units, with pins, and over every composition of the owner's 5 cents."""
from __future__ import annotations

import itertools
from decimal import Decimal
from fractions import Fraction

import pytest
from test_revenue_credit_budget import _exact

CUR = "USD"


def _state(booked: list[int], pins: list[int], steps: list[int]) -> list[list[int]]:
    """Each running state, in cents, after taking ``steps`` one after another."""
    from celerp.services.money import Booked, booked_shares

    held = [0] * len(booked)
    states = []
    for step in steps:
        shares = booked_shares([Booked(Decimal(b) / 100, 1, Decimal(h) / 100, pinned=Decimal(p) / 100)
                                for b, h, p in zip(booked, held, pins)], Decimal(step) / 100, CUR)
        cents = [int(s * 100) for s in shares]
        assert sum(cents) == step, f"{booked} pins {pins}: a take of {step} gives {cents}"
        held = [h + c for h, c in zip(held, cents)]
        states.append(held)
    return states


def _contract(booked: list[int], pins: list[int], total: int) -> list[Fraction]:
    names = [f"p{i}" for i in range(len(booked))]
    linked = {n: p for n, p in zip(names, pins) if p}
    exact = _exact(dict(zip(names, booked)), linked, total - sum(linked.values()))
    return [exact.get(n, Fraction(0)) for n in names]


def _budget(booked: list[int]) -> int:
    net = sum(booked)
    return net if net > 0 else sum(b for b in booked if b > 0)


def _check_walk(booked: list[int], pins: list[int]) -> None:
    """Every running total from the pins to past the budget, one cent at a time, against the
    contract, the step rule, the ceilings and one take of the same total."""
    start, end = sum(pins), _budget(booked) + 2
    walk = _state(booked, pins, [start] + [1] * (end - start))
    for total, held in zip(range(start, end + 1), walk):
        where = f"booked {booked} pins {pins} at {total}: {held}"
        for h, c in zip(held, _contract(booked, pins, total)):
            assert abs(h - c) < 1, f"{where} strays a cent or more from {c}"
        if total <= _budget(booked):
            assert all(abs(h) <= abs(b) and h * b >= 0 for h, b in zip(held, booked)), f"{where} passes a ceiling"
            assert all(h >= min(p, b) for h, p, b in zip(held, pins, booked) if b > 0), f"{where} drops a pin"
        if total == _budget(booked) and sum(booked) > 0:
            assert held == booked, f"{where} at the whole"
        assert _state(booked, pins, [total])[-1] == held, f"{where} differs from one take"
    for before, after in zip(walk, walk[1:]):
        assert all(b * (y - x) >= 0 for x, y, b in zip(before, after, booked) if b), \
            f"booked {booked} pins {pins}: {before} -> {after} gives a cent back"


def test_booked_5_3_1_a_cent_more_never_takes_a_cent_back():
    """The owner's case: running totals 4 then 5 over 5 / 3 / 1, every state, every composition
    of the 5 cents into pieces, against the contract."""
    booked = [5, 3, 1]
    at4, at5 = _state(booked, [0, 0, 0], [4, 1])
    assert sum(at4) == 4 and sum(at5) == 5
    assert all(y >= x for x, y in zip(at4, at5)), f"{at4} -> {at5}"
    for total, held in ((4, at4), (5, at5)):
        assert all(abs(h - Fraction(total * b, 9)) < 1 for h, b in zip(held, booked)), (total, held)
    for cuts in itertools.chain.from_iterable(itertools.combinations(range(1, 5), r) for r in range(5)):
        bounds = [0, *cuts, 5]
        steps = [b - a for a, b in zip(bounds, bounds[1:])]
        assert _state(booked, [0, 0, 0], steps)[-1] == at5, steps
    _check_walk(booked, [0, 0, 0])


@pytest.mark.parametrize("parts", [1, 2, 3])
def test_every_small_booking_walks_cent_by_cent_within_its_contract(parts):
    for booked in itertools.product(range(-2, 7), repeat=parts):
        if not any(b > 0 for b in booked):
            continue
        _check_walk(list(booked), [0] * parts)


@pytest.mark.parametrize("parts", [2, 3])
@pytest.mark.parametrize("first", range(0, 6))
def test_named_parts_hold_their_names_and_the_rest_walks_within_its_contract(parts, first):
    """Pins (what linked lines named so far) on parts booked forward, up to their booked value;
    one case per booked value of the first part, together the whole grid."""
    for rest in itertools.product(range(0, 6), repeat=parts - 1):
        booked = (first, *rest)
        for pins in itertools.product(*(range(b + 1) for b in booked)):
            if any(pins) and sum(booked):
                _check_walk(list(booked), list(pins))


@pytest.mark.parametrize("weights", [[0, 0], [3, -1], [-1, -2]])
def test_a_split_over_weights_outside_its_domain_is_refused_by_name(weights):
    """All-zero or negative weights have no proportion to split by: refused by name, never a raw
    decimal error and never shares past the amount (1.00 over 3 / -1 would give 1.50 / -0.50)."""
    from celerp.services.money import allocate_pro_rata

    with pytest.raises(ValueError, match="weights"):
        allocate_pro_rata(Decimal("1.00"), [Decimal(w) for w in weights], CUR)


def test_a_take_back_past_what_was_given_is_refused_by_name():
    """A negative take larger than what the parts gave would put parts below zero: refused by name.
    Exactly what was given still comes back."""
    from celerp.services.money import Booked, booked_shares

    parts = [Booked(Decimal("0.50"), 1, Decimal("0.10")), Booked(Decimal("0.50"), 1)]
    assert booked_shares(parts, Decimal("-0.10"), CUR) == [Decimal("-0.10"), Decimal(0)]
    with pytest.raises(ValueError, match="given"):
        booked_shares(parts, Decimal("-0.30"), CUR)
