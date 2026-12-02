# CLASS monetary representation: a figure Celerp works out from amounts it accepted is rounded
# exactly at any size those amounts can reach, and one the books cannot hold is refused by the
# storage check naming what it is, never a decimal InvalidOperation.
"""Two of the largest amounts the books take, multiplied, at each writer that works one out.

The decimal context rounds to 28 digits, so quantizing the product of two amounts near the bound
(about 1e30) to a currency's places raised InvalidOperation: a server error. Rounding widens to
the digits the result needs; storing it is refused by the storage check like any amount past the
bound, named by its label; reading it (valuation) shows it."""
from __future__ import annotations

import uuid
from decimal import Decimal, InvalidOperation

import pytest
from fastapi import HTTPException

from celerp.services.money import (EXCHANGE_RATE_DP, document_line_amount, round_exchange_rate, round_money, round_rate,
                                   to_base)
from celerp.services.pricing import inject_derived_prices

M = Decimal("999999999999999")   # the largest whole amount below MAX_AMOUNT
PRODUCT = M * M


def _refusal(call) -> dict:
    with pytest.raises(HTTPException) as refused:
        call()
    assert refused.value.status_code == 422, refused.value.detail
    return refused.value.detail


def test_rounding_a_product_of_two_amounts_at_the_bound_is_exact():
    assert round_money(PRODUCT, "USD") == PRODUCT
    half = Decimal("123456789012345678901234567890.005")   # 33 digits: a literal, never context-rounded
    assert round_money(half, "USD") == Decimal("123456789012345678901234567890.01")
    assert round_rate(PRODUCT, "USD") == PRODUCT
    assert round_exchange_rate(PRODUCT) == PRODUCT and round_exchange_rate(PRODUCT).as_tuple().exponent == -EXCHANGE_RATE_DP


def test_a_figure_past_every_stored_float_reads_as_not_a_number_never_spelled_out():
    # Every finite figure a stored float holds rounds (an older release stored any of them); only
    # text past the largest float, never a stored amount, is no number to the readers that round
    # it (a line amount, a derived price), which count InvalidOperation as not a number.
    with pytest.raises(InvalidOperation) as unread:
        round_money(Decimal("1e400"), "USD")
    assert len(str(unread.value)) <= 80, unread.value
    assert round_money(Decimal("1e200"), "USD") == Decimal("1e200")
    assert document_line_amount({"line_total": 1e200}, "USD") == Decimal("1e200")
    assert document_line_amount({"line_total": "1e400"}, "USD") is None
    flat = {"retail_price": 10}
    inject_derived_prices(flat, [{"name": "Retail"}, {"name": "VIP", "multiplier": 1e300}], "Retail", "USD")
    assert "vip_price" not in flat  # a price past what the books store is refused, so unpriced


def test_a_figure_that_is_not_finite_is_never_rounded_into_a_number():
    # Rounding keeps the decimal rule for a stored rate or price that is not a number: NaN
    # comes back as NaN, which readers count as not a number, and an infinity is refused.
    assert round_rate(Decimal("NaN"), "USD").is_nan()
    assert round_exchange_rate(Decimal("NaN")).is_nan()
    for figure in ("Infinity", "-Infinity", "sNaN"):
        with pytest.raises(InvalidOperation):
            round_rate(Decimal(figure), "USD")
        with pytest.raises(InvalidOperation):
            round_exchange_rate(Decimal(figure))


def test_fx_conversion_of_two_bounded_operands_is_refused_naming_the_converted_amount():
    detail = _refusal(lambda: to_base(M, M, "USD"))
    assert detail["message_key"] == "money.err_total_too_large", detail
    assert detail["params"]["what"]["params"] == {"currency": "USD"}, detail


def test_manufacturing_costing_of_two_bounded_operands_is_refused_naming_the_cost():
    from celerp_manufacturing.costing import roll_up_cost

    part = {"sku": "P", "cost_price": float(M), "cost_total": float(M), "quantity": 1}
    recipe = {"output_qty": 1, "components": [{"item_id": "item:p", "quantity": float(M)}], "labor": [], "overhead": []}
    detail = _refusal(lambda: roll_up_cost(recipe, {"item:p": part}.get))
    assert detail["message_key"] == "money.err_total_too_large", detail
    assert detail["params"]["what"]["message_key"] == "field.cost_total", detail


@pytest.mark.asyncio
async def test_a_document_line_of_two_bounded_operands_is_refused_never_a_server_error(client, auth):
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "line_items": [{"name": "S", "quantity": float(M), "unit_price": float(M)}]})
    assert r.status_code == 422, r.text
    assert len(r.text) < 4000, r.text


@pytest.mark.asyncio
async def test_valuation_of_two_bounded_operands_is_read_never_a_server_error(client, auth):
    sku = f"V{uuid.uuid4().hex[:8]}"
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": sku, "name": "big", "quantity": float(M), "sell_by": "piece", "retail_price": float(M)})
    assert r.status_code == 200, r.text
    r = await client.get("/items/valuation", headers=auth["headers"])
    assert r.status_code == 200, r.text
    r = await client.get(f"/items?q={sku}", headers=auth["headers"])
    assert r.status_code == 200, r.text
