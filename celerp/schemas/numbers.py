# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Number types shared by request bodies and event payloads (every first-party schema float is
FiniteFloat; tests/test_non_finite_numbers.py walks them)."""
from __future__ import annotations

from typing import Annotated

from fastapi import HTTPException
from pydantic import BeforeValidator, Field
from pydantic_core import PydanticCustomError

from celerp.services.money import MAX_AMOUNT, money_number, typed_float

_BOUND = float(MAX_AMOUNT)
# The error a figure no float keeps exactly reads as (error_body.validation_refusal names it).
UNKEPT = "amount_unkept"


def _as_typed(v):
    """A number sent as text, read through money's one reader (money.money_number) and kept as
    typed (money.typed_float); a JSON number's text is read so before the body reaches the schema.
    Text that is no money number ("12_50", "nan", "1e3", a full-width digit) is refused as the
    float refuses unparsable text."""
    if not isinstance(v, str):
        return v
    number = money_number(v)
    if number is None:
        raise PydanticCustomError("float_parsing", "Input should be a valid number, unable to parse string as a number")
    try:
        return typed_float(number)
    except HTTPException:  # money's refusal, read as this field's error
        raise PydanticCustomError(UNKEPT, "a float cannot keep this figure exactly") from None


# An amount, price, rate or quantity sent in a request (the text read first, so non-finite is
# refused as such before the bound is compared). JSON allows NaN and Infinity, which are
# never a real figure, and a figure past what the books store (money.MAX_AMOUNT) or one a float
# would change is none either, so they are refused as invalid input.
FiniteFloat = Annotated[float, Field(gt=-_BOUND, lt=_BOUND, allow_inf_nan=False), BeforeValidator(_as_typed)]

# A journal line's amount: finite and read as FiniteFloat reads it, with no ceiling here. The
# journal boundary (journal_accounts.normalize_journal_entry) holds every new line to
# money.MAX_AMOUNT and keeps a line copying a posted entry as it was posted (posted_copies), so
# an entry stored under an older ceiling can still be reversed, voided and posted again.
LineAmount = Annotated[float, Field(allow_inf_nan=False), BeforeValidator(_as_typed)]

# A quantity that must be more than nothing, such as how much of a component a run uses.
PositiveFloat = Annotated[float, Field(gt=0, lt=_BOUND, allow_inf_nan=False), BeforeValidator(_as_typed)]

# A count of whole things, such as pieces, sent in a request: text is read by money's one reader
# ("12_50" is refused, never read as 1250) and a figure that is not whole (2.5) is refused as an
# int refuses it, never rounded or cut to another count.
WholeCount = Annotated[int, Field(ge=0, lt=_BOUND), BeforeValidator(_as_typed)]
