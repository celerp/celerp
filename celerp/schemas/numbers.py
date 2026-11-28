# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Number types shared by request bodies and event payloads (every first-party schema float is
FiniteFloat; tests/test_non_finite_numbers.py walks them)."""
from __future__ import annotations

from typing import Annotated

from pydantic import Field

from celerp.services.money import MAX_AMOUNT

_BOUND = float(MAX_AMOUNT)

# An amount, price, rate or quantity sent in a request. JSON allows NaN and Infinity, which are
# never a real figure, and a figure past what the books store (money.MAX_AMOUNT) is none either,
# so they are refused as invalid input.
FiniteFloat = Annotated[float, Field(gt=-_BOUND, lt=_BOUND, allow_inf_nan=False)]

# A quantity that must be more than nothing, such as how much of a component a run uses.
PositiveFloat = Annotated[float, Field(gt=0, lt=_BOUND, allow_inf_nan=False)]
