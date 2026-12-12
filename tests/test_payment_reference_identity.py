"""A payment's identity on a document: an online payment is its provider's charge id, so the
same charge delivered twice records once; a manual payment's reference is free text, so two
instalments that share it both record."""
import uuid

import pytest

from test_cost_follows_goods import _invoice
from test_invoice_unshipped_books import _lot

pytestmark = pytest.mark.asyncio


async def test_two_manual_instalments_with_one_reference_both_record(client, auth):
    sku = f"IDR-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 90.0)
    inv = await _invoice(client, auth, [(lot, sku, 2)])
    body = {"amount": 30.0, "method": "bank_transfer", "reference": "INV payment",
            "payment_date": "2026-12-01", "bank_account": "1111"}
    for _ in range(2):
        resp = await client.post(f"/docs/{inv}/payment", headers=auth["headers"], json=body)
        assert resp.status_code == 200, resp.text
    doc = (await client.get(f"/docs/{inv}", headers=auth["headers"])).json()
    assert [p["amount"] for p in doc["payments"] if p.get("status") != "deleted"] == [30.0, 30.0]


async def test_one_online_charge_records_once(client, auth):
    sku = f"IDS-{uuid.uuid4().hex[:4]}"
    lot = await _lot(client, auth, sku, 3, 90.0)
    inv = await _invoice(client, auth, [(lot, sku, 2)])
    body = {"amount": 30.0, "method": "stripe", "reference": "pi_identity_1",
            "payment_date": "2026-12-01", "bank_account": "1111"}
    first = await client.post(f"/docs/{inv}/payment", headers=auth["headers"], json=body)
    assert first.status_code == 200, first.text
    again = await client.post(f"/docs/{inv}/payment", headers=auth["headers"], json=body)
    assert again.status_code == 409, again.text
