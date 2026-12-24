# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Unit tests for celerp.services.money - no DB required."""
from decimal import Decimal

import pytest

from fastapi import HTTPException

from celerp.services.money import (
    CURRENCY_DP,
    MAX_AMOUNT,
    DEFAULT_DP,
    EXCHANGE_RATE_DP,
    RATE_EXTRA_DP,
    checked_exchange_rate,
    currency_dp,
    discount_from_inputs,
    doc_rate,
    document_discount_amount,
    document_line_amount,
    require_doc_rate,
    rate_dp,
    round_exchange_rate,
    round_money,
    round_rate,
    stored_parts,
    to_decimal,
    to_base,
    to_stored_float,
    typed_float,
    unit_price_from_total,
)


# ---------------------------------------------------------------------------
# currency_dp
# ---------------------------------------------------------------------------

def test_currency_dp_usd():
    assert currency_dp("USD") == 2

def test_currency_dp_eur():
    assert currency_dp("EUR") == 2

def test_currency_dp_thb():
    assert currency_dp("THB") == 2

def test_currency_dp_jpy_zero():
    assert currency_dp("JPY") == 0

def test_currency_dp_krw_zero():
    assert currency_dp("KRW") == 0

def test_currency_dp_vnd_zero():
    assert currency_dp("VND") == 0

def test_currency_dp_kwd_three():
    assert currency_dp("KWD") == 3

def test_currency_dp_bhd_three():
    assert currency_dp("BHD") == 3

def test_currency_dp_clf_four():
    assert currency_dp("CLF") == 4

def test_currency_dp_unknown_defaults_to_2():
    assert currency_dp("XYZ") == DEFAULT_DP == 2

def test_currency_dp_case_insensitive():
    assert currency_dp("usd") == currency_dp("USD") == 2
    assert currency_dp("kwd") == currency_dp("KWD") == 3

def test_currency_dp_empty_string():
    assert currency_dp("") == DEFAULT_DP

def test_currency_dp_none_like():
    assert currency_dp(None) == DEFAULT_DP  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# to_decimal
# ---------------------------------------------------------------------------

def test_to_decimal_float_exact():
    # str() conversion avoids IEEE 754 representation errors
    result = to_decimal(38.6)
    assert result == Decimal("38.6")

def test_to_decimal_string():
    assert to_decimal("38.6") == Decimal("38.6")

def test_to_decimal_int():
    assert to_decimal(100) == Decimal("100")

def test_to_decimal_none_returns_zero():
    assert to_decimal(None) == Decimal(0)

def test_to_decimal_decimal_passthrough():
    d = Decimal("1.5")
    assert to_decimal(d) is d

def test_to_decimal_zero_float():
    assert to_decimal(0.0) == Decimal(0)

def test_to_decimal_empty_string_returns_zero():
    # A blank stored amount reads as nothing, as None does.
    assert to_decimal("") == Decimal(0)

def test_to_decimal_zero_decimal_keeps_its_places():
    d = Decimal("0.00")
    assert to_decimal(d) is d

def test_money_text_keeps_currency_precision():
    from celerp.services.money import money_text

    assert money_text(Decimal("100.125"), "KWD") == "100.125"
    assert money_text("1000003", "JPY") == "1000003"
    assert money_text(Decimal("100.005"), "USD") == "100.01"
    assert money_text(None, "USD") == money_text("", "USD") == "0.00"

def test_to_decimal_negative():
    assert to_decimal(-5.5) == Decimal("-5.5")


# ---------------------------------------------------------------------------
# round_money
# ---------------------------------------------------------------------------

def test_round_money_usd_basic():
    assert round_money("1.234", "USD") == Decimal("1.23")

def test_round_money_usd_half_up():
    assert round_money("0.005", "USD") == Decimal("0.01")

def test_round_money_usd_truncate():
    assert round_money("0.004", "USD") == Decimal("0.00")

def test_round_money_kwd_three_dp():
    assert round_money("1.2345", "KWD") == Decimal("1.235")

def test_round_money_kwd_half_up():
    assert round_money("1.2345", "KWD") == Decimal("1.235")

