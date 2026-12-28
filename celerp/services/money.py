# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Canonical monetary arithmetic for Celerp.

All monetary computations must go through this module.
Never use raw float arithmetic for money. Never call round(x, 2) on money.

Usage pattern:
    from celerp.services.money import round_money, to_decimal, to_stored_float

    line_total = round_money(to_decimal(qty) * to_decimal(price), currency)
    data["line_total"] = to_stored_float(line_total)
"""
from __future__ import annotations

import functools
import math
import re
import sys
from collections.abc import Awaitable, Callable, Hashable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from fractions import Fraction
from decimal import Context, Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP, getcontext
from typing import NamedTuple, TypeVar, Union

# ISO 4217 minor units (the digits after the point) of every currency that does not use 2,
# as ISO 4217 states them. All other currencies use DEFAULT_DP.
CURRENCY_DP: dict[str, int] = {
    # 0 decimal places
    "BIF": 0, "CLP": 0, "DJF": 0, "GNF": 0, "ISK": 0, "JPY": 0, "KMF": 0, "KRW": 0, "PYG": 0,
    "RWF": 0, "UGX": 0, "VND": 0, "VUV": 0, "XAF": 0, "XOF": 0, "XPF": 0,
    # 3 decimal places
    "BHD": 3, "IQD": 3, "JOD": 3, "KWD": 3, "LYD": 3, "OMR": 3, "TND": 3,
    # 4 decimal places: Chile's unidad de fomento, a unit of account rates are quoted in
    "CLF": 4,
}
DEFAULT_DP: int = 2
# The places of every minor unit, finest last: a stored cost keeps each (round_basis).
_MINOR_UNITS: tuple[int, ...] = tuple(sorted({DEFAULT_DP, *CURRENCY_DP.values()}))

_MoneyInput = Union[float, str, int, Decimal, None]


# Inventory cost basis is internal state, not money: it keeps this precision and becomes
# money (round_money) only where it leaves as an amount, such as a journal line or a total.
BASIS_DP: int = 10


# The books' currency of the company whose new event is being projected (live_write), None on a
# replay of stored history: round_basis(refuse="live") refuses on the first and keeps on the second.
_LIVE_WRITE: ContextVar[tuple[int, ...] | None] = ContextVar("live_write", default=None)


@contextmanager
def live_write(books: str | None) -> Iterator[None]:
    """The scope of a new event's projection (ProjectionEngine.apply_event) for a company keeping
    its books in ``books`` (None: no company known, so the minor unit of every currency): every lot
    value the projection forms in it (round_basis with refuse="live") is checked exactly as
    computed, before it becomes the stored float. Replay (rebuild, restore) runs outside it and
    keeps the history it was given."""
    token = _LIVE_WRITE.set(_MINOR_UNITS if books is None else (currency_dp(books),))
    try:
        yield
    finally:
        _LIVE_WRITE.reset(token)


# Set while an operation works only from figures the books already hold: a projection folding a
# ledger entry (ProjectionEngine.replay), whose amounts sum figures that each passed their input
# boundary or were stored by a release with its own bound, or the reversal of a stored payment.
# The ceiling (MAX_AMOUNT) judges new amounts where they come in, so it is not applied in it.
_T = TypeVar("_T")
_HELD: ContextVar[bool] = ContextVar("held", default=False)


@contextmanager
def held() -> Iterator[None]:
    """The scope of an operation that works only from figures the books already hold (no
    amount comes in): what it works out is kept whatever its size (to_stored_float,
    money_value), still refused when it is not finite or a float would not keep it."""
    token = _HELD.set(True)
    try:
        yield
    finally:
        _HELD.reset(token)


def holding(operation: Callable[..., Awaitable[_T]]) -> Callable[..., Awaitable[_T]]:
    """``operation`` (async, such as a route) run in held()."""
    @functools.wraps(operation)
    async def run(*args, **kwargs) -> _T:
        with held():
            return await operation(*args, **kwargs)
    return run


def _past_ceiling(d: Decimal) -> bool:
    """A new amount at or past MAX_AMOUNT; never one an operation in held() works out."""
    return not _HELD.get() and d.copy_abs() >= MAX_AMOUNT


def round_basis(v: _MoneyInput, *, refuse: bool | str = True) -> float:
    """An internal cost basis rounded to BASIS_DP as a Decimal (round_places), then the float
    that stores it: the value is never made a float before it is rounded. The one storage
    check of a cost the books carry: the float must keep the figure to the minor unit of every
    currency, so a lot's value never changes by a cent on its way into storage and the journal
    booked beside it stays equal to the stock. A figure it would not keep (more significant
    digits than a float holds) is refused by name (unstorable_refusal), never stored short.
    The check judges ``v`` exactly as computed (a unit cost times a quantity, a share of a
    lot's cost), never a figure already converted.

    A lot's value is kept in the books' currency, so the float must keep that currency's minor
    unit: the company's whose event is projected (live_write), else the company the request acts
    in (REQUEST_COMPANY_SETTINGS); with neither known, the finest minor unit of any currency.

    ``refuse="live"`` is a lot value a projection forms from other figures (a goods basis from
    a unit cost, the share of a cost that units keep): checked on a live write (live_write),
    kept as it comes on a replay of stored history. ``refuse=False`` rounds without the check,
    for a figure that is no stored value of a lot: a unit cost or quantity worked out from one,
    a figure shown, and a total the projection adds from stored parts (the live write judges
    that sum: lot_origin.value_boundary)."""
    d = round_places(v, BASIS_DP)
    stored = float(d)
    if refuse == "live":
        refuse = _LIVE_WRITE.get() is not None
    if refuse and d.is_finite() and (back := to_decimal(stored)) != d and any(
            round_places(back, p) != round_places(d, p) for p in _stored_places()):
        raise unstorable_refusal(d.normalize(), "field.cost_total")
    return stored


def _stored_places() -> tuple[int, ...]:
    """The places a stored lot value must keep (round_basis): the minor unit of the books' currency
    of the company being written, or every currency's when no company is known."""
    from celerp.accounting_roles import REQUEST_COMPANY_SETTINGS  # imports fastapi

    if (places := _LIVE_WRITE.get()) is not None:
        return places
    settings = REQUEST_COMPANY_SETTINGS.get()
    return _MINOR_UNITS if settings is None else (currency_dp(books_currency(settings)),)


# Every amount is stored as a JSON float. A float keeps any decimal of up to MONEY_DIGITS significant
# digits exactly, and some longer ones. to_stored_float is the one storage check: an amount is
# stored when it is a finite number below MAX_AMOUNT that the float reads back as exactly; anything
# else is refused, never stored short. A typed amount reaches it as typed (typed_float reads a
# request's numbers from their text), a computed one rounded to its currency (round_money), so
# neither is changed on the way in. Rounding (round_money) and reading never refuse: a total or
# balance of stored amounts is shown whatever its size. Request bodies take their bound from here
# (celerp.schemas.numbers).
MONEY_DIGITS: int = 15
MAX_AMOUNT: Decimal = Decimal(10) ** MONEY_DIGITS


def unstorable_refusal(shown: _MoneyInput, what: str | tuple[str, dict] | None = None):
    """The refusal of an amount the books cannot store. A figure entered is named as entered
    (``shown``); a figure Celerp worked out is named by ``what``, its label (a catalog key, or a
    key and its params) beside the figure. The reason given is the one that holds: past
    MAX_AMOUNT, or more significant digits than a float keeps (an amount of up to MONEY_DIGITS
    is always kept, so that reason only ever stands beside a longer figure). Not a number at
    all is invalid input."""
    from celerp.accounting_roles import catalog_refusal, refused  # imports ui.i18n, which reads prices

    d = money_number(shown) if isinstance(shown, str) else to_decimal(shown)
    if d is None or not d.is_finite():
        return refused(422, "error.invalid_input")
    past = d.copy_abs() >= MAX_AMOUNT
    reason = {"bound": format(MAX_AMOUNT, "f")} if past else {"digits": MONEY_DIGITS}
    if what is None:
        return refused(422, "money.err_amount_too_large" if past else "money.err_amount_unstorable",
                       amount=figure_text(d), **reason)
    key, params = (what, {}) if isinstance(what, str) else what
    return refused(422, "money.err_total_too_large" if past else "money.err_total_unstorable",
                   what=catalog_refusal(key, **params), amount=figure_text(d), **reason)


# How long a refused figure is written out. Written in plain digits, a short exponent text
# (1e999999999) is a billion characters, so a figure past this many places either side of the
# point, or with more digits than this, is written in exponent form instead.
_SHOWN = 2 * MONEY_DIGITS


def figure_text(v: _MoneyInput) -> str:
    """A figure exactly as it is, as a refusal names it and a file writes it: in plain digits when
    it is within _SHOWN places of the point and digits, else in exponent form with its first
    MONEY_DIGITS digits ("..." when any digit after them is not zero), never spelled out."""
    d = to_decimal(v)
    sign, digits, _ = d.as_tuple()
    if not d.is_finite() or (-_SHOWN <= d.adjusted() < _SHOWN and len(digits) <= _SHOWN):
        return format(d, "f")
    lead = "".join(str(digit) for digit in digits[:MONEY_DIGITS]).rstrip("0") or "0"
    cut = "..." if any(digits[MONEY_DIGITS:]) else ""
    point = "." if len(lead) > 1 else ""
    return f"{'-' if sign else ''}{lead[0]}{point}{lead[1:]}{cut}E{d.adjusted():+d}"


def round_places(v: _MoneyInput, places: int) -> Decimal:
    """``d`` rounded HALF_UP to ``places`` decimals, exactly at any size: the decimal context
    holds 28 digits, so the product of two amounts near MAX_AMOUNT (about 1e30) could not be
    quantized to cents and raised InvalidOperation. Rounding widens to the digits the result
    needs, so every finite figure a stored float holds (any figure an earlier release could
    write) rounds. A figure past the largest float (only text that was never a stored amount)
    raises InvalidOperation: readers count it as not a number, and it is never written out. A
    figure that is not finite keeps the decimal rule: NaN stays NaN, an infinity raises
    InvalidOperation."""
    d = to_decimal(v)
    digits = d.adjusted() + 1 + places
    if d.is_finite() and d.adjusted() > sys.float_info.max_10_exp:
        raise InvalidOperation(f"{figure_text(d)} is past every figure a stored float holds")
    return d.quantize(Decimal(10) ** -places, rounding=ROUND_HALF_UP,
                      context=Context(prec=max(getcontext().prec, digits + 1)))


def currency_dp(currency: str) -> int:
    """Return ISO 4217 decimal places for a currency code. Unknown codes default to 2."""
    return CURRENCY_DP.get(currency.upper(), DEFAULT_DP) if isinstance(currency, str) else DEFAULT_DP


def to_decimal(v: _MoneyInput, *, tolerant: bool = False) -> Decimal | None:
    """Safely coerce any numeric input to Decimal: the one reader of a money value.

    Always use str() conversion for float inputs to avoid IEEE 754 representation
    errors (e.g. Decimal(38.6) produces 38.5999999... but Decimal('38.6') is exact).
    A missing or blank amount (None, "") reads as zero.

    ``tolerant`` reads a stored value of any age that may be no number at all: None when it is
    none (None, a bool, text that is no MONEY_NUMBER, a value that is no number type, or a
    figure that is not finite), never an error.
    """
    if tolerant:
        if isinstance(v, bool) or not isinstance(v, (str, int, float, Decimal)):
            return None
        try:
            d = money_number(v) if isinstance(v, str) else to_decimal(v)
        except (ArithmeticError, TypeError, ValueError):
            return None
        return d if d is not None and d.is_finite() else None
    if isinstance(v, Decimal):
        return v
    if not v:
        return Decimal(0)
    return Decimal(str(v))


def to_float(v: _MoneyInput, *, tolerant: bool = False) -> float | None:
    """A money value as a float, for showing it or handing it to code that works in floats: the
    one place a money value becomes a float outside storage (to_stored_float stores one). Never
    work money out in the floats it returns; that is to_decimal's.

    It reads like float(), raising TypeError or ValueError on what is no number. ``tolerant``
    reads like to_decimal's tolerant mode: None for no number, and for a figure past the float
    range."""
    if not tolerant:
        return float(v)
    d = to_decimal(v, tolerant=True)
    f = None if d is None else float(d)
    return f if f is not None and math.isfinite(f) else None


def round_money(v: _MoneyInput, currency: str) -> Decimal:
    """Round to currency decimal places using HALF_UP.

    This is the only function allowed to round monetary values.
    Call at every computation boundary before storing.

    It rounds whatever it is given: whether the result can be stored is to_stored_float's
    check, made where it is stored. A value that is not a number cannot be rounded and is
    refused like an amount that cannot be stored.
    """
    d = to_decimal(v)
    if not d.is_finite():
        raise unstorable_refusal(v)
    return round_places(d, currency_dp(currency))


def money_total(values: Iterable[_MoneyInput], currency: str | None = None) -> Decimal:
    """The one sum of amounts: each read exactly (to_decimal), added as Decimals, and rounded
    once to ``currency`` when one is given. Every total, balance and difference of stored
    amounts is taken here, never as a sum of floats or of separately rounded parts, so two
    readers of the same rows always show the same figure.

    The sum is exact in any order at any size an earlier release could store: it is added in a
    context holding every digit from the largest operand's first to the smallest one's last (the
    ambient context holds 28, so 1E+28 + 1 - 1E+28 came to 0 or 1 by order)."""
    ds = [to_decimal(v) for v in values]
    finite = [d for d in ds if d.is_finite()]
    digits = max((d.adjusted() for d in finite), default=0) - min((d.as_tuple().exponent for d in finite), default=0)
    exact = Context(prec=max(getcontext().prec, digits + len(str(len(ds))) + 2))
    total = Decimal(0)
    for d in ds:
        total = exact.add(total, d)
    return total if currency is None else round_money(total, currency)


def money_net(debit: _MoneyInput, credit: _MoneyInput) -> Decimal:
    """``debit`` less ``credit``, exact at any size as money_total adds (the credit negated
    exactly): the one signed difference of stored amounts, so a line's net or a change in what
    an account holds is never cut to the ambient 28 digits (1E+30 less 1 came to 1E+30)."""
    return money_total((debit, to_decimal(credit).copy_negate()))


def settling_rest(open_: _MoneyInput, converted: _MoneyInput, parts: int, still_owed: bool, currency: str) -> Decimal:
    """What a payment of a foreign document clears beyond (or, below 0, short of) its own
    ``converted`` amount, in the books' ``currency``. Each of a document's ``parts`` payments (this
    one included) converts on its own, so their cents may not add up to the balance it posted: none
    clears more than the ``open_`` balance, and the one after which nothing is ``still_owed`` takes
    all of it. 0 where the difference is more than that rounding: half a unit of the books'
    currency for the document and for each part."""
    rest = money_net(open_, converted)
    most = Decimal(1).scaleb(-currency_dp(currency)) * (parts + 1) / 2
    return Decimal(0) if abs(rest) > most or (rest > 0 and still_owed) else rest


def money_value(value: _MoneyInput, currency: str, *, zero_ok: bool = False) -> Decimal:
    """An amount typed at a money door (a bank's opening balance, a transfer, a payment, a
    fund movement) as money in ``currency``: refused when it is zero (unless ``zero_ok``),
    larger than the books can hold, or finer than the currency's minor unit, never rounded
    into another figure. Handed back at the currency's places, as round_money gives it."""
    from fastapi import HTTPException

    from celerp.accounting_roles import catalog_refusal

    amount = to_decimal(value)
    if not amount.is_finite():
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "acct.err_not_a_number", where=catalog_refusal("label.amount"), value=str(value)))
    if _past_ceiling(amount):
        raise HTTPException(status_code=422, detail=catalog_refusal("acct.err_amount_too_large"))
    if amount == 0 and not zero_ok:
        raise HTTPException(status_code=422, detail=catalog_refusal("acct.err_amount_zero"))
    kept = round_money(amount, currency)
    if kept != amount:
        raise HTTPException(status_code=422, detail=catalog_refusal("acct.err_amount_minor_unit", currency=currency))
    return kept


