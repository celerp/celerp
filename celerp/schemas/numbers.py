# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Number types shared by request bodies."""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated

from pydantic import Field

# An amount, price, rate or quantity sent in a request. JSON allows NaN and Infinity,
# which are never a real figure, so they are refused as invalid input.
FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]

# A quantity that must be more than nothing, such as how much of a component a run uses.
PositiveFloat = Annotated[float, Field(gt=0, allow_inf_nan=False)]

# The largest magnitude a received tax figure (a rate, an amount, a base, a term of an
# e-invoice) may have. Every real figure sits far inside it; past it a figure can no longer be
# rounded to a currency's places, so it is refused where it enters, naming the field.
MONEY_LIMIT = 10 ** 15


def within_money_limit(value: Decimal) -> bool:
    """Whether a received figure is a finite number no larger than MONEY_LIMIT either way."""
    return value.is_finite() and abs(value) <= MONEY_LIMIT


# A tax figure sent in a request: finite and within MONEY_LIMIT (within_money_limit).
MoneyFloat = Annotated[float, Field(allow_inf_nan=False, ge=-MONEY_LIMIT, le=MONEY_LIMIT)]