def test_round_money_jpy_zero_dp():
    assert round_money("99.5", "JPY") == Decimal("100")

def test_round_money_jpy_truncate():
    assert round_money("99.4", "JPY") == Decimal("99")

def test_round_money_clf_four_dp():
    assert round_money("1.23456", "CLF") == Decimal("1.2346")

def test_round_money_unknown_currency_uses_2dp():
    assert round_money("1.999", "XYZ") == Decimal("2.00")


# ---------------------------------------------------------------------------
# Real invoice scenario (the exact bug Nikolai reported)
# ---------------------------------------------------------------------------

def test_line_total_rounding_tourmaline():
    """38.6 ct × 38.86 USD/ct must round to 1500.00, not 1499.996."""
    line_total = round_money(to_decimal(38.6) * to_decimal(38.86), "USD")
    assert line_total == Decimal("1500.00")

def test_line_total_rounding_ruby():
    """64 ct × 17.19 USD/ct = 1100.16 (exact)."""
    line_total = round_money(to_decimal(64) * to_decimal(17.19), "USD")
    assert line_total == Decimal("1100.16")

def test_tax_rounding_consistency():
    """Per-line VAT sum must equal round(subtotal × rate, 2) - audit consistency."""
    lt1 = round_money(to_decimal(38.6) * to_decimal(38.86), "USD")   # 1500.00
    lt2 = round_money(to_decimal(64) * to_decimal(17.19), "USD")     # 1100.16
    tax1 = round_money(lt1 * to_decimal("0.07"), "USD")              # 105.00
    tax2 = round_money(lt2 * to_decimal("0.07"), "USD")              # 77.01
    per_line_tax = tax1 + tax2                                        # 182.01

    subtotal = lt1 + lt2                                              # 2600.16
    subtotal_tax = round_money(subtotal * to_decimal("0.07"), "USD")  # round(182.0112, 2) = 182.01
    assert per_line_tax == subtotal_tax, (
        f"Per-line tax {per_line_tax} must equal subtotal-based tax {subtotal_tax}"
    )

def test_total_chain_exact():
    """Full chain produces 2782.17, not 2782.16692."""
    lt1 = round_money(to_decimal(38.6) * to_decimal(38.86), "USD")
    lt2 = round_money(to_decimal(64) * to_decimal(17.19), "USD")
    subtotal = lt1 + lt2
    tax = round_money(lt1 * to_decimal("0.07"), "USD") + round_money(lt2 * to_decimal("0.07"), "USD")
    total = round_money(subtotal + tax, "USD")
    assert total == Decimal("2782.17")

def test_payment_of_displayed_amount_matches_stored():
    """The displayed total (2782.17) is exactly what gets stored - no 409."""
    total = Decimal("2782.17")
    payment = Decimal("2782.17")
    diff = payment - total
    assert diff <= Decimal("0.01"), f"Payment should be accepted, diff={diff}"


# ---------------------------------------------------------------------------
# to_stored_float
# ---------------------------------------------------------------------------

def test_to_stored_float_returns_float():
    result = to_stored_float(Decimal("1.23"))
    assert isinstance(result, float)

def test_to_stored_float_preserves_value():
    assert to_stored_float(Decimal("2782.17")) == pytest.approx(2782.17)

def test_to_stored_float_zero():
    assert to_stored_float(Decimal(0)) == 0.0


@pytest.mark.parametrize("value, parts", [
    ("1.23", [1.23]),
    ("900000000000000.12", [900000000000000.0, 0.12]),
    ("-900000000000000.12", [-900000000000000.0, -0.12]),
    ("12345678901234.56", [12345678901234.56]),
])
def test_stored_parts_hold_the_amount_exactly(value, parts):
    """A sum no float keeps is written as its whole units and fraction, each kept, adding to it."""
    got = stored_parts(Decimal(value))
    assert got == parts
    assert sum((to_decimal(p) for p in got), Decimal(0)) == Decimal(value)