def money_text(v: _MoneyInput, currency: str | None) -> str:
    """An amount as stored and as an API answers it: rounded once to ``currency``'s precision,
    in plain digits, exact at any size (a JSON float would lose the cents above about 9e13)."""
    return format(round_money(v, currency), "f")


def money_display(v: _MoneyInput, currency: str | None) -> str:
    """An amount as a screen or a notice shows it: money_text grouped in thousands (1,234.50)."""
    return format(round_money(v, currency), ",f")


def _float_keeps(d: Decimal) -> bool:
    """Whether the float of ``d`` reads back (to_decimal) as exactly ``d``."""
    return Decimal(repr(float(d))) == d


# A typed money figure once its currency marks are removed: digits grouped in threes by commas or
# by spaces (one separator throughout), or not grouped, with a point decimal ("7." and ".5" too),
# optionally negative. A decimal comma ("12,50", "1.234,56") or any other grouping ("12 50") is
# not this shape, so it is never read as another number. Digits are ASCII only: a full-width,
# Thai or Arabic-Indic digit is refused, never read as the figure it resembles.
MONEY_NUMBER = re.compile(r"-?\s*(?:(?:[0-9]{1,3}([,\s])[0-9]{3}(?:\1[0-9]{3})*|[0-9]+)(?:\.[0-9]*)?|\.[0-9]+)")


