# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A document's typed money is kept as typed or refused by name, never rounded into another figure.

Shipping, a flat discount, a tax with no rate and a given total are typed amounts: one finer
than the document currency's minor unit is refused (acct.err_amount_minor_unit) on create and
on a draft edit, and nothing is recorded. A draft edit that names only computed figures
(subtotal, discount amount, total) does not store them: the document's money is worked out
from its lines and header inputs, as every other edit does.
"""
from __future__ import annotations

import os

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import pytest

from test_helpers import doc_version
from test_money_stock_and_contact_invariants import _auth_company

_LINE = {"description": "Service", "quantity": 1, "unit_price": 100.0}


async def _draft(client, headers, **extra) -> str:
    r = await client.post("/docs", headers=headers, json={"doc_type": "invoice", "line_items": [_LINE], **extra})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _patch(client, headers, doc_id, changes: dict):
    return await client.patch(f"/docs/{doc_id}", headers=headers, json={
        "expected_version": await doc_version(client, headers, doc_id),
        "fields_changed": {k: {"new": v} for k, v in changes.items()}})


def _refused_minor_unit(r) -> None:
    assert r.status_code == 422, r.text
    assert "err_amount_minor_unit" in r.text or "minor unit" in r.text.lower(), r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"shipping": "5.005"},
    {"discount": 1.005, "discount_type": "flat"},
    {"tax": 1.005},
    {"total": 1000.005},
    {"subtotal": 99.999},
])
async def test_a_draft_edit_finer_than_the_currency_is_refused_and_nothing_recorded(client, session, changes):
    auth = await _auth_company(session)
    doc_id = await _draft(client, auth["headers"])
    before = (await client.get(f"/docs/{doc_id}", headers=auth["headers"])).json()
    _refused_minor_unit(await _patch(client, auth["headers"], doc_id, changes))
    after = (await client.get(f"/docs/{doc_id}", headers=auth["headers"])).json()
    assert after["version"] == before["version"]
    assert {k: after.get(k) for k in ("subtotal", "shipping", "discount", "tax", "total")} == \
        {k: before.get(k) for k in ("subtotal", "shipping", "discount", "tax", "total")}


@pytest.mark.asyncio
async def test_a_draft_edit_naming_only_a_total_keeps_the_figures_worked_out_from_the_lines(client, session):
    auth = await _auth_company(session)
    doc_id = await _draft(client, auth["headers"])
    r = await _patch(client, auth["headers"], doc_id, {"total": 5.0, "subtotal": 5.0})
    assert r.status_code == 200, r.text
    doc = (await client.get(f"/docs/{doc_id}", headers=auth["headers"])).json()
    assert doc["subtotal"] == 100.0 and doc["total"] == 100.0


@pytest.mark.asyncio
async def test_typed_amounts_at_the_currency_precision_are_kept_exactly(client, session):
    auth = await _auth_company(session)
    doc_id = await _draft(client, auth["headers"])
    r = await _patch(client, auth["headers"], doc_id, {"shipping": "5.05", "discount": 1.25, "discount_type": "flat"})
    assert r.status_code == 200, r.text
    doc = (await client.get(f"/docs/{doc_id}", headers=auth["headers"])).json()
    assert doc["discount_amount"] == 1.25 and doc["total"] == 103.8


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{"shipping": 5.005}, {"discount": 1.005}, {"tax": 1.005}, {"total": 1000.005}])
async def test_a_create_finer_than_the_currency_is_refused(client, session, extra):
    auth = await _auth_company(session)
    r = await client.post("/docs", headers=auth["headers"], json={"doc_type": "invoice", "line_items": [_LINE], **extra})
    _refused_minor_unit(r)