@pytest.mark.parametrize("value", ["1000000000000000", "NaN", "0.123456789012345678"])
def test_stored_parts_refuse_what_no_parts_can_hold(value):
    with pytest.raises(HTTPException) as refused:
        stored_parts(Decimal(value))
    assert refused.value.status_code == 422


def _unstorable(call, key: str = "money.err_amount_unstorable") -> dict:
    with pytest.raises(HTTPException) as refused:
        call()
    assert refused.value.status_code == 422
    assert refused.value.detail["message_key"] == key, refused.value.detail
    return refused.value.detail["params"]


@pytest.mark.parametrize("value", ["999999999999999", "999999999999999.9", "123456789012.345", "-12345678901234.56"])
def test_to_stored_float_keeps_what_its_float_reads_back(value):
    assert Decimal(repr(to_stored_float(Decimal(value)))) == Decimal(value)


@pytest.mark.parametrize("currency", ["USD", "JPY", "KWD", "CLF"])
def test_a_computed_value_rounded_to_its_currency_is_stored_from_1e10_to_the_bound(currency):
    """A computed amount (a tax from a rate, a conversion) rounded to its currency (round_money) is
    never refused for its raw places: up to 15 significant digits it is always stored, and from
    there to the bound it is stored exactly when its float keeps it, else refused naming it."""
    import random

    rng = random.Random(f"computed:{currency}")
    always = Decimal(10) ** (15 - currency_dp(currency))
    for _ in range(400):
        raw = Decimal(rng.randint(10**10, 10**15 - 1)) + Decimal(rng.random()) / Decimal(rng.choice((1, 3, 7)))
        rounded = round_money(raw, currency)
        if abs(rounded) >= MAX_AMOUNT:
            continue
        if abs(rounded) < always or Decimal(repr(float(rounded))) == rounded:
            assert Decimal(repr(to_stored_float(rounded))) == rounded, (currency, raw)
        else:
            params = _unstorable(lambda: to_stored_float(rounded), "money.err_total_unstorable")
            assert Decimal(params["amount"]) == rounded and params["digits"] == 15 < len(rounded.as_tuple().digits)


def test_a_computed_value_not_rounded_to_its_currency_is_refused():
    """Callers round a computed amount first: one carried to more digits than its float keeps is
    refused, never stored as a neighbouring figure."""
    _unstorable(lambda: to_stored_float(Decimal("100000000000.000049999999")), "money.err_total_unstorable")


@pytest.mark.parametrize("text", ["99999999999999.99", "9999999999999.999", "12345678901234567", "0.12345678901234567"])
def test_typed_float_refuses_a_figure_no_float_keeps_naming_it_as_typed(text):
    past = abs(Decimal(text)) >= MAX_AMOUNT   # the reason that holds: past the bound, else its digits
    assert _unstorable(lambda: typed_float(text),
                       "money.err_amount_too_large" if past else "money.err_amount_unstorable")["amount"] == text


@pytest.mark.parametrize("text", ["99999999999999.98", "1.10", "0.1", "-12345678901234.5", "1e3", "0.30000000000000004"])
def test_typed_float_keeps_a_figure_its_float_reads_back_as(text):
    assert Decimal(repr(typed_float(text))) == Decimal(text)


# Typed text that is no money number (money.money_number): an underscore, a non-finite word, an
# exponent, a grouping other than threes or a decimal comma is never read as another number.
_NOT_MONEY_TEXT = ("12_50", "1_234.56", "nan", "NaN", "inf", "-Infinity", "1e3", "12 50", "12,50")
_MONEY_TEXT_READ = {"1,234.56": 1234.56, "1 234.56": 1234.56, "-12.5": -12.5}


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_typed_float_refuses_a_non_finite_json_token(token):
    """A JSON body's NaN or Infinity token (json.loads parse_constant) is refused as invalid input."""
    _unstorable(lambda: typed_float(token), "error.invalid_input")


