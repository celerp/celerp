# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Xero connector tests."""
from __future__ import annotations

import os
os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

from datetime import datetime, timezone
import pytest
import respx
import httpx

from celerp.connectors.xero import XeroConnector
from celerp.connectors.base import SyncEntity


@pytest.fixture
def xero():
    return XeroConnector()


@pytest.mark.asyncio
async def test_sync_products_maps_fields(xero, ctx_xero, mock_upsert_item, xero_relay):
    with respx.mock:
        respx.get(f"{xero_relay}/Items").mock(
            return_value=httpx.Response(200, json={"Items": [
                {"ItemID": "abc", "Code": "XR-001", "Name": "Xero Widget",
                 "SalesDetails": {"UnitPrice": 15.0}, "PurchaseDetails": {"UnitPrice": 8.0}}
            ]})
        )
        result = await xero.sync_products(ctx_xero)
    assert result.created == 1
    item = mock_upsert_item.call_args[0][1]
    assert item.sku == "XR-001"


@pytest.mark.asyncio
async def test_sync_products_skips_no_code(xero, ctx_xero, mock_upsert_item, xero_relay):
    with respx.mock:
        respx.get(f"{xero_relay}/Items").mock(
            return_value=httpx.Response(200, json={"Items": [
                {"ItemID": "abc", "Code": "", "Name": "No Code Item"}
            ]})
        )
        result = await xero.sync_products(ctx_xero)
    assert result.skipped == 1
    mock_upsert_item.assert_not_called()


@pytest.mark.asyncio
async def test_sync_orders_filters_accrec(xero, ctx_xero, mock_upsert_invoice_xero, xero_relay, monkeypatch):
    async def _nothing_queued(*_args):
        return []

    monkeypatch.setattr("celerp.connectors.outbound_queue.queued_payloads", _nothing_queued)
    with respx.mock:
        respx.get(f"{xero_relay}/Invoices").mock(
            return_value=httpx.Response(200, json={"Invoices": [
                {"InvoiceID": "i1", "InvoiceNumber": "INV-001", "Type": "ACCREC"},
                {"InvoiceID": "i2", "InvoiceNumber": "BILL-001", "Type": "ACCPAY"},
            ]})
        )
        result = await xero.sync_orders(ctx_xero)
    assert result.created == 1
    assert result.skipped == 1


@pytest.mark.asyncio
async def test_calls_go_through_relay(xero, ctx_xero, mock_upsert_item, xero_relay):
    with respx.mock:
        route = respx.get(f"{xero_relay}/Items").mock(
            return_value=httpx.Response(200, json={"Items": []})
        )
        await xero.sync_products(ctx_xero)
    request = route.calls[0].request
    assert request.url.host == "relay.test"
    assert request.headers["X-Session-Token"] == "sess-1"
    assert request.headers["X-Instance-ID"] == "inst-1"
    assert "Authorization" not in request.headers
    assert "Xero-Tenant-Id" not in request.headers


@pytest.mark.asyncio
async def test_sync_products_incremental(xero, ctx_xero, mock_upsert_item, xero_relay):
    since = datetime(2026, 2, 1, tzinfo=timezone.utc)
    with respx.mock:
        route = respx.get(f"{xero_relay}/Items").mock(
            return_value=httpx.Response(200, json={"Items": []})
        )
        await xero.sync_products(ctx_xero, since=since)
    request = route.calls[0].request
    assert "If-Modified-Since" in request.headers


@pytest.mark.asyncio
async def test_invoices_before_the_start_date_are_not_fetched(ctx_xero, xero_relay, _db_engine):
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock, patch

    import httpx
    import respx

    from celerp.connectors.xero import XeroConnector

    with respx.mock, patch("celerp.connectors.upsert.upsert_invoice_from_xero", new=AsyncMock()):
        route = respx.get(f"{xero_relay}/Invoices").mock(return_value=httpx.Response(200, json={"Invoices": []}))
        await XeroConnector().sync_orders(ctx_xero, orders_from=datetime(2026, 9, 1, tzinfo=timezone.utc))
    assert route.calls[0].request.url.params["where"] == "Date>=DateTime(2026,09,01)"



