# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The one money total is exact and the same in any order over every amount an earlier release
could store (its numeric columns had no bound): a set, the set reversed and the set shuffled
add to the same figure, the figure exact arithmetic gives."""
from __future__ import annotations

import random
from decimal import Decimal
from fractions import Fraction

import pytest

from celerp.services.money import money_total

OWNER_CASE = [Decimal("1E+28"), Decimal("1"), Decimal("-1E+28")]


def _exact(values) -> Fraction:
    return sum((Fraction(v) for v in values), Fraction(0))


def _historical(rng: random.Random) -> Decimal:
    digits = rng.randint(1, 45)
    places = rng.randint(0, min(digits, 12))
    n = rng.randrange(10 ** (digits - 1), 10 ** digits) * rng.choice((1, -1))
    return Decimal(n).scaleb(-places)


@pytest.mark.parametrize("seed", range(40))
def test_money_total_is_exact_in_any_order(seed):
    rng = random.Random(seed)
    values = OWNER_CASE if seed == 0 else [_historical(rng) for _ in range(rng.randint(2, 30))]
    shuffled = values[:]
    rng.shuffle(shuffled)
    totals = {money_total(v) for v in (values, values[::-1], shuffled)}
    assert len(totals) == 1 and Fraction(totals.pop()) == _exact(values), values


@pytest.mark.parametrize("currency", ["USD", "JPY", "KWD"])
def test_money_total_rounds_once_whatever_the_order(currency):
    values = [Decimal("1E+28"), Decimal("0.005"), Decimal("-1E+28"), Decimal("0.0049")]
    assert money_total(values, currency) == money_total(values[::-1], currency)