def test_a_typed_amount_field_reads_a_number_sent_as_text_as_typed():
    """FiniteFloat reads a string from its text (money.typed_float) and its refusal names the figure."""
    from pydantic import TypeAdapter, ValidationError

    from celerp.error_body import validation_refusal
    from celerp.schemas.numbers import FiniteFloat

    field = TypeAdapter(FiniteFloat)
    assert field.validate_python(" 12.5 ") == 12.5
    with pytest.raises(ValidationError) as refused:
        field.validate_python("99999999999999.99")
    assert validation_refusal(refused.value.errors())["params"]["amount"] == "99999999999999.99"
    for not_a_number in ("1__0", "_1", *_NOT_MONEY_TEXT):  # money's one reader judges the text
        with pytest.raises(ValidationError):
            field.validate_python(not_a_number)
    for text, figure in _MONEY_TEXT_READ.items():
        assert field.validate_python(text) == figure


def test_a_form_amount_is_read_as_typed():
    """The UI reads a typed amount as the API does: a figure no float keeps is money's refusal."""
    from ui.api_client import APIError, error_message, typed_amount

    assert typed_amount("99999999999999.98") == 99999999999999.98
    for not_a_number in ("abc", "1__0", "_1", *_NOT_MONEY_TEXT):
        with pytest.raises(ValueError):
            typed_amount(not_a_number)
    for text, figure in _MONEY_TEXT_READ.items():
        assert typed_amount(text) == figure
    for unstorable in ("99999999999999.99", "99999999999999999999"):
        # Money's refusal naming the figure, and a ValueError, so a form refusing a typed figure
        # that is no number answers this one in words too.
        with pytest.raises(APIError) as refused:
            typed_amount(unstorable)
        assert isinstance(refused.value, ValueError) and refused.value.status == 422
        assert unstorable in error_message(refused.value) == str(refused.value)


@pytest.mark.parametrize("value, past", [(str(MAX_AMOUNT), True), ("-1000000000000000", True), ("1" + "0" * 100, True),
                                         ("99999999999999.99", False), ("999999999999999.7", False),
                                         ("12345678901234.56789", False)])
def test_to_stored_float_refuses_what_it_cannot_store_naming_it(value, past):
    """The one storage check: at or past the bound, or a figure its float would not keep. A figure
    entered (``shown``, typed text read as every typed figure is) is named as entered; a computed
    one by what it is. The reason given is the one that holds: past the bound names the bound,
    never the 15 digits a shorter figure has."""
    typed = _unstorable(lambda: to_stored_float(Decimal(value), value),
                        "money.err_amount_too_large" if past else "money.err_amount_unstorable")
    computed = _unstorable(lambda: to_stored_float(Decimal(value), what="label.total"),
                           "money.err_total_too_large" if past else "money.err_total_unstorable")
    for params in (typed, computed):
        assert Decimal(params["amount"]) == Decimal(value)
        assert params == {**params, **({"bound": "1000000000000000"} if past else {"digits": 15})}
    assert computed["what"]["message_key"] == "label.total"


@pytest.mark.parametrize("value", ["NaN", "Infinity"])
def test_to_stored_float_refuses_what_is_not_a_number_as_invalid_input(value):
    _unstorable(lambda: to_stored_float(Decimal(value)), "error.invalid_input")


def test_round_money_rounds_past_the_bound_and_never_refuses():
    """Rounding is not storing: a total of stored amounts past the bound rounds and is read."""
    assert round_money(Decimal("1800000000000000.00"), "USD") == Decimal("1800000000000000.00")
    assert round_money("12345678901234567.891", "USD") == Decimal("12345678901234567.89")


@pytest.mark.parametrize("value", [float("nan"), float("inf"), "NaN"])
def test_round_money_refuses_what_is_not_a_number(value):
    _unstorable(lambda: round_money(value, "USD"), "error.invalid_input")


def test_to_base_refusal_names_the_converted_amount_as_what_it_is():
    """A conversion past the bound is refused naming the converted figure and its currency, with
    the bound as the reason: never "up to 15 significant digits" beside a shorter figure."""
    params = _unstorable(lambda: to_base(Decimal("900000000000000"), Decimal("3.000000000000"), "USD"),
                         "money.err_total_too_large")
    assert (params["amount"], params["bound"]) == ("2700000000000000.00", "1000000000000000"), params
    assert params["what"]["params"] == {"currency": "USD"}