def money_number(text: str) -> Decimal | None:
    """The figure a money text states (its grouping dropped), or None when it is not a
    MONEY_NUMBER: the caller refuses it naming its cell or field."""
    s = text.strip()
    return Decimal(re.sub(r"[,\s]", "", s)) if MONEY_NUMBER.fullmatch(s) else None


def typed_float(text: str | Decimal) -> float:
    """A number as the float that keeps it: a JSON number token (the JSON grammar judged its text)
    or the figure money_number read from typed text, never raw typed text itself. A figure no
    float reads back as exactly, or one that is not finite (a NaN or Infinity token), is refused
    naming it, never changed on the way in."""
    d = Decimal(text)
    if not d.is_finite() or not _float_keeps(d):
        raise unstorable_refusal(d)
    return float(d)


def to_stored_float(v: Decimal, shown: _MoneyInput = None, what: str | tuple[str, dict] = "label.amount", *,
                    posted: bool = False) -> float:
    """Convert an amount to float for JSON storage: the one storage check.

    Call it on a typed amount as typed or on a computed amount rounded by round_money(). The
    explicit wrapper makes every storage boundary searchable in code. A value that is not finite,
    not below MAX_AMOUNT, or that the float would not read back as exactly is refused: a typed
    amount naming ``shown`` (the figure as entered, when ``v`` was converted from it), a computed
    one naming ``v`` with ``what`` it is (unstorable_refusal). The ceiling judges new amounts at
    their input boundary: a *posted* one (a line copying a posted entry,
    journal_accounts.posted_copies) and one worked out from held figures only (held) are kept
    as stored, whatever the ceiling was when their figures came in.
    """
    d = to_decimal(v)
    if not d.is_finite() or (not posted and _past_ceiling(d)) or not _float_keeps(d):
        raise unstorable_refusal(v, what) if shown is None else unstorable_refusal(shown)
    return float(d)


