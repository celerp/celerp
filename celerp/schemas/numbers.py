# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Number types shared by request bodies and event payloads (every first-party schema float is
FiniteFloat; tests/test_non_finite_numbers.py walks them)."""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated

from fastapi import HTTPException
from pydantic import BeforeValidator, Field
from pydantic_core import PydanticCustomError

from celerp.services.money import MAX_AMOUNT, money_number, to_decimal, to_float, typed_float

_BOUND = to_float(MAX_AMOUNT)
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


def _as_exact(v):
    """A figure sent as text (read by money.money_number) or as a number (money.to_decimal), kept
    as the Decimal it states with no float step; text that is no money number is refused as
    _as_typed refuses it."""
    if isinstance(v, str):
        number = money_number(v)
        if number is None:
            raise PydanticCustomError("decimal_parsing", "Input should be a valid decimal")
        return number
    return to_decimal(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v


# A figure the books hold as a sum of stored amounts, such as a bank's statement balance, which
# need not be one a float keeps (two lines of 450,000,000,000,000.06 hold 900,000,000,000,000.12):
# read exactly, finite and below money.MAX_AMOUNT, and stored in an exact column. A JSON number
# token is still read as a float keeps it (middleware), so such a figure is sent as text.
ExactAmount = Annotated[Decimal, Field(gt=-MAX_AMOUNT, lt=MAX_AMOUNT, allow_inf_nan=False), BeforeValidator(_as_exact)]

# A journal line's amount or exchange rate: finite and read as FiniteFloat reads it, with no
# ceiling here. The journal boundary (journal_accounts.normalize_journal_entry) judges every new
# line, its amounts against money.MAX_AMOUNT and its rate, typed or implied by its amounts, by
# money.checked_exchange_rate, after any rate is derived; a line copying a posted entry is kept
# as it was posted (posted_copies). So an entry the boundary accepted, or stored under an older
# rule, can always be reversed, voided and posted again, here and in a connected company's books
# (peer_journals._Line carries a line between companies as LineFigure). An event field that
# copies a figure out of stored history (a reversal, deletion, undo, a figure kept as it was, a
# value before a change) is LineFigure too: what it copies stands whatever bound held when it
# came in, so it can always be undone. A field carrying a new figure stays FiniteFloat, and a
# figure worked out for one is judged by money.to_stored_float.
LineFigure = Annotated[float, Field(allow_inf_nan=False), BeforeValidator(_as_typed)]

# A quantity that must be more than nothing, such as how much of a component a run uses.
PositiveFloat = Annotated[float, Field(gt=0, lt=_BOUND, allow_inf_nan=False), BeforeValidator(_as_typed)]

# A count of whole things, such as pieces, sent in a request: text is read by money's one reader
# ("12_50" is refused, never read as 1250) and a figure that is not whole (2.5) is refused as an
# int refuses it, never rounded or cut to another count.
WholeCount = Annotated[int, Field(ge=0, lt=_BOUND), BeforeValidator(_as_typed)]

# The largest magnitude a received tax figure (a rate, an amount, a base, a term of an
# e-invoice) may have. Every real figure sits far inside it; past it a figure can no longer be
# rounded to a currency's places, so it is refused where it enters, naming the field.
MONEY_LIMIT = 10 ** 15


def within_money_limit(value: Decimal) -> bool:
    """Whether a received figure is a finite number no larger than MONEY_LIMIT either way."""
    return value.is_finite() and abs(value) <= MONEY_LIMIT


# A tax figure sent in a request: finite and within MONEY_LIMIT (within_money_limit).
MoneyFloat = Annotated[float, Field(allow_inf_nan=False, ge=-MONEY_LIMIT, le=MONEY_LIMIT)]
# The largest whole numbers a 4-byte (Integer) and an 8-byte (BigInteger) column store.
# A larger number can name nothing stored, so it is refused as invalid input rather than
# reaching the database.
INTEGER_MAX = 2**31 - 1
BIGINTEGER_MAX = 2**63 - 1

# A count of at least one stored in an Integer column, such as the times Stripe put a
# refund through.
Count = Annotated[int, Field(ge=1, le=INTEGER_MAX)]