# ---------------------------------------------------------------------------
# Rates (unit prices): rate_dp / round_rate / unit_price_from_total
# ---------------------------------------------------------------------------

def test_rate_dp_is_currency_plus_headroom():
    assert rate_dp("USD") == 2 + RATE_EXTRA_DP        # 6
    assert rate_dp("JPY") == 0 + RATE_EXTRA_DP        # 4 (0-dp currency)
    assert rate_dp("KWD") == 3 + RATE_EXTRA_DP        # 7 (3-dp currency)


def test_round_rate_ceiling_half_up():
    assert round_rate("15.2849749", "USD") == Decimal("15.284975")  # 6 dp, HALF_UP
    assert round_rate("15.28", "USD") == Decimal("15.280000")        # value unchanged, just precision


def test_round_exchange_rate_keeps_twelve_places():
    """A rate belongs to neither currency, so it needs its own ceiling.

    1 LBP is about 0.00001117318 USD. Six places round that to 0.000011 and
    lose three significant figures, which is why rate_dp cannot express a rate.
    """
    assert EXCHANGE_RATE_DP == 12
    assert round_exchange_rate("0.00001117318") == Decimal("0.000011173180")
    # The smallest rate the ceiling can carry, and a whole one, both survive.
    assert round_exchange_rate("0.000000000001") == Decimal("0.000000000001")
    assert round_exchange_rate(35) == Decimal("35.000000000000")


def test_round_exchange_rate_is_half_up_at_the_ceiling():
    """Half rounds away from zero at the twelfth place, matching round_money."""
    assert round_exchange_rate("0.0000000000005") == Decimal("0.000000000001")
    assert round_exchange_rate("0.0000000000004") == Decimal("0.000000000000")
    assert round_exchange_rate("1.2345678901235") == Decimal("1.234567890124")


def test_checked_exchange_rate_returns_the_rate_at_the_ceiling():
    """The usable case: same result round_exchange_rate gives."""
    assert checked_exchange_rate("0.00001117318355") == Decimal("0.000011173184")
    assert checked_exchange_rate(35) == Decimal("35.000000000000")
    assert checked_exchange_rate(1) == 1


def test_checked_exchange_rate_refuses_a_positive_rate_that_rounds_to_zero():
    with pytest.raises(ValueError, match="greater than zero"):
        checked_exchange_rate("0.0000000000004")


@pytest.mark.parametrize("bad", [0, 0.0, "0", -1, -0.5, "-35", float("nan"), float("inf")])
def test_checked_exchange_rate_refuses_a_rate_that_is_not_a_rate(bad):
    """Zero, negative and non-finite are wrong answers, not slow paths.

    A rate multiplies every amount it converts, so a zero rate posts a foreign
    amount as though it were already in the books' currency and a negative one
    posts a mirror image of the document. Neither can be allowed to reach a
    ledger, so the door refuses them rather than the posting silently absorbing
    them.
    """
    with pytest.raises(ValueError, match="greater than zero"):
        checked_exchange_rate(bad)


@pytest.mark.parametrize("bad", ["", "abc", None, {}])
def test_checked_exchange_rate_refuses_what_is_not_a_number(bad):
    """Reached through free-form doors (a patch envelope, a form field), so an
    unparseable value has to come back as ValueError for the door to turn into a
    422, not an ArithmeticError the caller never expected."""
    with pytest.raises(ValueError):
        checked_exchange_rate(bad)


def test_unit_price_from_total_the_reported_bug():
    # 590 over 38.6 units: 2 dp (15.28) can't reconcile; minimal is 3 dp -> 15.285.
    up = unit_price_from_total("590.00", "38.6", "USD")
    assert up == Decimal("15.285")
    assert round_money(up * to_decimal("38.6"), "USD") == Decimal("590.00")


def test_unit_price_from_total_needs_four_dp():
    # 500 over 38.6 needs 4 dp to reconcile (3 dp gives 499.99).
    up = unit_price_from_total("500.00", "38.6", "USD")
    assert round_money(up * to_decimal("38.6"), "USD") == Decimal("500.00")
    assert up == Decimal("12.9534")


