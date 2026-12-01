# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Splitting a posted line over funds conserves every figure it posted: per account and
currency, what the parts move equals what the line moved, to the last decimal it states. A
split that could not conserve is refused, nothing written."""
from __future__ import annotations

from decimal import Decimal

import pytest
from fastapi import HTTPException

from celerp.services.journal_accounts import CONTROL, HEADER, fund_legs, require_conserved, split_lines_by_fund

_FUNDS = [("fund:a", Decimal(1)), ("fund:b", Decimal(1))]


def _fx(lines: list[dict], field: str) -> Decimal:
    return sum((Decimal(str(line.get(field) or 0)) for line in lines), Decimal(0))


def test_a_sub_cent_foreign_amount_split_over_two_funds_keeps_every_figure():
    entry = [{"account": "1010", "debit": 110.0, "fx_debit": 100.004, "fx_currency": "EUR"},
             {"account": "4000", "credit": 110.0, "fx_credit": 100.004, "fx_currency": "EUR"}]
    split = split_lines_by_fund(entry, _FUNDS, "USD")
    for account in ("1010", "4000"):
        legs = [line for line in split if line["account"] == account]
        assert _fx(legs, "fx_debit") + _fx(legs, "fx_credit") == Decimal("100.004")
        assert _fx(legs, "debit") + _fx(legs, "credit") == Decimal("110")


def test_the_balancing_figure_keeps_its_sub_cent_foreign_amount():
    entry = [{"account": "1200", "debit": 110.0, "fx_debit": 100.004, "fx_currency": "EUR"},
             {"account": "4000", "credit": 55.0},
             {"account": "4100", "credit": 55.0}]
    legs = fund_legs(entry, [CONTROL, {1: 1}, {2: 1}], {1: "fund:a", 2: "fund:b"}, None, "USD")
    control = [line for line in legs if line["account"] == "1200"]
    assert len(control) == 2 and _fx(control, "fx_debit") == Decimal("100.004")


def test_a_split_that_moves_an_account_differently_is_refused():
    before = [{"account": "1010", "debit": 10.0}, {"account": "4000", "credit": 10.0}]
    with pytest.raises(HTTPException) as refused:
        require_conserved(before, [{"account": "1010", "debit": 10.01}, {"account": "4000", "credit": 10.0}], "USD")
    assert refused.value.status_code == 422
    require_conserved(before, [{"account": "1010", "debit": 4.0}, {"account": "1010", "debit": 6.0},
                               {"account": "4000", "credit": 10.0}], "USD")
