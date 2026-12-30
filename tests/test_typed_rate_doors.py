# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A rate or percent a person types is read by money's one reader (money.money_number), as a typed
amount is: "12_50", "nan", "inf" or "1e3" is no number at any rate door and never reaches the write;
a plain or grouped figure is read as written. Each door is driven through its UI route with the API
mocked; the figure is what the write received."""
from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from test_helpers import make_test_token

HOSTILE = ["12_50", "nan", "inf", "-Infinity", "1e3", "12 50"]
_MEMO = {"entity_id": "doc:M1", "doc_type": "memo", "status": "paid", "memo_fixed_amounts": {"tax": 7},
         "currency": "USD"}

_TAXES = [{"name": "VAT", "tax_type": "sales", "versions": [{"rate": 7.0}]}]

# door: (method, url, form, {api mock: return}, the write, read the figure from its call)
DOORS = {
    # The rate cell edits the version in force on the company's today.
    "tax rate cell": ("PATCH", "/settings/taxes/0/rate", {}, {
        "get_taxes": _TAXES, "get_company": {"timezone": "UTC"}, "patch_taxes": None},
        "patch_taxes", lambda c: c.args[1][0]["versions"][0]["rate"]),
    "tax version rate cell": ("PATCH", "/settings/taxes/0/versions/0/rate", {}, {
        "get_taxes": _TAXES, "get_company": {"timezone": "UTC"}, "patch_taxes": None},
        "patch_taxes", lambda c: c.args[1][0]["versions"][0]["rate"]),
    "price-list multiplier": ("PATCH", "/settings/price-lists/1/multiplier", {}, {
        "get_price_lists": [{"name": "Retail"}, {"name": "Trade", "base": "Retail"}], "patch_price_lists": None},
        "patch_price_lists", lambda c: c.args[1][1]["multiplier"]),
    "write-off fx rate": ("POST", "/accounting/reconcile/bank/b1/statement/s1/write-off", {}, {
        "get_bank_account": {"id": "b1", "currency": "EUR"}, "write_off_recon": None},
        "write_off_recon", lambda c: c.args[2]["rate"]),
    "bank account rate": ("POST", "/settings/accounting/bank-accounts/new", {
        "bank_name": "B", "account_number": "1", "currency": "EUR", "opening_balance": "0"},
        {"create_bank_account": None}, "create_bank_account", lambda c: c.args[1]["rate"]),
    "memo tax rate": ("PATCH", "/docs/doc:M1/field/tax_rate", {"binding": "b", "idempotency_key": "k"}, {
        "get_doc": _MEMO, "set_memo_tax_rate": {"version": 2, "tax": 7, "previous_tax": 7}},
        "set_memo_tax_rate", lambda c: c.args[2]),
    "memo rate preview": ("POST", "/docs/doc:M1/tax-rate/preview", {}, {
        "memo_tax_rate_preview": {"tax": 7, "total": 107}}, "memo_tax_rate_preview", lambda c: c.args[2]),
    "payment conversion rate": ("POST", "/docs/doc:I1/payment", {"amount": "10", "idempotency_key": "k"}, {
        "record_payment": {"ok": True}}, "record_payment", lambda c: c.args[2]["conversion_rate"]),
    "manual journal line rate": ("POST", "/accounting/journal/new", {
        "ts": "2026-01-02", "date_from": "2026-01-01", "account_0": "1000", "debit_0": "10", "currency_0": "EUR",
        "account_1": "4000", "credit_1": "10"}, {"create_journal_entry": None},
        "create_journal_entry", lambda c: c.args[1]["entries"][0]["rate"]),
    "bank answer rate": ("POST", "/accounting/reconcile/bank/b1/resolve-line", {
        "line_id": "l1", "form": "answer", "answer": "cash", "idempotency_key": "k"}, {
        "get_bank_account": {"id": "b1", "currency": "EUR"}, "get_chart": {"items": []},
        "get_bank_accounts": {"items": []}, "get_company": {"settings": {}},
        "bank_action": {"results": [{"ok": False, "reason": "x"}]}},
        "bank_action", lambda c: c.args[3]["decisions"][0]["rate"]),
}
_FIELD = {"bank account rate": "rate", "write-off fx rate": "rate", "payment conversion rate": "conversion_rate",
          "manual journal line rate": "rate_0", "bank answer rate": "rate"}


async def _request(door: str, text: str):
    """The door's write mock and its answer (None when a redraw after the write raised)."""
    from ui.app import app as ui_app
    method, url, form, returns, write, _ = DOORS[door]
    mocks = {name: AsyncMock(return_value=value) for name, value in returns.items()}
    # The bank page body redraws from more of the API than the door's own calls: it stands in as the
    # outcome line it would show.
    body = AsyncMock(side_effect=lambda *_, outcome="", **__: outcome)
    with patch.multiple("ui.api_client", **mocks), patch("ui.routes.bank._body", body):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
            c.cookies.update({"celerp_token": make_test_token(role="owner")})
            try:
                r = await c.request(method, url, data={**form, _FIELD.get(door, "value"): text})
                assert r.status_code < 500
            except Exception:
                if not mocks[write].await_count:  # a redraw after the write may need more mocks
                    raise
                r = None
    return mocks[write], r