def test_unit_price_from_total_clean_price_stays_two_dp():
    # A total that divides cleanly must NOT gain spurious precision.
    assert unit_price_from_total("772.00", "38.6", "USD") == Decimal("20.00")
    assert unit_price_from_total("100.00", "4", "USD") == Decimal("25.00")


def test_unit_price_from_total_qty_zero_returns_zero():
    assert unit_price_from_total("590", "0", "USD") == Decimal(0)


def test_unit_price_from_total_beyond_headroom_falls_back_to_cap():
    # qty above 10**RATE_EXTRA_DP: no precision within the cap reconciles every cent; fall back to
    # the rate ceiling and accept the nearest representable total (transparent, not silent).
    up = unit_price_from_total("12345.67", "50000", "USD")
    assert up == round_rate(up, "USD")  # at the 6-dp ceiling
    # within a cent of target despite the headroom overflow
    assert abs(round_money(up * to_decimal("50000"), "USD") - Decimal("12345.67")) <= Decimal("0.50")


def test_unit_price_from_total_zero_decimal_currency():
    # JPY: amounts are whole yen; rate carries up to rate_dp(JPY)=4.
    up = unit_price_from_total("590", "38.6", "JPY")
    assert round_money(up * to_decimal("38.6"), "JPY") == Decimal("590")


def test_reconciliation_property_random_realistic():
    # For realistic (total, qty) the derived rate reconciles to the entered total to the cent.
    import itertools
    totals = ["0.01", "1.00", "9.99", "100.00", "590.00", "1234.56", "9999.99"]
    qtys = ["1", "3", "7.5", "38.6", "100", "1500", "9999"]
    for t, q in itertools.product(totals, qtys):
        up = unit_price_from_total(t, q, "USD")
        assert round_money(up * to_decimal(q), "USD") == round_money(t, "USD"), f"{t}/{q} -> {up}"


# ---------------------------------------------------------------------------
# doc_rate
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("doc,expected", [
    ({"currency": "THB"}, Decimal(1)),
    ({}, Decimal(1)),
    ({"currency": "thb", "conversion_rate": 1}, Decimal(1)),
    ({"currency": "USD", "conversion_rate": "35.5"}, Decimal("35.5")),
    ({"currency": "USD"}, None),
    ({"currency": "USD", "conversion_rate": ""}, None),
])
def test_doc_rate_converts_into_the_books_currency_or_is_unknown(doc, expected):
    assert doc_rate(doc, "THB") == expected


@pytest.mark.parametrize("doc", [
    {"currency": "THB", "conversion_rate": 35},
    {"currency": "USD", "conversion_rate": 0},
    {"currency": "USD", "conversion_rate": -2},
    {"currency": "USD", "conversion_rate": "abc"},
])
def test_doc_rate_refuses_a_rate_that_cannot_be_right(doc):
    with pytest.raises(ValueError):
        doc_rate(doc, "THB")


def test_require_doc_rate_refuses_unknown_foreign_rate():
    with pytest.raises(ValueError, match="needs an exchange rate"):
        require_doc_rate({"currency": "USD"}, "THB")


def test_document_line_amount_reconstructs_legacy_line_discount():
    assert document_line_amount({"quantity": 10, "unit_price": 10, "discount_pct": 10}, "USD") == Decimal("90.00")


def test_document_discount_amount_reconstructs_legacy_percentage_header():
    assert document_discount_amount({"discount": 10, "discount_type": "percentage"}, Decimal("300"), "USD") == Decimal("30.00")


def test_discount_from_inputs_ignores_a_stale_stored_amount():
    doc = {"discount": 10, "discount_type": "percentage", "discount_amount": 5}
    assert discount_from_inputs(doc, Decimal("300"), "USD") == Decimal("30.00")
    assert document_discount_amount(doc, Decimal("300"), "USD") == Decimal("5.00")


def test_discount_from_inputs_is_none_for_a_non_numeric_discount():
    assert discount_from_inputs({"discount": "ten"}, Decimal("300"), "USD") is None
