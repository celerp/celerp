# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""An amount booked apart (lots, revenue accounts, funds, a bill's charge lines), taken back as a
running total in small steps, against an oracle written from the contract alone (exact fractions;
it never calls money.py): at every running total the parts sum to it, each part stands within its
reach of its contract figure (_reach: one minor unit up to four parts booked one way), no part ever
gives back what an earlier total gave it (a part booked the other way grows the other way), no part passes its booked value while the booked total
is not reached, a part named first (a linked line) holds its name up to its booked value, the
whole returns every part exactly, and the same total reached in any pieces lands on one state.

Ordinary largest-remainder rounding breaks the step rule: booked 5 / 3 / 1 cents, a running total
of 4 gives 2 / 1 / 1 and 5 gives 3 / 2 / 0, so the third part gives back a cent. The domain is
enumerated exhaustively over every running total, unit by unit, for up to three parts booked
between -2 and 6 minor units, with pins, for 4, 5 and 6 parts over smaller grids, over every
composition of the owner's 5 cents, and over random histories of up to 64 parts booked up to 10^9
minor units."""
from __future__ import annotations

import itertools
import math
import random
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


def _reach(booked: list[int]) -> Fraction:
    """How far a part may stray from its contract figure: the running split halves the parts and
    each halving rounds by at most half a minor unit, so a part strays by at most half a unit per
    halving above it, and at most one unit in all up to four parts (under one up to three). A
    scope booked one way halves ceil(log2 parts) times: ceil(log2 parts) / 2 beyond four parts. A
    scope booked both ways with a positive net first splits its running total between the side
    booked forward and the side booked back, then halves each side."""
    back = sum(b < 0 for b in booked)
    forward = len(booked) - back
    if not back:
        depth = math.ceil(math.log2(len(booked)))
    elif sum(booked) > 0:
        depth = 1 + math.ceil(math.log2(max(forward, back)))
    else:
        depth = math.ceil(math.log2(forward))
    return max(Fraction(1), Fraction(depth, 2))


def _check_state(booked: list[int], pins: list[int], total: int, held: list[int], where: str) -> None:
    """One running state against the contract, its reach and the ceilings."""
    for h, c in zip(held, _contract(booked, pins, total)):
        assert abs(h - c) < 1 if len(booked) <= 3 else abs(h - c) <= _reach(booked), \
            f"{where} strays past {_reach(booked)} from {c}"
    if total <= _budget(booked):
        assert all(abs(h) <= abs(b) and h * b >= 0 for h, b in zip(held, booked)), f"{where} passes a ceiling"
        assert all(h >= min(p, b) for h, p, b in zip(held, pins, booked) if b > 0), f"{where} drops a pin"
    if total == _budget(booked) and sum(booked) > 0:
        assert held == booked, f"{where} at the whole"


def _check_steps(booked: list[int], walk: list[list[int]]) -> None:
    for before, after in zip(walk, walk[1:]):
        assert all(b * (y - x) >= 0 for x, y, b in zip(before, after, booked) if b), \
            f"booked {booked}: {before} -> {after} gives a unit back"


def _check_walk(booked: list[int], pins: list[int]) -> None:
    """Every running total from the pins to past the budget, one cent at a time, against the
    contract, the step rule, the ceilings and one take of the same total."""
    start, end = sum(pins), _budget(booked) + 2
    walk = _state(booked, pins, [start] + [1] * (end - start))
    for total, held in zip(range(start, end + 1), walk):
        where = f"booked {booked} pins {pins} at {total}: {held}"
        _check_state(booked, pins, total, held, where)
        assert _state(booked, pins, [total])[-1] == held, f"{where} differs from one take"
    _check_steps(booked, walk)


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


@pytest.mark.parametrize("parts, low, high, first", [(parts, low, high, first)
                                                     for parts, low, high in [(4, -1, 6), (5, -1, 3), (6, -1, 2)]
                                                     for first in range(low, high + 1)])
def test_every_booking_of_more_parts_walks_within_its_reach(parts, low, high, first):
    """Every booking of 4 parts from -1 to 6 units, of 5 parts from -1 to 3 and of 6 parts from -1
    to 2 (one case per first part), unpinned and with a unit named on each part booked forward."""
    for rest in itertools.product(range(low, high + 1), repeat=parts - 1):
        booked = [first, *rest]
        if any(b > 0 for b in booked):
            _check_walk(booked, [0] * parts)
            _check_walk(booked, [min(b, 1) if b > 0 else 0 for b in booked])


@pytest.mark.parametrize("booked", [[1, 6, 1, 1, 5], [-1, 2, 2, 6], [7, 1, 1, 1, 1, 9], [13, 2, 5, 3, 11]])
def test_larger_bookings_of_many_parts_walk_within_their_reach(booked):
    """Five parts booked 1 / 6 / 1 / 1 / 5 at a running total of 9 leave the last part 1.21 units
    short of its exact 3.21: within the reach of five parts (1.5), as the halving bounds it."""
    _check_walk(booked, [0] * len(booked))
    _check_walk(booked, [min(b, 1) if b > 0 else 0 for b in booked])


@pytest.mark.parametrize("seed", range(8))
def test_random_histories_of_up_to_64_parts_stay_within_their_reach(seed):
    """Random bookings of 1 to 64 parts up to 10^9 minor units, some booked the other way, some
    parts named, taken in random pieces to past the whole: every state within its reach and the
    ceilings, no part giving a unit back, and each state the one a single take of its total lands on."""
    rng = random.Random(seed)
    for _ in range(25):
        n = rng.randint(1, 64)
        top = rng.choice([10, 10**4, 10**6, 10**9])
        booked = [rng.randint(0, top) for _ in range(n)]
        if rng.random() < 0.4:
            for i in rng.sample(range(n), rng.randint(1, max(1, n // 2))):
                booked[i] = -rng.randint(1, top)
        if not any(b > 0 for b in booked):
            booked[0] = top
        pins = [rng.randint(0, b) if b > 0 and rng.random() < 0.2 else 0 for b in booked]
        start = sum(pins)
        end = max(start, _budget(booked)) + rng.randint(1, top)
        cuts = sorted(rng.sample(range(start + 1, end + 1), min(6, end - start)))
        totals = [start, *cuts]
        walk = _state(booked, pins, [start] + [b - a for a, b in zip(totals, totals[1:])])
        for total, held in zip(totals, walk):
            where = f"seed {seed} booked {booked} pins {pins} at {total}: {held}"
            _check_state(booked, pins, total, held, where)
            assert _state(booked, pins, [total])[-1] == held, f"{where} differs from one take"
        _check_steps(booked, walk)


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
