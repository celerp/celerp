# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Pure landed-cost allocation engine (P3): value-basis, per-kind, each key's exact absolute share,
exact reconciliation."""

from __future__ import annotations

from decimal import Decimal

from celerp.services.landed_cost import allocate_landed_cost


def _landed_total(shares: dict[str, dict[str, Decimal]]) -> Decimal:
    return sum((v for kinds in shares.values() for v in kinds.values()), Decimal(0))


def test_value_basis_split():
    goods = [{"key": "A", "value": 100, "qty": 10}, {"key": "B", "value": 300, "qty": 3}]
    res = allocate_landed_cost(goods, [{"kind": "freight", "amount": 40}], "USD")
    # A gets 100/400 = 25%, B gets 75% -> A 10, B 30, as absolute amounts
    assert res["A"]["freight"] == Decimal("10.00")
    assert res["B"]["freight"] == Decimal("30.00")


def test_reconciles_to_pool_exactly_with_rounding():
    # 10 across 3 equal lines -> 3.33/3.33/3.34, sums to 10.00 exactly.
    goods = [{"key": k, "value": 100, "qty": 1} for k in ("A", "B", "C")]
    res = allocate_landed_cost(goods, [{"kind": "duty", "amount": 10}], "USD")
    assert _landed_total(res) == Decimal("10.00")


def test_multiple_kinds_independent():
    goods = [{"key": "A", "value": 100, "qty": 10}, {"key": "B", "value": 100, "qty": 10}]
    res = allocate_landed_cost(goods, [{"kind": "freight", "amount": 20}, {"kind": "duty", "amount": 10}], "USD")
    assert res["A"]["freight"] == Decimal("10.00") and res["A"]["duty"] == Decimal("5.00")


def test_zero_value_falls_back_to_quantity():
    goods = [{"key": "A", "value": 0, "qty": 3}, {"key": "B", "value": 0, "qty": 1}]
    res = allocate_landed_cost(goods, [{"kind": "freight", "amount": 8}], "USD")
    # by quantity: A 3/4 -> 6, B 1/4 -> 2
    assert res["A"]["freight"] == Decimal("6.00") and res["B"]["freight"] == Decimal("2.00")


def test_empty_inputs():
    assert allocate_landed_cost([], [{"kind": "freight", "amount": 10}], "USD") == {}
    goods = [{"key": "A", "value": 100, "qty": 1}]
    assert allocate_landed_cost(goods, [], "USD") == {"A": {}}


def test_three_decimal_currency_keeps_every_minor_unit():
    goods = [{"key": k, "value": 10, "qty": 1} for k in ("A", "B", "C")]
    res = allocate_landed_cost(goods, [{"kind": "freight", "amount": 1.234}], "KWD")
    assert sorted(res[k]["freight"] for k in res) == [Decimal("0.411"), Decimal("0.411"), Decimal("0.412")]