async def _send(door: str, text: str):
    """The figure the door's write received, or None when the door refused the text."""
    write, _ = await _request(door, text)
    return DOORS[door][5](write.call_args) if write.await_count else None


@pytest.mark.asyncio
@pytest.mark.parametrize("door", DOORS)
@pytest.mark.parametrize("text", HOSTILE)
async def test_a_rate_that_is_no_number_never_reaches_the_write(door, text):
    assert await _send(door, text) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("door", DOORS)
@pytest.mark.parametrize("text,figure", [("7.5", Decimal("7.5")), ("1,234.56", Decimal("1234.56"))])
async def test_a_typed_rate_is_read_as_written(door, text, figure):
    assert Decimal(str(await _send(door, text))) == figure


@pytest.mark.asyncio
@pytest.mark.parametrize("door", DOORS)
async def test_a_rate_no_float_keeps_is_refused_naming_it_and_never_written(door):
    write, r = await _request(door, "9999999999999.999")
    # The refusal shows in the answer or in its toast (HX-Trigger header).
    assert not write.await_count and "9999999999999.999" in r.text + str(r.headers)


@pytest.mark.parametrize("text", HOSTILE + ["12,50", ""])
def test_an_exchange_rate_sent_as_text_is_read_by_the_money_reader(text):
    from celerp.services.money import checked_exchange_rate
    with pytest.raises(ValueError, match="must be a number"):
        checked_exchange_rate(text)


def test_an_exchange_rate_text_reads_grouped_and_tiny_rates_as_written():
    from celerp.services.money import checked_exchange_rate, round_exchange_rate
    assert checked_exchange_rate("1,234.5") == round_exchange_rate(Decimal("1234.5"))
    tiny = round_exchange_rate(Decimal("0.0000001"))  # str() of it is exponent text; its writers use format "f"
    assert checked_exchange_rate(format(tiny, "f")) == tiny == checked_exchange_rate(tiny)


async def _paste(col: str, text: str):
    """(status, body, the line the paste wrote or None) for a one-row line paste whose ``col`` is ``text``."""
    from ui.app import app as ui_app
    mocks = {"get_doc": AsyncMock(return_value={"entity_id": "doc:1", "doc_type": "invoice", "line_items": [],
                                                "version": 1}),
             "list_items": AsyncMock(return_value={"items": []}), "get_document_taxes": AsyncMock(return_value=[]),
             "get_line_tax_component": AsyncMock(return_value=None),
             "patch_doc": AsyncMock(return_value={"event_id": "e"})}
    csv = f'description,{col}\nFirst,\nSecond,"{text}"\n'.encode()
    with patch.multiple("ui.api_client", **mocks):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
            c.cookies.update({"celerp_token": make_test_token(role="owner")})
            r = await c.post("/docs/doc:1/items/csv", files={"file": ("lines.csv", csv)})
    write = mocks["patch_doc"]
    return r.status_code, r.json(), (write.call_args.args[2]["line_items"] if write.await_count else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("col", ["discount_pct", "tax_rate", "quantity", "unit_price"])
@pytest.mark.parametrize("text", HOSTILE + ["abc", "12,50"])
async def test_a_pasted_line_figure_that_is_no_number_refuses_the_paste_naming_its_row_and_column(col, text):
    status, body, lines = await _paste(col, text)
    assert lines is None and status == 422
    assert "Row 2" in body["error"] and col in body["error"] and text in body["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("col", ["discount_pct", "tax_rate"])
@pytest.mark.parametrize("text,figure", [("7.5", 7.5), ("1,234.56", 1234.56), ("", 0)])
async def test_a_pasted_line_rate_is_read_as_written_and_a_blank_one_is_none(col, text, figure):
    status, _, lines = await _paste(col, text)
    # A line with no tax rate written takes the document's default taxes and carries no tax_rate key.
    assert status == 200 and lines[0].get(col, 0) == 0 and lines[1].get(col, 0) == figure


@pytest.mark.asyncio
@pytest.mark.parametrize("text,figure", [("7.5", 7.5), ("1,250", 1250), ("0", 0)])
async def test_a_pasted_quantity_is_read_as_written_and_a_blank_one_is_one(text, figure):
    status, _, lines = await _paste("quantity", text)
    assert status == 200 and lines[0]["quantity"] == 1 and lines[1]["quantity"] == figure


async def _adjust(text: str):
    from ui.app import app as ui_app
    write = AsyncMock(return_value=None)
    with patch("ui.api_client.adjust_item", write):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
            c.cookies.update({"celerp_token": make_test_token(role="owner")})
            r = await c.post("/api/items/item:1/adjust", data={"new_qty": text})
    return r, (write.call_args.args[2] if write.await_count else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", HOSTILE + ["abc", ""])
async def test_an_adjusted_quantity_that_is_no_number_is_refused_never_set_to_zero(text):
    r, sent = await _adjust(text)
    assert sent is None and "flash--error" in r.text


@pytest.mark.asyncio
async def test_an_adjusted_quantity_is_read_as_written():
    assert (await _adjust("1,250"))[1] == 1250
