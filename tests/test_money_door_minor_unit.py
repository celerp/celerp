# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""An amount typed at a money door that is finer than its currency's minor unit is refused by name
(acct.err_amount_minor_unit), never rounded into another figure: bulk payment, payment refund,
credit memo application and credit memo refund, a journal line (in the books' currency or another),
a transfer share and an import, in a 2-, 0- and 3-decimal currency."""
from __future__ import annotations

import uuid

import pytest

from test_money_stock_and_contact_invariants import _auth_company

# (books currency, an amount finer than its minor unit, a figure it keeps exactly)
FIGURES = [("USD", 10.004, 10.0), ("JPY", 100.5, 100.0), ("BHD", 1.1255, 1.125)]


async def _banks(client, h) -> list[dict]:
    banks = (await client.get("/accounting/bank-accounts", headers=h)).json()
    return banks if isinstance(banks, list) else banks["items"]


async def _bank(client, h) -> str:
    return (await _banks(client, h))[0]["chart_account_code"]


async def _doc(client, h, kind: str, total: float) -> str:
    r = await client.post("/docs", headers=h, json={"doc_type": kind, "total": total, "line_items": [
        {"name": "S", "quantity": 1, "unit_price": total, "line_total": total}]})
    assert r.status_code == 200, r.text
    eid = r.json()["id"]
    assert (await client.post(f"/docs/{eid}/finalize", headers=h)).status_code < 300
    return eid


async def _paid(client, h, eid: str):
    return (await client.get(f"/docs/{eid}", headers=h)).json().get("amount_paid")


def _refused(r) -> None:
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "acct.err_amount_minor_unit", r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("currency,fine,kept", FIGURES)
async def test_every_payment_door_refuses_an_amount_finer_than_the_minor_unit(client, session, currency, fine, kept):
    h = (await _auth_company(session, currency))["headers"]
    bank, day, key = await _bank(client, h), "2026-11-25", lambda: uuid.uuid4().hex

    inv = await _doc(client, h, "invoice", 500)
    _refused(await client.post("/docs/bulk-payment", headers=h, json={
        "doc_ids": [inv], "amount": fine, "payment_date": day, "bank_account": bank, "idempotency_key": key()}))
    assert not await _paid(client, h, inv)
    r = await client.post("/docs/bulk-payment", headers=h, json={
        "doc_ids": [inv], "amount": kept, "payment_date": day, "bank_account": bank, "idempotency_key": key()})
    assert r.status_code == 200 and await _paid(client, h, inv) == kept, r.text

    _refused(await client.post(f"/docs/{inv}/refund", headers=h, json={
        "payment_index": 0, "amount": fine, "payment_date": day, "idempotency_key": key()}))
    assert await _paid(client, h, inv) == kept

    inv2, cn = await _doc(client, h, "invoice", 500), await _doc(client, h, "credit_note", 300)
    _refused(await client.post(f"/docs/{cn}/apply-to-invoice", headers=h, json={
        "target_doc_id": inv2, "amount": fine, "date": day, "idempotency_key": key()}))
    assert not await _paid(client, h, inv2)

    cn2 = await _doc(client, h, "credit_note", 300)
    _refused(await client.post(f"/docs/{cn2}/cn-refund", headers=h, json={
        "amount": fine, "date": day, "bank_account": bank, "idempotency_key": key()}))
    assert not await _paid(client, h, cn2)


@pytest.mark.parametrize("currency,fine,kept", FIGURES)
def test_an_imported_amount_finer_than_the_minor_unit_is_refused_not_rounded(currency, fine, kept):
    from decimal import Decimal

    from fastapi import HTTPException

    from celerp_docs.migration_sink import _money

    with pytest.raises(HTTPException) as exc:
        _money(Decimal(str(fine)), currency)
    assert exc.value.detail["message_key"] == "acct.err_amount_minor_unit"
    assert _money(Decimal(str(kept)), currency) == kept


@pytest.mark.asyncio
@pytest.mark.parametrize("currency,fine,kept", FIGURES)
async def test_a_journal_line_and_a_transfer_share_finer_than_the_minor_unit_are_refused(client, session, currency, fine, kept):
    h = (await _auth_company(session, currency))["headers"]
    bank = await _bank(client, h)
    r = await client.post("/accounting/journal-entries", headers=h, json={
        "ts": "2026-09-20", "memo": "Fine", "idempotency_token": uuid.uuid4().hex, "entries": [
            {"account": bank, "debit": fine, "credit": 0}, {"account": "3100", "debit": 0, "credit": fine}]})
    _refused(r)
    r = await client.post("/accounting/bank-accounts", headers=h, json={
        "bank_name": "Second", "account_number": "0002", "bank_type": "checking", "currency": currency})
    assert r.status_code < 300, r.text
    other = r.json()
    first = [b for b in await _banks(client, h) if b["chart_account_code"] == bank][0]
    _refused(await client.post("/accounting/transfers", headers=h, json={
        "idempotency_key": uuid.uuid4().hex, "from_bank_id": first["id"], "to_bank_id": other["id"], "amount": kept,
        "date": "2026-09-21", "allocation": [{"fund": None, "amount": fine}]}))


@pytest.mark.asyncio
@pytest.mark.parametrize("currency,fine,kept", FIGURES)
async def test_a_journal_line_typed_in_another_currency_finer_than_its_minor_unit_is_refused(client, session, currency, fine, kept):
    h = (await _auth_company(session, "EUR"))["headers"]
    bank = await _bank(client, h)
    _refused(await client.post("/accounting/journal-entries", headers=h, json={
        "ts": "2026-09-20", "memo": "Fine abroad", "idempotency_token": uuid.uuid4().hex, "entries": [
            {"account": bank, "debit": fine, "credit": 0, "currency": currency, "rate": 2},
            {"account": "3100", "debit": 0, "credit": fine * 2}]}))


@pytest.mark.asyncio
async def test_a_payment_amount_that_is_not_a_number_is_refused_in_money_words(client, session):
    """A NaN payment amount is refused as not a number, in the money catalog's words, and
    nothing is paid; the money door gives the same answer to a non-finite figure."""
    from fastapi import HTTPException

    from celerp.services.money import money_value

    h = (await _auth_company(session, "USD"))["headers"]
    inv = await _doc(client, h, "invoice", 500)
    body = ('{"doc_ids": ["%s"], "amount": NaN, "payment_date": "2026-11-25", "bank_account": "%s",'
            ' "idempotency_key": "%s"}' % (inv, await _bank(client, h), uuid.uuid4().hex))
    r = await client.post("/docs/bulk-payment", content=body.encode(),
                          headers={**h, "content-type": "application/json"})
    assert r.status_code == 422 and r.json()["detail"]["message_key"] == "acct.err_not_a_number", r.text
    assert not await _paid(client, h, inv)
    for value in ("NaN", "Infinity"):
        with pytest.raises(HTTPException) as caught:
            money_value(value, "USD")
        assert caught.value.detail["message_key"] == "acct.err_not_a_number"
        assert caught.value.detail["params"]["value"] == value