def check_typed_amount(v: _MoneyInput) -> None:
    """A figure a write takes in as typed (a number, or text money_number reads) held to the one
    storage check (to_stored_float): one past MAX_AMOUNT, or one no float keeps exactly, is
    refused naming it, so nothing is stored. A value that is no number is left to the caller's
    own check of its field."""
    if (d := to_decimal(v, tolerant=True)) is not None:
        to_stored_float(d, v)


def stored_parts(v: _MoneyInput, what: str | tuple[str, dict] = "label.amount") -> list[float]:
    """An amount as the stored floats that together hold it exactly: itself when a float keeps
    it (to_stored_float), else its whole units and its fraction, each a figure a float keeps.
    A sum of keepable amounts (two lots' costs) need not be keepable itself; written as these
    parts it is posted to its last unit instead of refused. Anything to_stored_float refuses
    for another reason (not finite, not below MAX_AMOUNT) is still refused."""
    d = to_decimal(v)
    if not d.is_finite() or d.copy_abs() >= MAX_AMOUNT or _float_keeps(d):
        return [to_stored_float(d, what=what)]
    whole = d.to_integral_value(rounding=ROUND_DOWN)
    return [to_stored_float(part, what=what) for part in (whole, d - whole) if part]


# A journal line's sides, and its amount keys: the books' own (``debit``) and its own
# currency's (``fx_debit``), as one (debit, credit) pair per prefix and all four together.
SIDES = ("debit", "credit")
# The field naming the currency code of a figure, in Celerp records and Stripe objects alike.
CURRENCY = "currency"
AMOUNT_PREFIXES = ("", "fx_")
SIDE_PAIRS = tuple(tuple(prefix + side for side in SIDES) for prefix in AMOUNT_PREFIXES)
LINE_AMOUNT_KEYS = tuple(key for pair in SIDE_PAIRS for key in pair)


def line_moves(line: dict) -> bool:
    """Whether a journal line moves money. A line is empty only when its books-currency
    and its foreign amounts are all zero: a foreign amount too small to show in the
    books' currency (VND 100 at USD 0.000039) still moves that much of its currency."""
    return any(to_decimal(line.get(key) or 0) for key in LINE_AMOUNT_KEYS)


def line_sides(line: Mapping) -> list[Mapping]:
    """A posted journal line as the lines that move what it moved, each amount on its own side.
    An older release's batch import could store a signed amount (a credit as a negative debit);
    such a pair, in the books' currency or the line's own, is read as its net on the side it
    falls, so a copy of it (a reversal, a void, a fund change, a sync) moves exactly what it
    posted. When a net is not an amount a stored float keeps (two stored figures can add to
    one it does not), the line is kept as its two legs instead, the debit's and the credit's,
    each a figure that was stored, so nothing it moved is rounded or refused. A line with no
    negative amount is returned as it is."""
    signed = [prefix for prefix in AMOUNT_PREFIXES
              if to_decimal(line.get(prefix + "debit") or 0) < 0 or to_decimal(line.get(prefix + "credit") or 0) < 0]
    if not signed:
        return [line]
    nets = {prefix: money_net(line.get(prefix + "debit"), line.get(prefix + "credit")) for prefix in signed}
    if all(_float_keeps(net) for net in nets.values()):
        return [{**line, **{key: to_stored_float(max(amount, Decimal(0)), posted=True)
                            for prefix, net in nets.items()
                            for key, amount in ((prefix + "debit", net), (prefix + "credit", net.copy_negate()))}}]
    return [leg for leg in (_leg(line, "debit", "credit"), _leg(line, "credit", "debit")) if line_moves(leg)]


# A journal line's number: which line of its entry it is, kept by every part the line is
# written as (stored_parts, line_sides) and every copy of it (peer_lines.copy_posted_lines),
# so a reference to a line (a fixed asset's contribution) names it whatever its layout.
LINE_NO = "line_no"


def line_no(line: Mapping, position: int) -> int:
    """The number of the line at ``position`` of its entry: the one it carries, else its position
    (an entry written line for line as given carries none)."""
    number = line.get(LINE_NO)
    return position if number is None else int(number)


def numbered(lines: list[dict]) -> list[dict]:
    """``lines`` as an entry stores them: each carries its number only when some line stands
    elsewhere than its number (a line written as parts, one not written), else none does."""
    if all(line_no(line, k) == k for k, line in enumerate(lines)):
        return [{key: v for key, v in line.items() if key != LINE_NO} for line in lines]
    return [{**line, LINE_NO: line_no(line, k)} for k, line in enumerate(lines)]


def line_parts(entries: list, number: int) -> list[int]:
    """The positions in a stored entry of the parts of its line ``number``."""
    return [k for k, line in enumerate(entries or []) if line_no(line, k) == number]


def _leg(line: Mapping, side: str, other: str) -> dict:
    """The part of a signed line its ``side`` figures move (line_sides): each figure on ``side``
    kept on it when positive, moved to ``other`` when negative, as stored."""
    leg = dict(line)
    for prefix in AMOUNT_PREFIXES:
        if prefix + side in line or prefix + other in line:
            figure = to_decimal(line.get(prefix + side) or 0)
            leg[prefix + side] = to_stored_float(max(figure, Decimal(0)), posted=True)
            leg[prefix + other] = to_stored_float(max(figure.copy_negate(), Decimal(0)), posted=True)
    return leg


