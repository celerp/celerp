# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Number types shared by request bodies."""
from __future__ import annotations

from typing import Annotated

from pydantic import Field

# An amount, price, rate or quantity sent in a request. JSON allows NaN and Infinity,
# which are never a real figure, so they are refused as invalid input.
FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]

# A quantity that must be more than nothing, such as how much of a component a run uses.
PositiveFloat = Annotated[float, Field(gt=0, allow_inf_nan=False)]

# The largest whole numbers a 4-byte (Integer) and an 8-byte (BigInteger) column store.
# A larger number can name nothing stored, so it is refused as invalid input rather than
# reaching the database.
INTEGER_MAX = 2**31 - 1
BIGINTEGER_MAX = 2**63 - 1

# A count of at least one stored in an Integer column, such as the times Stripe put a
# refund through.
Count = Annotated[int, Field(ge=1, le=INTEGER_MAX)]
