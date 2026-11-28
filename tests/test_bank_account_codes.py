# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Bank accounts get their chart code automatically, with no limit on how many a
company holds. Every code is unique, stays inside the 1110 bank block (its leading
number is a bank code, so range tests still classify it as cash), and the codes sort
in the order the accounts were added."""

from __future__ import annotations

import re

import pytest


async def _owner(client) -> dict:
    r = await client.post("/auth/register", json={
        "company_name": "Many Banks Co", "email": "many-banks@test.example",
        "name": "Owner", "password": "pwvalid1",
    })
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_more_than_a_hundred_bank_accounts_get_valid_sorted_codes(client):
    headers = await _owner(client)
    seeded = [a["code"] for a in (await client.get("/accounting/chart", headers=headers)).json()["items"]
              if "1110" < a["code"] < "1120"]
    codes = []
    for n in range(105):
        r = await client.post("/accounting/bank-accounts", json={
            "bank_name": f"Bank {n}", "account_number": f"{n:04d}",
            "bank_type": "checking", "currency": "USD"}, headers=headers)
        assert r.status_code == 200, (n, r.text)
        codes.append(r.json()["chart_account_code"])
    assert len(set(codes)) == len(codes)
    assert codes == sorted(codes)
    assert all(1110 <= int(re.match(r"\d+", c).group()) <= 1119 for c in codes)
    assert all(c < "1120" for c in codes)
    r = await client.get("/accounting/chart", headers=headers)
    assert r.status_code == 200, r.text
    chart = {a["code"]: a for a in r.json()["items"]}
    assert all(chart[c]["parent_code"] == "1110" for c in codes)
    in_block = [code for code in chart if "1110" < code < "1120"]
    assert in_block == seeded + codes


@pytest.mark.parametrize("stem, below", [("111", "1120"), ("1015-", "1015."), ("BANK-", "BANK.")])
def test_codes_keep_sorting_in_the_order_added_past_a_thousand_bank_accounts(stem, below):
    from celerp_accounting.import_service import _bank_code
    codes = [_bank_code(stem, n) for n in range(1, 10000)]
    assert len(set(codes)) == len(codes)
    assert codes == sorted(codes)
    assert all(c.startswith(stem) and c < below for c in codes)


async def test_a_ledger_account_keeps_its_bank_accounts_in_one_currency(client):
    """A second bank account on a ledger account is kept in the first one's currency: one in
    another currency is refused, naming the banks, when added or when its currency changes,
    and nothing is written."""
    headers = await _owner(client)

    async def add(name: str, currency: str, code: str | None = None):
        return await client.post("/accounting/bank-accounts", json={
            "bank_name": name, "account_number": "0001", "bank_type": "checking", "currency": currency,
            **({"account_code": code} if code else {})}, headers=headers)

    euro = await add("Euro Bank", "EUR")
    assert euro.status_code == 200, euro.text
    code = euro.json()["chart_account_code"]
    pound = await add("Pound Bank", "GBP", code)
    assert pound.status_code == 422, pound.text
    detail = pound.json()["detail"]
    assert detail["message_key"] == "acct.err_bank_code_mixed_currencies"
    assert "Euro Bank (EUR)" in detail["message"] and "Pound Bank (GBP)" in detail["message"]
    twin = await add("Euro Twin", "EUR", code)
    assert twin.status_code == 200, twin.text
    r = await client.patch(f"/accounting/bank-accounts/{twin.json()['id']}", json={"currency": "GBP"}, headers=headers)
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "acct.err_bank_code_mixed_currencies", r.text
    banks = (await client.get("/accounting/bank-accounts", headers=headers)).json()["items"]
    assert sorted((b["bank_name"], b["currency"]) for b in banks if b["chart_account_code"] == code) == [
        ("Euro Bank", "EUR"), ("Euro Twin", "EUR")]