# ---------------------------------------------------------------------------
# Rates (unit prices) vs amounts.
# A unit price is a RATE, not a money amount: it may carry more precision so that
# rate * quantity reconciles to a currency-rounded total for fractional quantities.
# Amounts (line totals, tax, valuation, JE postings) ALWAYS use round_money.
# ---------------------------------------------------------------------------
RATE_EXTRA_DP: int = 4


def rate_dp(currency: str) -> int:
    """Decimal-place ceiling for a unit price/rate: currency precision + RATE_EXTRA_DP of headroom.

    A rate needs ``2 + log10(qty)`` decimals for ``round(rate*qty)`` to hit any cent; +4 covers
    quantities up to 10**RATE_EXTRA_DP (USD -> 6 dp covers qty <= 10,000, incl. weight/volume goods).
    """
    return currency_dp(currency) + RATE_EXTRA_DP


def round_rate(v: _MoneyInput, currency: str) -> Decimal:
    """Round a unit price/rate to the rate ceiling. Use for storing any directly entered or derived
    unit price. Amounts (totals, tax) must use round_money instead."""
    return round_places(to_decimal(v), rate_dp(currency))


# ---------------------------------------------------------------------------
# Exchange rates.
# An exchange rate is a ratio between two currencies and belongs to neither, so
# rate_dp (scaled by one currency) cannot express it. Currencies whose unit is a
# small fraction of another need many places: 1 LBP is about 0.0000112 USD, and
# the rial and the dong are smaller still. Twelve places holds those with several
# significant figures to spare, and it is the precision the journal displays a
# rate at, so a stored rate is one a reader can reproduce the posted base amount
# from rather than one that rounds to what they were shown.
# ---------------------------------------------------------------------------
EXCHANGE_RATE_DP: int = 12
# A stored rate is written out in at most this many digits (places included), so a rate times
# any amount the books take stays a figure every reader rounds and shows (1e300 x 1e15 would not).
_RATE_DIGITS = 4 * _SHOWN


def round_exchange_rate(v: _MoneyInput) -> Decimal:
    """Round a currency-to-currency exchange rate to EXCHANGE_RATE_DP using HALF_UP.

    Use for storing any entered or derived exchange rate. Amounts converted with it
    still go through round_money at the currency they land in.
    """
    return round_places(to_decimal(v), EXCHANGE_RATE_DP)


def checked_exchange_rate(v: _MoneyInput) -> Decimal:
    """A rate ready to store (as its float), or ValueError if the value is not a usable rate.

    Every door that accepts a rate goes through here, so one rate is one stored
    fact whichever way it arrived: entered on a document, on a payment, or on a
    manual journal line. A rate is a ratio, not an amount: to_stored_float does not
    judge it, as twelve places on a rate of a thousand or more are more digits than
    any float keeps.

    A rate multiplies every amount it converts, so zero, negative and non-finite
    are not slow paths, they are wrong answers. A zero rate posts a foreign
    amount as though it were already in the books' currency; a negative one posts
    the mirror image of the document. ValueError rather than HTTPException so the
    free-form doors (a patch envelope, a form field) can phrase the 422 in the
    caller's own words, and so an unparseable value comes back as one failure
    rather than as an ArithmeticError nobody expected (rounding one too large to write out
    is that failure too). A rate sent as text is read by
    money_number, as every typed figure is: "12_50", "1e3" or "nan" is no rate. A writer
    that passes a rate on as text writes it out in plain digits (format(rate, "f")).
    """
    number = money_number(v) if isinstance(v, str) else v
    if number is None and v is not None:
        raise ValueError(f"must be a number, not {v!r}")
    try:
        rate = to_decimal(number)
    except (ArithmeticError, TypeError) as exc:
        raise ValueError(f"must be a number, not {v!r}") from exc
    if not rate.is_finite() or rate <= 0:
        raise ValueError(f"must be greater than zero, not {v}")
    if rate.adjusted() + 1 + EXCHANGE_RATE_DP > _RATE_DIGITS:
        raise ValueError(f"must be a number rounding can write out, not {v}")
    stored = round_exchange_rate(rate)
    if stored <= 0:
        raise ValueError(
            f"must be greater than zero at {EXCHANGE_RATE_DP} decimal places, not {v}"
        )
    return stored


def implied_rate(books: _MoneyInput, foreign: _MoneyInput) -> Decimal:
    """The rate at which a nonzero *foreign* amount shows as *books* in the books' currency,
    ready to store (``checked_exchange_rate``): what a line carrying both amounts and no
    rate of its own means. ValueError when that rate is no usable rate."""
    return checked_exchange_rate(abs(to_decimal(books)) / abs(to_decimal(foreign)))


def books_currency(settings: dict) -> str:
    """The currency a company with *settings* keeps its books in."""
    return str(settings.get("currency") or "USD").upper()


def own_currency(record: Mapping, books: str) -> str:
    """The currency a record (an account, an agreement) is kept in: its own, else the books'."""
    return str(record.get("currency") or books).upper()


def doc_rate(doc: dict, base_currency: str) -> Decimal | None:
    """The rate that converts *doc*'s amounts into the books' currency, or None if unknown.

    A document in the books' currency converts at 1; a stored rate other than 1 on it
    is a contradiction and is refused. A foreign-currency document converts at
    its stored rate, and with no stored rate its conversion is unknown (None): nothing
    may assume 1 for it. A malformed, zero or negative rate is refused
    (``Refused``, a ValueError).
    """
    base = str(base_currency or "").upper()
    currency = str(doc.get("currency") or base).upper()
    raw = doc.get("conversion_rate")
    if raw in (None, ""):
        return Decimal(1) if currency == base else None
    from celerp.accounting_roles import Refused  # ui.i18n imports pricing, which imports this module
    try:
        rate = checked_exchange_rate(raw)
    except ValueError as exc:
        raise Refused("error.rate_invalid", raw=raw) from exc
    if currency == base and rate != 1:
        raise Refused("error.rate_not_one_for_base", base=base, raw=raw)
    return rate


def require_doc_rate(doc: dict, base_currency: str) -> Decimal:
    """A document rate suitable for creating base-currency money."""
    rate = doc_rate(doc, base_currency)
    if rate is None:
        currency = str(doc.get("currency") or "").upper()
        base = str(base_currency or "").upper()
        from celerp.accounting_roles import Refused  # ui.i18n imports pricing, which imports this module
        raise Refused("error.rate_required", currency=currency, base=base)
    return rate


