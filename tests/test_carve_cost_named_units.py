# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""carve_cost with named units: units of the lot that carry their own booked cost.

The part's other units take their quantity share of what the lot carries beyond the named
units, signed, as running shares (money.received_share), so goods going back to a supplier in
parts sum to exactly what the lot carried beyond its bill's own goods. Without named units the
lot's division is unchanged.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from celerp_inventory.services import carve_cost


# (currency, lot units, lot goods cost, named units, named cost, part units, part's goods cost):
# half ties go to the part (half up), and a negative correction beyond the named goods is shared
# as it stands, never a unit off.
@pytest.mark.parametrize("cur, qty, basis, n_units, n_cost, part, expected", [
    ("USD", 5, "10.05", 3, "10.00", 1, "0.03"),
    ("USD", 4, "11.01", 2, "10.00", 1, "0.51"),
    ("JPY", 4, "1005", 2, "1000", 1, "3"),
    ("USD", 5, "0.00", 2, "10.00", 1, "-3.33"),
    ("USD", 4, "9.95", 2, "10.00", 1, "-0.03"),
    ("JPY", 5, "993", 2, "1000", 2, "-5"),
    ("USD", 5, "110.00", 2, "10.00", 1, "33.33"),
], ids=["half-tie-cents", "half-tie-odd-cent", "half-tie-yen", "negative-thirds", "negative-half-tie",
        "negative-yen", "positive-thirds"])
def test_named_units_take_their_running_share_of_what_the_lot_carries_beyond_them(
        cur, qty, basis, n_units, n_cost, part, expected):
    carve = carve_cost({"quantity": qty, "cost_base": float(basis)}, part, cur,
                       named_units=(Decimal(n_units), Decimal(n_cost)))
    assert Decimal(str(carve.part_goods)) == Decimal(expected)
    assert Decimal(str(carve.rest_goods)) == Decimal(basis) - Decimal(expected)


def test_named_units_returned_in_parts_sum_to_what_the_lot_carries_beyond_them():
    """Three returns of one unit each from a lot of 3 other units carrying -10.00 beyond its bill's goods."""
    state = {"quantity": 5, "cost_base": 0.0}
    named_units = (Decimal(2), Decimal("10.00"))
    parts = [Decimal(str(carve_cost(state, k, "USD", named_units=named_units).part_goods)) for k in (1, 2, 3)]
    assert [parts[0], parts[1] - parts[0], parts[2] - parts[1]] == [Decimal("-3.33"), Decimal("-3.34"), Decimal("-3.33")]


# Without named units the existing division stands for every current caller (split, count,
# consumption): the lot keeps its largest-remainder cent share and a cost under a cent rounded up
# leaves the lot a cent less.
@pytest.mark.parametrize("cur, qty, basis, part, part_goods, rest_goods", [
    ("USD", 2, "0.05", 1, "0.02", "0.03"),
    ("USD", 2, "1.01", 1, "0.50", "0.51"),
    ("JPY", 2, "5", 1, "2", "3"),
    ("USD", 3, "-10.00", 1, "-3.32", "-6.68"),
    ("USD", 2, "-0.05", 1, "-0.01", "-0.04"),
    ("JPY", 3, "-7", 2, "-4", "-3"),
    ("USD", 3, "100.00", 1, "33.33", "66.67"),
])
def test_without_named_units_the_division_is_unchanged(cur, qty, basis, part, part_goods, rest_goods):
    carve = carve_cost({"quantity": qty, "cost_base": float(basis)}, part, cur)
    assert (Decimal(str(carve.part_goods)), Decimal(str(carve.rest_goods))) == (Decimal(part_goods), Decimal(rest_goods))
