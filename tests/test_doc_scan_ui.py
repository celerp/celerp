# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The document scan bar submits through the same proxy as the list scan bar: one batched
post to /docs/{id}/scan, the backend's own reply (failures, version, a run conflict)
passed straight back, and nothing sent for a blank field or a lost session."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from test_ui import _authed, ui_client  # noqa: F401  (ui_client is a fixture)
from ui.api_client import APIError

pytestmark = pytest.mark.asyncio


async def _post(ui_client, data, *, scan, cookies=True):
    with patch("ui.api_client.scan_codes", new=scan):
        ui_client.cookies.update(_authed() if cookies else {})
        return await ui_client.post("/docs/doc:INV-1/scan", data=data)


async def test_doc_scan_proxy_posts_batch(ui_client):
    results = [{"code": "A1", "line_id": "l1"}, {"code": "A1", "line_id": "l1"}, {"code": "B2", "line_id": "l2"}]
    scan = AsyncMock(return_value={"scanned": 3, "results": results, "failed": [], "version": 7})
    r = await _post(ui_client, {"barcode": "A1,A1,B2", "price_list": "Retail", "run_key": "run-1"}, scan=scan)
    assert r.status_code == 200, r.text
    assert r.json() == {"scanned": 3, "failed": [], "html": "", "version": 7, "lines": ["l1", "l2"],
                        "added": []}
    assert scan.await_args.args[1:] == ("docs", "doc:INV-1", "A1,A1,B2", "Retail", "run-1")


async def test_doc_scan_proxy_shows_a_refused_code_as_its_sentence(ui_client):
    """A code refused with a structured refusal (a quantity its unit does not allow) reaches the
    scan bar as the refusal's sentence, never as an object the page prints as "[object Object]"."""
    from celerp.accounting_roles import catalog_refusal

    refusal = catalog_refusal("documents.err_qty_required", label="P00")
    failed = [{"code": "P00", "reason": "invalid_quantity", "label": refusal},
              {"code": "X9", "reason": "unknown_code", "label": "X9: no matching barcode or SKU"}]
    scan = AsyncMock(return_value={"scanned": 0, "results": [], "failed": failed, "version": 3})
    r = await _post(ui_client, {"barcode": "P00,X9", "run_key": "run-1"}, scan=scan)
    assert r.status_code == 200, r.text
    labels = [f["label"] for f in r.json()["failed"]]
    assert labels == [refusal["message"], "X9: no matching barcode or SKU"]
    assert [f["code"] for f in r.json()["failed"]] == ["P00", "X9"]


async def test_doc_scan_proxy_preserves_run_conflict(ui_client):
    msg = "This scan run was already recorded against a different batch."
    err = APIError(409, msg, data={"code": "scan_run_conflict", "detail": msg, "version": 9})
    r = await _post(ui_client, {"barcode": "A1", "run_key": "run-1"}, scan=AsyncMock(side_effect=err))
    assert r.status_code == 409
    assert r.json() == {"code": "scan_run_conflict", "detail": msg, "version": 9}


async def test_doc_scan_proxy_blank_is_noop(ui_client):
    scan = AsyncMock()
    r = await _post(ui_client, {"barcode": "  ", "run_key": "run-1"}, scan=scan)
    assert r.status_code == 200
    assert r.json()["scanned"] == 0
    scan.assert_not_awaited()


async def test_doc_scan_proxy_requires_session(ui_client):
    scan = AsyncMock()
    r = await _post(ui_client, {"barcode": "A1"}, scan=scan, cookies=False)
    scan.assert_not_awaited()
    with patch("ui.api_client.scan_codes", new=AsyncMock()):
        expected = await ui_client.post("/lists/list:L1/scan", data={"barcode": "A1"})
    assert (r.status_code, r.headers.get("location")) == (expected.status_code, expected.headers.get("location"))
    assert r.status_code in (302, 303, 401)


async def test_doc_scan_failure_keeps_field(ui_client):
    r = await _post(ui_client, {"barcode": "A1", "run_key": "run-1"},
                    scan=AsyncMock(side_effect=APIError(503, "Service unavailable")))
    assert r.status_code == 503
    assert r.json() == {"detail": "Service unavailable"}


async def test_doc_page_scan_uses_batch_primitive():
    from fasthtml.common import to_xml
    from ui.routes.documents import _doc_detail

    doc = {"entity_id": "doc:mine", "id": "doc:mine", "doc_type": "invoice", "status": "draft", "line_items": []}
    html = to_xml(_doc_detail(doc))
    assert 'id="scan-bar-add"' in html
    assert "_CELERP_BASE + _CELERP_EID + '/scan'" in html


async def test_activity_hides_scan_runs():
    from ui.components.activity import _fields_changed_summary

    change = {"scan_runs": {"old": [], "new": [{"key": "run-1", "fp": "x", "scanned": 1, "failed": []}]}}
    assert _fields_changed_summary(change) == ""


_PRICED = [("invoice", ""), ("proforma", ""), ("memo", ""), ("credit_note", ""), ("list", "quotation")]
_UNPRICED = [("purchase_order", ""), ("subscription_po", ""), ("bill", ""), ("debit_note", ""),
             ("consignment_in", ""), ("production_order", ""), ("list", "transfer"), ("list", "audit"),
             ("list", "writeoff"), ("list", "shipping_doc")]


@pytest.mark.parametrize("doc_type,list_type", _PRICED + _UNPRICED)
async def test_price_list_sits_in_the_scan_bar_only_where_it_prices_the_lines(doc_type, list_type):
    """A draft whose lines a price list prices carries the selector inside the scan bar (one row,
    no toolbar row of its own); a purchasing, stock or production document carries none."""
    import re

    from fasthtml.common import to_xml
    from ui.routes.documents import _doc_detail

    doc = {"entity_id": "doc:mine", "id": "doc:mine", "doc_type": doc_type, "list_type": list_type,
           "status": "draft", "line_items": [], "price_list": "Retail"}
    html = to_xml(_doc_detail(doc, price_lists=[{"name": "Retail"}, {"name": "Wholesale"}]))
    bar = re.search(r'<div class="scan-bar">.*?id="scan-bar-status"', html, re.S)
    assert bar, "the scan bar renders with its status after its controls"
    assert 'class="line-toolbar"' not in html
    if (doc_type, list_type) in _PRICED:
        assert 'id="doc-price-list"' in bar.group(0)
    else:
        assert 'id="doc-price-list"' not in html and 'class="price-list-bar"' not in html