def document_line_unit(line: dict, currency: str) -> Decimal | None:
    """Effective per-unit charge before any document-level discount."""
    try:
        qty = to_decimal(line.get("quantity", 0) or 0)
        raw_total = line.get("line_total")
        if raw_total not in (None, "") and qty:
            total = to_decimal(raw_total)
            return total / qty if total.is_finite() else None
        raw_price = line.get("unit_price")
        if raw_price in (None, ""):
            raw_price = line.get("price")
        if raw_price in (None, ""):
            return None
        price = to_decimal(raw_price)
        discount = to_decimal(line.get("discount_pct", 0) or 0)
        unit = price * (Decimal(1) - discount / Decimal(100))
        return unit if unit.is_finite() else None
    except (ArithmeticError, TypeError, ValueError):
        return None


def document_line_amount(line: dict, currency: str) -> Decimal | None:
    """Effective line amount, reconstructing a line discount when needed."""
    raw_total = line.get("line_total")
    try:
        if raw_total not in (None, ""):
            total = to_decimal(raw_total)
            return round_money(total, currency) if total.is_finite() else None
        qty = to_decimal(line.get("quantity", 0) or 0)
    except (ArithmeticError, TypeError, ValueError):
        return None
    unit = document_line_unit(line, currency)
    return round_money(unit * qty, currency) if unit is not None else None


def require_line_amount(line: dict, currency: str) -> Decimal:
    """:func:`document_line_amount` for a caller that cannot go on without it (a posting, a
    split): a line whose amount cannot be read raises ValueError rather than counting as 0."""
    amount = document_line_amount(line, currency)
    if amount is None:
        raise ValueError(f"line amount is not a number: {line.get('line_total')!r}")
    return amount


def discount_from_inputs(doc: dict, subtotal: _MoneyInput, currency: str) -> Decimal | None:
    """Document discount derived from its ``discount`` and ``discount_type`` inputs, or None
    when the discount is not a number."""
    try:
        discount = to_decimal(doc.get("discount", 0) or 0)
        amount = (
            to_decimal(subtotal) * discount / Decimal(100)
            if doc.get("discount_type", "flat") == "percentage"
            else discount
        )
        return round_money(amount, currency) if amount.is_finite() else None
    except (ArithmeticError, TypeError, ValueError):
        return None


def document_discount_amount(doc: dict, subtotal: _MoneyInput, currency: str) -> Decimal | None:
    """Effective document discount amount: the stored amount, else derived from its inputs."""
    raw = doc.get("discount_amount")
    if raw in (None, ""):
        return discount_from_inputs(doc, subtotal, currency)
    try:
        amount = to_decimal(raw)
        return round_money(amount, currency) if amount.is_finite() else None
    except (ArithmeticError, TypeError, ValueError):
        return None


def to_base(amount: _MoneyInput, rate: _MoneyInput, base_currency: str) -> float:
    """A document-currency amount expressed in the books' currency, ready to store.

    One multiplication and one rounding, in one place, so a posting and any report
    that re-derives it can never land a unit apart. A rate of 1 returns the amount
    rounded at the base currency, which is what a base-currency document needs.
    """
    return to_stored_float(round_money(to_decimal(amount) * to_decimal(rate), base_currency),
                           what=("opening_tie_out.col_base_amount", {"currency": base_currency}))


def split_to_base(amounts: list[_MoneyInput], rate: _MoneyInput, base_currency: str) -> list[Decimal]:
    """Several document-currency parts in the books' currency, summing to the converted whole.

    Each part takes the rounded conversion of everything up to it less the rounded
    conversion of what came before it, so the parts always add up to the total
    converted once (to_base of the sum), and no part drifts by more than one unit.
    """
    rate = to_decimal(rate)
    out: list[Decimal] = []
    running = Decimal(0)
    before = Decimal(0)
    for amount in amounts:
        running += to_decimal(amount)
        upto = round_money(running * rate, base_currency)
        out.append(upto - before)
        before = upto
    return out


def allocate_pro_rata(amount: _MoneyInput, weights: list[Decimal], currency: str) -> list[Decimal]:
    """Split amount across weights in proportion, in whole units of the currency (cents).

    The one allocation of an amount over parts (lots, units, accounts, lines). Each part
    takes its share rounded down to the cent, and the cents rounding leaves go one each to
    the parts with the largest remainders, the earlier part first on a tie (largest
    remainder): 1.00 over three equal parts is 0.34 / 0.33 / 0.33. The shares always sum to
    the rounded amount exactly. A part of weight 0 takes nothing; a negative amount splits
    as its opposite does, negated. Weights that are negative or all 0 have no proportion to split
    by and are refused by name (ValueError), a caller's mistake.
    """
    weights = [to_decimal(w) for w in weights]
    weight_sum = sum(weights, Decimal(0))
    if weights and (weight_sum <= 0 or min(weights) < 0):
        raise ValueError(f"no split over weights {[figure_text(w) for w in weights]}: negative or all 0")
    total = round_money(amount, currency)
    if total < 0:
        return [-share for share in allocate_pro_rata(-total, weights, currency)]
    quant = Decimal(10) ** -currency_dp(currency)
    units = int(total / quant)
    exact = [units * w / weight_sum for w in weights]
    whole = [int(x) for x in exact]
    for i in sorted(range(len(weights)), key=lambda i: (whole[i] - exact[i], i))[:units - sum(whole)]:
        whole[i] += 1
    return [n * quant for n in whole]