class _ShiftingRelay:
    """A Xero list served in pages in no fixed order, where saving a record moves it. Once the
    first page has been served, `record` changes: saved and moved to the end ("moves-on") or the
    front ("moves-back"), or saved so it leaves the list ("leaves": a contact archived, an invoice
    dated before the start date), so the pages shift under the read. Every page reports the list's
    size in `pagination.itemCount`, as Xero does. A request with If-Modified-Since gets only the
    records saved since the read began, among those still in the list."""

    BEFORE = "2026-01-01T00:00:00"

    def __init__(self, key: str, ids: list[str], record: str, change: str):
        from celerp.connectors.xero import RECORD_IDS

        self.key, self.id_field = key, RECORD_IDS[key]
        self.rows = [{self.id_field: i, "Name": i, "Type": "ACCREC", "UpdatedDateUTC": self.BEFORE} for i in ids]
        self.record, self.change, self.saved = record, change, False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if "If-Modified-Since" in request.headers:
            rows = [r for r in self.rows if r["UpdatedDateUTC"] > self.BEFORE]
        else:
            rows = self.rows
        page = int(request.url.params.get("page", 1))
        body = rows[(page - 1) * 2:page * 2]
        pagination = {"page": page, "pageSize": 2, "pageCount": -(-len(rows) // 2), "itemCount": len(rows)}
        if not self.saved:
            self.saved = True
            row = next(r for r in self.rows if r[self.id_field] == self.record)
            self.rows.remove(row)
            row = {**row, "Name": f"{self.record} edited", "UpdatedDateUTC": "2026-12-07T01:00:00"}
            if self.change != "leaves":
                self.rows.insert(0 if self.change == "moves-back" else len(self.rows), row)
        return httpx.Response(200, json={"pagination": pagination, self.key: body})


@pytest.mark.asyncio
@pytest.mark.parametrize("record, change", [("A", "moves-on"), ("E", "moves-back")],
                         ids=["read-record-moves-on", "unread-record-moves-back"])
async def test_a_record_saved_in_xero_mid_sync_moves_no_record_out_of_the_read(
    xero, ctx_xero, mock_upsert_contact_xero, xero_relay, monkeypatch, record, change,
):
    """Saving a record while its list is paged moves it and shifts the records around it across
    pages: every record still syncs exactly once, the edited one in its saved version."""
    monkeypatch.setattr("celerp.connectors.xero._PAGE_SIZE", 2)
    with respx.mock:
        respx.get(f"{xero_relay}/Contacts").mock(
            side_effect=_ShiftingRelay("Contacts", ["A", "B", "C", "D", "E"], record, change))
        result = await xero.sync_contacts(ctx_xero)
    synced = [call.args[1] for call in mock_upsert_contact_xero.call_args_list]
    assert sorted(c["ContactID"] for c in synced) == ["A", "B", "C", "D", "E"], result.errors
    assert next(c for c in synced if c["ContactID"] == record)["Name"] == f"{record} edited"


async def _sync_contacts(xero, ctx, mocks):
    await xero.sync_contacts(ctx)
    return [call.args[1]["ContactID"] for call in mocks.contact.call_args_list]


async def _sync_invoices(xero, ctx, mocks):
    await xero.sync_orders(ctx)
    return [call.args[1]["InvoiceID"] for call in mocks.invoice.call_args_list]


async def _preview_invoices(xero, ctx, mocks):
    return [order.id for order in await xero.preview_orders(ctx, datetime(2026, 1, 1, tzinfo=timezone.utc))]


@pytest.mark.asyncio
@pytest.mark.parametrize("key, read", [("Contacts", _sync_contacts), ("Invoices", _sync_invoices),
                                       ("Invoices", _preview_invoices)],
                         ids=["sync-contacts", "sync-invoices", "preview-invoices"])
async def test_a_record_leaving_the_list_mid_read_takes_no_unread_record_with_it(
    xero, ctx_xero, mock_upsert_contact_xero, mock_upsert_invoice_xero, xero_relay, monkeypatch, key, read,
):
    """A record that leaves its list while the list is paged (a contact archived, an invoice
    moved before the start date) shifts the unread records onto pages already read: the read
    starts over, so every record still in the list is read once."""
    from types import SimpleNamespace

    async def _nothing_queued(*_args):
        return []

    monkeypatch.setattr("celerp.connectors.outbound_queue.queued_payloads", _nothing_queued)
    monkeypatch.setattr("celerp.connectors.xero._PAGE_SIZE", 2)
    mocks = SimpleNamespace(contact=mock_upsert_contact_xero, invoice=mock_upsert_invoice_xero)
    with respx.mock:
        respx.get(f"{xero_relay}/{key}").mock(side_effect=_ShiftingRelay(key, list("ABCDE"), "A", "leaves"))
        read_ids = await read(xero, ctx_xero, mocks)
    assert sorted(read_ids) == ["B", "C", "D", "E"]


@pytest.mark.asyncio
async def test_a_paged_read_without_its_list_size_is_not_taken_as_complete(
    xero, ctx_xero, mock_upsert_contact_xero, xero_relay, monkeypatch,
):
    """Pages that do not report the list's size cannot show a record leaving the list mid-read,
    so a read over more than one page of them stops by name, saving nothing."""
    from ui.i18n import t

    monkeypatch.setattr("celerp.connectors.xero._PAGE_SIZE", 2)
    rows = [{"ContactID": i, "UpdatedDateUTC": _ShiftingRelay.BEFORE} for i in "ABC"]

    def unsized(request):
        page = int(request.url.params["page"])
        return httpx.Response(200, json={"Contacts": rows[(page - 1) * 2:page * 2]})

    with respx.mock:
        respx.get(f"{xero_relay}/Contacts").mock(side_effect=unsized)
        result = await xero.sync_contacts(ctx_xero)
    assert result.errors == [t("connectors.xero_read_unsettled")]
    mock_upsert_contact_xero.assert_not_called()


@pytest.mark.asyncio
async def test_records_saved_through_every_read_stop_the_sync_by_name_saving_nothing(
    xero, ctx_xero, mock_upsert_contact_xero, xero_relay, monkeypatch,
):
    """A list whose records are saved during every read never gives a complete read: the sync
    says so and saves none of it, so the next sync reads it again."""
    from ui.i18n import t

    monkeypatch.setattr("celerp.connectors.xero._PAGE_SIZE", 2)
    requests, reads = [], []

    def busy(request):  # A is saved again before every request
        requests.append(request)
        closing = "If-Modified-Since" in request.headers
        reads.extend([] if closing or request.url.params["page"] != "1" else [request])
        a = {"ContactID": "A", "Name": "A", "UpdatedDateUTC": f"2026-12-07T01:00:{len(requests):02d}"}
        rows = [a] if closing else [a, {"ContactID": "B"}, {"ContactID": "C"}]
        page = 1 if closing else int(request.url.params["page"])
        return httpx.Response(200, json={"pagination": {"itemCount": len(rows)},
                                         "Contacts": rows[(page - 1) * 2:page * 2]})

    with respx.mock:
        respx.get(f"{xero_relay}/Contacts").mock(side_effect=busy)
        result = await xero.sync_contacts(ctx_xero)
    assert result.errors == [t("connectors.xero_read_unsettled")]
    assert len(reads) == 3
    mock_upsert_contact_xero.assert_not_called()
