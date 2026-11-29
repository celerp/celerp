# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Number types shared by request bodies and event payloads (every first-party schema float is
FiniteFloat; tests/test_non_finite_numbers.py walks them)."""
from __future__ import annotations

from typing import Annotated

from fastapi import HTTPException
from pydantic import BeforeValidator, Field, TypeAdapter, ValidationError
from pydantic_core import PydanticCustomError

from celerp.services.money import MAX_AMOUNT, typed_float

_BOUND = float(MAX_AMOUNT)
# The error a figure no float keeps exactly reads as (error_body.validation_refusal names it).
UNKEPT = "amount_unkept"


_FLOAT = TypeAdapter(float)


def _as_typed(v):
    """A number sent as text, read as typed (money.typed_float) once the float's own syntax takes
    it; a JSON number's text is read so before the body reaches the schema. Text the float
    refuses, such as a full-width digit, stays the float's to refuse."""
    if not isinstance(v, str):
        return v
    try:
        _FLOAT.validate_python(v)
    except ValidationError:
        return v
    try:
        return typed_float(v.strip())
    except HTTPException:  # money's refusal, read as this field's error
        raise PydanticCustomError(UNKEPT, "a float cannot keep this figure exactly") from None


# An amount, price, rate or quantity sent in a request (the text read first, so non-finite is
# refused as such before the bound is compared). JSON allows NaN and Infinity, which are
# never a real figure, and a figure past what the books store (money.MAX_AMOUNT) or one a float
# would change is none either, so they are refused as invalid input.
FiniteFloat = Annotated[float, Field(gt=-_BOUND, lt=_BOUND, allow_inf_nan=False), BeforeValidator(_as_typed)]

# A quantity that must be more than nothing, such as how much of a component a run uses.
PositiveFloat = Annotated[float, Field(gt=0, lt=_BOUND, allow_inf_nan=False), BeforeValidator(_as_typed)]