def received_share(amount: _MoneyInput, before: Decimal | int, after: Decimal | int, whole: Decimal | int,
                   currency: str) -> Decimal:
    """The share of amount that units ``before`` to ``after`` of ``whole`` take.

    Each part takes the rounded share of everything up to it less the rounded share of what
    came before it, so the parts of a whole that arrives in pieces always sum to the rounded
    amount exactly: the part that reaches ``whole`` takes exactly what the parts before it left.

    That holds only when the quantities are exact, so they arrive as Decimals (or whole
    numbers), each read from its stored figure (to_decimal) and added as Decimals
    (units.sum_quantities), never as a float sum: 0.1 + 0.2 in floating point is
    0.30000000000000004, past a whole of 0.3, and 0.7 + 0.1 + 0.2 falls short of 1, so the
    last part would leave a cent behind. A float is refused (TypeError, a caller's mistake), and
    a part outside 0 <= before <= after <= whole, or a whole that is not positive, is refused by
    name (money.err_share_outside_whole).
    """
    b, a, w = (_exact_quantity(q) for q in (before, after, whole))
    if not (0 <= b <= a <= w and w > 0):
        from celerp.accounting_roles import refused  # imports ui.i18n, which reads prices
        from celerp.services.units import plain_number  # units imports money
        raise refused(422, "money.err_share_outside_whole", before=plain_number(b), after=plain_number(a),
                      whole=plain_number(w))
    total = to_decimal(amount)
    return round_money(total * a / w, currency) - round_money(total * b / w, currency)


class Booked(NamedTuple):
    """One part of an amount the books already hold apart (booked_shares): a lot of a sale line,
    a revenue account of an invoice, a line of a bill's charge. ``booked`` is what the books
    hold for it, or None for a part they never booked apart (history that kept only a total);
    ``whole`` is its units (or, for a part with nothing booked, the weight it shares by);
    ``given`` and ``had`` are what earlier events already took from it, in money and in units;
    ``scope`` is the account, consignor or fund it belongs to, outside which none of its money
    may go; ``pinned`` is what of the scope's running total so far belongs on this part by name
    (a credit note line linked to the invoice line behind it), which it holds first, up to its
    booked value."""
    booked: Decimal | None
    whole: Decimal
    given: Decimal = Decimal(0)
    had: Decimal = Decimal(0)
    scope: Hashable = None
    pinned: Decimal = Decimal(0)


def booked_shares(parts: Sequence[Booked], take: Sequence[_MoneyInput] | Mapping | _MoneyInput,
                  currency: str) -> list[Decimal]:
    """What each part of an amount booked apart gives up to one more event, so the books hand
    back what they hold for each part and never a figure rebuilt from the total. The one reader
    of a booked split: allocate_pro_rata makes a split once, this takes from it afterwards.

    ``take`` in units (one quantity per part): each part gives its own booked value's share of
    those units, rounded cumulatively over its whole (the share of everything up to them less
    the share of what it had given), never more than it has left, and the units that reach its
    whole take exactly what is left. ``take`` as an amount (one, or {scope: amount}): within each
    scope, the parts booked apart take the running share of everything taken so far less what
    each already gave (_running_split over their booked values: a part's running share never
    falls as the total grows, so it does not matter in which order or how many pieces the
    events came, every running total lands where one take of it would; a part an earlier take in units carried past
    its share gives nothing until the others catch up), each exactly its remainder once the
    scope's booked total is reached; only what lies beyond that, or a scope nothing was booked
    in, is shared pro rata, over the parts never booked (by ``whole``), else over the booked
    values. Money never crosses a scope: an amount names one scope, or every part shares one.

    A part ``pinned`` holds its pin first (up to its booked value) and the rest of the running
    total fills the room the others have left in their booked proportions (the running split's
    least total whose capped shares reach it), so a running total still lands where one take of
    it would, given the pins so far; a pin past its part's booked value joins the rest. When the
    pins exceed the running total, it is split over the pins. Parts booked the other way (a
    negative booked value, a discount account a sale debited) give their share the other way,
    from the running total alone (_sided_shares). A take back (a negative amount) past what a scope
    booked forward has given is refused by name (ValueError): it would carry parts below nothing."""
    parts = [Booked(None if p.booked is None else to_decimal(p.booked), to_decimal(p.whole), to_decimal(p.given),
                    to_decimal(p.had), p.scope, to_decimal(p.pinned)) for p in parts]
    if not isinstance(take, (Mapping, str, Decimal, int, float)) and take is not None:
        return [_units_share(p, to_decimal(u), currency) for p, u in zip(parts, take, strict=True)]
    if not isinstance(take, Mapping):
        scopes = {p.scope for p in parts}
        if len(scopes) > 1:
            raise ValueError(f"an amount names one scope, not {len(scopes)}")
        take = {next(iter(scopes), None): take}
    out = [Decimal(0)] * len(parts)
    for scope, amount in take.items():
        mine = [i for i, p in enumerate(parts) if p.scope == scope]
        if not mine:
            raise ValueError(f"no part in scope {scope!r}")
        given = money_total(parts[i].given for i in mine)
        if to_decimal(amount) < 0 <= money_total(parts[i].booked or 0 for i in mine) and given + to_decimal(amount) < 0:
            raise ValueError(f"a take back of {figure_text(amount)} is past the {figure_text(given)} given in scope {scope!r}")
        for i, share in zip(mine, _amount_shares([parts[i] for i in mine], round_money(amount, currency), currency)):
            out[i] = share
    return out


def _running_split(amount: Decimal, weights: list[Decimal], currency: str) -> list[Decimal]:
    """The running split of ``amount`` over ``weights`` (not negative, not all 0) that booked_shares
    takes from: like allocate_pro_rata it sums to the rounded amount, but no part's share ever
    falls as the amount grows (largest remainder can: 0.04 over 5 / 3 / 1 gives the 1 a cent
    that 0.05 takes back), so a total reached in any pieces lands where one take of it would.
    The parts halve in list order and each half takes its weight's share of what its parent
    holds, rounded half up: a rounded share of a growing amount steps by at most one cent at a
    time, so neither half ever gives a cent back, and at the full weight each takes exactly it.
    Each halving rounds by at most half a minor unit, so a part stands within half a unit per
    halving of its exact share: within one unit up to 4 parts, within ceil(log2 parts) / 2 beyond
    (tests/test_allocation_oracle.py, _reach)."""
    quant = Decimal(10) ** -currency_dp(currency)
    out = [0] * len(weights)
    weights = [Fraction(to_decimal(w)) for w in weights]

    def split(units: int, lo: int, hi: int) -> None:
        if hi - lo == 1:
            out[lo] = units
            return
        mid = (lo + hi) // 2
        whole, left = sum(weights[lo:hi]), sum(weights[lo:mid])
        first = math.floor(units * left / whole + Fraction(1, 2)) if whole else units
        split(first, lo, mid)
        split(units - first, mid, hi)

    split(int(round_money(amount, currency) / quant), 0, len(weights))
    return [n * quant for n in out]


def _filled(within: Decimal, booked: list[Decimal], pinned: list[Decimal], currency: str) -> list[Decimal]:
    """What each booked part holds once ``within`` (0 to the booked total) is taken: each part its
    pin up to its booked value, the rest the running split's least total whose shares, each capped
    at the room its part has left, reach it (each capped share steps by at most one cent as the
    total grows, so that total is exact). Pins past the running total split it by _running_split."""
    pins = [min(max(p, Decimal(0)), b) for p, b in zip(pinned, booked)]
    if not any(pins):
        return _running_split(within, booked, currency)
    rest = within - money_total(pins)
    if rest <= 0:
        return _running_split(within, pins, currency)
    room = [b - p for b, p in zip(booked, pins)]
    quant = Decimal(10) ** -currency_dp(currency)

    def capped(units: int) -> list[Decimal]:
        return [min(r, s) for r, s in zip(room, _running_split(units * quant, booked, currency))]

    lo, hi = 0, int(money_total(booked) / quant)
    while lo < hi:
        mid = (lo + hi) // 2
        lo, hi = (lo, mid) if money_total(capped(mid)) >= rest else (mid + 1, hi)
    return [p + s for p, s in zip(pins, capped(lo))]


def _units_share(p: Booked, units: Decimal, currency: str) -> Decimal:
    """booked_shares in units, for one part."""
    booked = p.booked or Decimal(0)
    left = max(booked - p.given, Decimal(0))
    if units <= 0:
        return Decimal(0)
    if p.whole <= 0 or p.had + units >= p.whole:
        return left
    return min(max(received_share(booked, p.had, p.had + units, p.whole, currency), Decimal(0)), left)


def _sided_shares(parts: list[Booked], back: list[int], amount: Decimal, currency: str) -> list[Decimal]:
    """booked_shares of an amount within a scope whose parts ``back`` were booked the other way
    (a discount account a sale debited): the parts booked forward run to the running total grossed
    up by their booked total over the scope's net, the parts booked back to the difference (their
    shares the other way), each side as booked_shares takes within it, so both are read from the
    running total alone. A scope netting to nothing or less is spread over its forward parts."""
    forward = [i for i in range(len(parts)) if i not in back]
    net = money_total(p.booked for p in parts if p.booked is not None)
    out = [Decimal(0)] * len(parts)
    gross = amount
    if net > 0:
        after = money_total(p.given for p in parts) + amount
        gross = (round_money(after * money_total(parts[i].booked or 0 for i in forward) / net, currency)
                 - money_total(parts[i].given for i in forward))
        flipped = [parts[i]._replace(booked=-parts[i].booked, given=-parts[i].given, pinned=Decimal(0)) for i in back]
        for i, share in zip(back, _amount_shares(flipped, gross - amount, currency)):
            out[i] = -share
    for i, share in zip(forward, _amount_shares([parts[i] for i in forward], gross, currency)):
        out[i] = share
    return out


def _amount_shares(parts: list[Booked], amount: Decimal, currency: str) -> list[Decimal]:
    """booked_shares of an amount within one scope."""
    back = [i for i, p in enumerate(parts) if p.booked is not None and p.booked < 0]
    if back:
        return _sided_shares(parts, back, amount, currency)
    booked = [i for i, p in enumerate(parts) if p.booked is not None]
    total = money_total(parts[i].booked for i in booked)
    after = money_total(p.given for p in parts) + amount

    def upto(x: Decimal) -> list[Decimal]:
        """What every part holds once ``x`` of the scope is taken."""
        held = [Decimal(0)] * len(parts)
        within = min(max(x, Decimal(0)), total) if booked else Decimal(0)
        if within and total:
            for i, share in zip(booked, _filled(within, [parts[i].booked for i in booked],
                                                [parts[i].pinned for i in booked], currency)):
                held[i] = share
        beyond = x - within
        if beyond:
            spread = [i for i, p in enumerate(parts) if p.booked is None] or booked
            weights = [parts[i].whole if parts[i].booked is None else parts[i].booked for i in spread]
            if not any(weights):
                spread, weights = spread[:1], [Decimal(1)]
            for i, share in zip(spread, _running_split(beyond, weights, currency)):
                held[i] += share
        return held

    # Each part moves from what it has given towards its running share once ``after`` is taken.
    # A part an earlier take (in units, or as an amount) carried past that share gives nothing
    # until the others catch up; the parts still short share ``amount`` by how short each is, so
    # the shares sum to it and none gives more than it has left. When every part gave exactly its
    # running share, each gives exactly the step to its new one.
    if not amount:
        return [Decimal(0)] * len(parts)
    sign = 1 if amount > 0 else -1
    short = [max(sign * (n - p.given), Decimal(0)) for n, p in zip(upto(after), parts)]
    return allocate_pro_rata(amount, short, currency)


def _exact_quantity(q: Decimal | int) -> Decimal:
    """A quantity received_share can share by: a Decimal or a whole number, never a float."""
    if isinstance(q, bool) or not isinstance(q, (Decimal, int)):
        raise TypeError(f"a quantity shared by must be exact (Decimal), not {type(q).__name__} {q!r}")
    return Decimal(q)


def unit_price_from_total(total: _MoneyInput, qty: _MoneyInput, currency: str) -> Decimal:
    """Derive the unit price from a target line/lot total at the FEWEST decimals (currency_dp..rate_dp)
    such that ``round_money(unit * qty) == round_money(total)``.

    This lets a typed total be honoured exactly while keeping the stored rate as clean as possible
    (e.g. 590 / 38.6 -> 15.285, not 15.284974). Falls back to the rate ceiling when qty exceeds the
    headroom (then round_money(unit*qty) is the nearest representable total). Returns 0 for qty == 0;
    the caller must guard that case (a rate cannot be derived from a total at zero quantity).
    """
    q = to_decimal(qty)
    if q == 0:
        return Decimal(0)
    target = round_money(total, currency)
    exact = to_decimal(total) / q
    lo, hi = currency_dp(currency), rate_dp(currency)
    for d in range(lo, hi + 1):
        cand = round_places(exact, d)
        if round_money(cand * q, currency) == target:
            return cand
    return round_places(exact, hi)
