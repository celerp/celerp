# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""
QuickBooks Online connector.

OAuth model: CelERP relay service holds one registered Intuit app.
Paying customers authorize via relay -> relay returns a short-lived
access_token injected into ConnectorContext.

QuickBooks token model:
  - Access tokens expire after 60 minutes
  - Refresh tokens expire after 100 days
  - store_handle = realmId (QB company ID)

API: QuickBooks Accounting API v3
Reference: https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities
"""
from __future__ import annotations

import logging
from datetime import datetime
from functools import partial
from typing import Any

import httpx

from celerp.accounting_roles import catalog_refusal
from celerp.connectors.http import RateLimitedClient
from celerp.connectors.execution import stored_line
from celerp.connectors.base import (
    ConnectorBase,
    ConnectorCategory,
    ConnectorContext,
    EntityFlow,
    FirstSync,
    GovernedChange,
    RemoteOrder,
    RemoteProduct,
    SyncDirection,
    SyncEntity,
    SyncResult,
    contact_matches,
    listed,
    store_holds_records,
)
import celerp.connectors.upsert as _upsert
from celerp.models.projections import strip_number
from celerp.modules.boundary import needs_modules
from ui.i18n import t
from decimal import Decimal

from celerp.services.money import (
    CURRENCY, document_line_amount, document_line_unit, rate_dp, round_money, round_places, to_decimal, to_float,
    to_stored_float,
)

log = logging.getLogger(__name__)

_API_BASE = "https://quickbooks.api.intuit.com/v3/company"
_PAGE_SIZE = 100


def _where(*clauses: str | None) -> str:
    """A QB query WHERE clause joining the given conditions, or nothing."""
    kept = [c for c in clauses if c]
    return f" WHERE {' AND '.join(kept)}" if kept else ""


def _since(since: datetime | None) -> str | None:
    """The condition of an incremental pull: changed after ``since``."""
    if since is None:
        return None
    if not isinstance(since, datetime):
        raise TypeError(f"Expected datetime, got {type(since).__name__}")
    return f"MetaData.LastUpdatedTime > '{since.isoformat()}'"


def _from_date(orders_from: datetime | None) -> str | None:
    """The condition keeping invoices dated on or after the connection's earliest order date."""
    return f"TxnDate >= '{orders_from.date().isoformat()}'" if orders_from else None


def _qb_sku(item: dict) -> str:
    """An item's SKU: its Sku, or its Name when it has none."""
    return (item.get("Sku") or item.get("Name") or "").strip()


_QB_ITEM_TYPES = ("Service", "Inventory", "NonInventory")


def _qb_item(item: dict) -> tuple[str, dict]:
    """An item as the import reads it: its SKU and itself. One without a type cannot be read."""
    if not item.get("Type") or not isinstance(item["Type"], str):
        raise ValueError("no Type")
    return _qb_sku(item), item


def _left_out(item: dict) -> dict | None:
    """Why an item of a type Celerp does not import is left out, with what to do; None for a
    category, which is a folder of items and not one itself."""
    if item["Type"] == "Category":
        return None
    kind = {"Group": "Bundle"}.get(item["Type"], item["Type"])  # as QuickBooks shows it
    return catalog_refusal("connectors.attention_item_type", service=QuickBooksConnector.display_name, type=kind)


def _qb_when(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def _base_url(ctx: ConnectorContext) -> str:
    realm_id = ctx.store_handle or ""
    if not realm_id:
        raise ValueError("ConnectorContext.store_handle (realmId) is required for QuickBooks")
    # realmId is an Intuit-issued numeric company id; reject anything else so it
    # can never be used to redirect the request away from the Intuit API host.
    if not realm_id.isdigit():
        raise ValueError("QuickBooks realmId must be numeric")
    return f"{_API_BASE}/{realm_id}"


def _headers(ctx: ConnectorContext) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {ctx.access_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _answered(data, entity: str) -> list[dict[str, Any]]:
    """The rows of one answer to a query for ``entity``. QuickBooks answers a query that finds
    nothing with neither a list nor a count; any other answer without the list of ``entity``
    is a failed read."""
    answer = data.get("QueryResponse") if isinstance(data, dict) else None
    if (isinstance(answer, dict) and entity not in answer
            and not answer.get("maxResults") and not answer.get("totalCount")
            and not any(isinstance(value, list) for value in answer.values())):
        return []
    return listed(answer, entity, QuickBooksConnector.display_name)


async def _query(ctx: ConnectorContext, sql: str) -> list[dict[str, Any]]:
    """Execute a QuickBooks query and return all rows."""
    base = _base_url(ctx)
    entity = sql.partition(" FROM ")[2].split()[0]
    results: list[dict[str, Any]] = []
    start = 1
    async with RateLimitedClient(require_execution=True) as client:
        while True:
            paginated = f"{sql} STARTPOSITION {start} MAXRESULTS {_PAGE_SIZE}"
            resp = await client.get(
                f"{base}/query",
                headers=_headers(ctx),
                params={"query": paginated, "minorversion": "65"},
            )
            resp.raise_for_status()
            rows = _answered(resp.json(), entity)
            results.extend(rows)
            if len(rows) < _PAGE_SIZE:
                break
            start += _PAGE_SIZE
    return results


async def _by_ids(ctx: ConnectorContext, entity: str, ids: list[str]) -> list[dict[str, Any]]:
    """The records of ``ids`` QuickBooks still has."""
    quoted = ",".join(f"'{i}'" for i in ids)
    return await _query(ctx, f"SELECT * FROM {entity} WHERE Id IN ({quoted})")


class QuickBooksConnector(ConnectorBase):
    name = "quickbooks"
    display_name = "QuickBooks"
    imported_doc_marker = "quickbooks_invoice_id"
    entity_flows = {
        "products": EntityFlow(inbound=("products",)),
        "invoices": EntityFlow(inbound=("orders",), outbound=("invoices_out",)),
        "contacts": EntityFlow(inbound=("contacts",)),
    }
    category = ConnectorCategory.ACCOUNTING
    conflict_strategy = {
        SyncEntity.PRODUCTS: "newest",
        SyncEntity.ORDERS: "platform",
        SyncEntity.CONTACTS: "merge",
    }

    async def same_store(self, ctx: ConnectorContext, records: list[dict]) -> bool:
        """Invoice, customer and item ids repeat across companies, so a sampled
        invoice counts only when its number (both stripped, as a record stores
        it) and total match what was imported, a sampled customer only when its
        contact details do, and a sampled item only when its SKU or name does."""
        def customer_id(record: dict) -> str:
            return str((record.get("attributes") or {}).get("quickbooks_id") or "")

        def item_id(record: dict) -> str:
            prefix = "quickbooks:item:"
            key = str(record.get("idempotency_key") or "")
            return key[len(prefix):] if key.startswith(prefix) else ""

        async def fetch(entity: str, ids: set[str]) -> dict[str, dict]:
            ids = {i for i in ids if i.isdigit()}
            if not ids:
                return {}
            return {str(r.get("Id")): r for r in await _by_ids(ctx, entity, sorted(ids))}

        invoices = await fetch("Invoice", {str(r.get("quickbooks_invoice_id") or "") for r in records})
        customers = await fetch("Customer", {customer_id(r) for r in records})
        items = await fetch("Item", {item_id(r) for r in records})
        matches = []
        for record in records:
            invoice = invoices.get(str(record.get("quickbooks_invoice_id") or ""))
            customer = customers.get(customer_id(record))
            item = items.get(item_id(record))
            if invoice is not None:
                ref_id = str(invoice.get("DocNumber") or f"quickbooks-{invoice['Id']}")
                matches.append(
                    strip_number(ref_id) == strip_number(str(record.get("ref_id") or ""))
                    and abs(to_decimal(to_float(invoice.get("TotalAmt"), tolerant=True)) - to_decimal(record.get("total"))) < Decimal("0.005")
                )
            elif customer is not None:
                matches.append(contact_matches(record, {
                    "name": customer.get("DisplayName") or " ".join(
                        p for p in (customer.get("GivenName", ""), customer.get("FamilyName", "")) if p
                    ).strip(),
                    "email": (customer.get("PrimaryEmailAddr") or {}).get("Address"),
                    "phone": (customer.get("PrimaryPhone") or {}).get("FreeFormNumber"),
                }))
            elif item is not None:
                matches.append(
                    bool(item.get("Name")) and item.get("Name") == record.get("name")
                    or bool(item.get("Sku")) and item.get("Sku") == record.get("sku")
                )
            else:
                matches.append(False)
        return store_holds_records(matches)

    # -- Products (Items in QB) ------------------------------------------------

    @needs_modules("celerp-inventory")
    async def sync_products(
        self, ctx: ConnectorContext, since: datetime | None = None,
        attention: list[dict] | None = None, first_sync: FirstSync | None = None,
    ) -> SyncResult:
        """
        Pull QuickBooks Items -> Celerp items.

        Mapping:
          Item.Sku / Item.Name  -> item.sku (Name used if no Sku)
          Item.Name             -> item.name
          Item.Description      -> item.description
          Item.UnitPrice        -> item.sale_price
          Item.PurchaseCost     -> item.cost_price
          Item.Id               -> idempotency_key
        """
        result = SyncResult(entity=SyncEntity.PRODUCTS)
        errors: list[str] = []
        failed: set[str] = set()
        pending: dict[str, dict] = {}
        processed: set[str] = set()
        unread: list[_upsert.UnreadRecord] = []

        try:
            held, since = _upsert.to_retry(attention, since)
            sql = f"SELECT * FROM Item{_where('Active = true', _since(since))}"
            items = await _upsert.with_retries(
                self, await _query(ctx, sql), held, "Id", partial(_by_ids, ctx, "Item"), unread)
        except httpx.HTTPStatusError as exc:
            result.errors = [f"QuickBooks API error: {exc}"]
            return result

        for item_id, label, (sku, qb_item) in _upsert.read_records(
                self, "Item", items, id_field="Id", name_field="Name", unread=unread,
                parse=_qb_item):
            processed.add(item_id)
            item_type = qb_item["Type"]
            if item_type not in _QB_ITEM_TYPES:
                if reason := _left_out(qb_item):
                    pending[item_id] = {"id": item_id, "label": label, "kind": "unsupported", "reason": reason}
                result.skipped += 1
                continue

            if not sku:
                pending[item_id] = _upsert.no_sku_entry(self, item_id, label)
                result.skipped += 1
                continue

            idempotency_key = f"quickbooks:item:{item_id}"
            sell_by = "service" if item_type == "Service" else "piece"

            try:
                from celerp_inventory.routes import ItemCreate
                item = ItemCreate(
                    sku=sku,
                    name=qb_item.get("Name") or sku,
                    description=qb_item.get("Description") or "",
                    sell_by=sell_by,
                    sale_price=to_float(qb_item.get("UnitPrice"), tolerant=True),
                    cost_price=to_float(qb_item.get("PurchaseCost"), tolerant=True),
                    idempotency_key=idempotency_key,
                )
                result.record(await _upsert.upsert_item(ctx.company_id, item, first_sync))
            except Exception as exc:
                _upsert.hold_unwritten(exc, self, key=item_id, label=label, pending=pending, errors=errors, failed=failed)

        _upsert.hold_unread(pending, unread)
        result.errors = errors or None
        result.attention = _upsert.carried_attention(attention, pending, processed, failed)
        log.info(
            "quickbooks.sync_products company=%s created=%d skipped=%d errors=%d",
            ctx.company_id, result.created, result.skipped, len(errors),
        )
        return result

    async def preview_products(self, ctx: ConnectorContext) -> list[RemoteProduct]:
        items = await _query(ctx, f"SELECT * FROM Item{_where('Active = true')}")
        unread: list[_upsert.UnreadRecord] = []
        read = _upsert.read_records(self, "Item", items, id_field="Id", name_field="Name", unread=unread, parse=_qb_item)
        unread += [_upsert.UnreadRecord(key, label, self.display_name, reason) for key, label, (_, i) in read
                   if i["Type"] not in _QB_ITEM_TYPES and (reason := _left_out(i))]
        return [*(RemoteProduct(
            key=key, product_id=key, variation_id=None, sku=sku,
            name=i.get("Name") or "", description=i.get("Description"),
            price=to_float(i.get("UnitPrice"), tolerant=True),
            modified=_qb_when((i.get("MetaData") or {}).get("LastUpdatedTime")),
        ) for key, _, (sku, i) in read if i["Type"] in _QB_ITEM_TYPES), *unread]

    async def preview_orders(self, ctx: ConnectorContext, orders_from: datetime) -> list[RemoteOrder]:
        invoices = await _query(ctx, f"SELECT * FROM Invoice{_where(_from_date(orders_from))}")
        unread: list[_upsert.UnreadRecord] = []
        read = _upsert.read_records(
            self, "Invoice", invoices, id_field="Id", name_field="DocNumber", unread=unread)
        return [*(RemoteOrder(
            id=key, number=str(inv.get("DocNumber") or key),
            status="paid" if to_float(inv.get("Balance"), tolerant=True) == 0 else "open",
            created=_qb_when(inv.get("TxnDate")), total=to_float(inv.get("TotalAmt"), tolerant=True),
            currency=(inv.get("CurrencyRef") or {}).get("value"), posts=False,
        ) for key, _, inv in read), *unread]

    # -- Invoices / Orders -----------------------------------------------------

    @needs_modules("celerp-docs")
    async def sync_orders(
        self, ctx: ConnectorContext, since: datetime | None = None,
        orders_from: datetime | None = None, first_sync: FirstSync | None = None,
        attention: list[dict] | None = None,
    ) -> SyncResult:
        """
        An invoice issued under a tax authority obligation is never rewritten: a payment the
        platform reports is recorded on it, and a credit or a changed invoice goes on the
        result's attention list for a person; ``attention`` is the list the run before left.

        Pull QuickBooks Invoices -> Celerp documents, none dated before ``orders_from``.

        Mapping:
          Invoice.DocNumber       -> doc.ref_id
          Invoice.CustomerRef     -> customer lookup/create
          Invoice.Line            -> doc line_items
          Invoice.Balance         -> used to determine status
          Invoice.Id              -> idempotency_key
        """
        result = SyncResult(entity=SyncEntity.ORDERS)
        errors: list[str] = []
        failed: set[str] = set()
        pending: dict[str, dict] = {}
        processed: set[str] = set()
        unread: list[_upsert.UnreadRecord] = []

        try:
            held, since = _upsert.to_retry(attention, since)
            sql = f"SELECT * FROM Invoice{_where(_since(since), _from_date(orders_from))}"
            invoices = await _upsert.with_retries(
                self, await _query(ctx, sql), held, "Id", partial(_by_ids, ctx, "Invoice"), unread)
        except httpx.HTTPStatusError as exc:
            result.errors = [f"QuickBooks API error: {exc}"]
            return result

        for invoice_id, label, inv in _upsert.read_records(
                self, "Invoice", invoices, id_field="Id", name_field="DocNumber", unread=unread):
            processed.add(invoice_id)
            try:
                result.record(await _upsert.upsert_invoice_from_quickbooks(ctx.company_id, inv, first_sync))
            except GovernedChange as change:
                _upsert.hold_issued_change(pending, attention, invoice_id, str(inv.get("DocNumber") or invoice_id), change)
            except Exception as exc:
                _upsert.hold_unwritten(exc, self, key=invoice_id, label=label, pending=pending, errors=errors, failed=failed)

        _upsert.hold_unread(pending, unread)
        result.errors = errors or None
        result.attention = await _upsert.invoices_awaiting_issue(
            ctx.company_id, self.name
        ) + await _upsert.issued_change_attention(
            ctx.company_id, self, attention, pending, processed, failed)
        log.info(
            "quickbooks.sync_orders company=%s created=%d skipped=%d errors=%d",
            ctx.company_id, result.created, result.skipped, len(errors),
        )
        return result

    # -- Contacts --------------------------------------------------------------

    @needs_modules("celerp-contacts")
    async def sync_contacts(self, ctx: ConnectorContext, since: datetime | None = None,
                            attention: list[dict] | None = None) -> SyncResult:
        """Pull QuickBooks Customers -> Celerp CRM contacts."""
        result = SyncResult(entity=SyncEntity.CONTACTS)
        errors: list[str] = []
        failed: set[str] = set()
        pending: dict[str, dict] = {}
        unread: list[_upsert.UnreadRecord] = []

        try:
            held, since = _upsert.to_retry(attention, since)
            sql = f"SELECT * FROM Customer{_where('Active = true', _since(since))}"
            customers = await _upsert.with_retries(
                self, await _query(ctx, sql), held, "Id", partial(_by_ids, ctx, "Customer"), unread)
        except httpx.HTTPStatusError as exc:
            result.errors = [f"QuickBooks API error: {exc}"]
            return result

        for contact_id, label, customer in _upsert.read_records(
                self, "Customer", customers, id_field="Id", name_field="DisplayName", unread=unread):
            try:
                result.record(await _upsert.unless_deleted(
                    _upsert.upsert_contact_from_quickbooks(ctx.company_id, customer)))
            except Exception as exc:
                _upsert.hold_unwritten(exc, self, key=contact_id, label=label, pending=pending, errors=errors, failed=failed)

        _upsert.hold_unread(pending, unread)
        result.errors = errors or None
        result.attention = _upsert.carried_attention(attention, pending, set(), failed)
        return result

    # -- Outbound: Invoices push -----------------------------------------------

    @needs_modules("celerp-docs")
    async def sync_invoices_out(self, ctx: ConnectorContext) -> SyncResult:
        """Push Celerp invoices -> QuickBooks (outbound). One QuickBooks cannot hold at its own
        total is not sent: it waits on the attention list with what to do."""
        result = SyncResult(entity=SyncEntity.INVOICES, direction=SyncDirection.OUTBOUND)
        errors: list[str] = []
        realm_id = (ctx.extra or {}).get("realm_id") or ctx.store_handle
        if not realm_id or not str(realm_id).isdigit():
            result.errors = ["A numeric realm_id is required for QuickBooks outbound invoice sync"]
            return result

        try:
            invoices = await _upsert.list_unsynced_invoices(ctx.company_id, platform="quickbooks")
        except Exception as exc:
            result.errors = [stored_line(exc, self.name, "Failed to load invoices")]
            return result

        held = {inv["entity_id"]: reason for inv in invoices if (reason := _upsert.push_hold(inv, self.display_name))}
        sendable = [inv for inv in invoices if inv["entity_id"] not in held]
        us, item, only = False, None, None
        if sendable:
            try:
                us = any(row.get("Country") == "US" for row in await _query(ctx, "SELECT * FROM CompanyInfo"))
                # Without multicurrency QuickBooks takes no currency and reads every amount as its own.
                for prefs in [row.get("CurrencyPrefs") or {} for row in await _query(ctx, "SELECT * FROM Preferences")]:
                    if not prefs.get("MultiCurrencyEnabled"):
                        only = (prefs.get("HomeCurrency") or {}).get("value")
                # QuickBooks ignores the amount of a line with no item; Services is the one it starts with.
                item = next((row["Id"] for row in await _query(
                    ctx, "SELECT * FROM Item WHERE Name = 'Services' AND Active = true")), None)
            except Exception as exc:
                result.errors = [stored_line(exc, self.name, "Failed to load items")]
                return result
        for inv in sendable:
            if item is None:
                held[inv["entity_id"]] = t("connectors.attention_push_item")
            elif only and inv.get(CURRENCY) != only:
                held[inv["entity_id"]] = t("connectors.attention_push_currency", currency=inv.get(CURRENCY), only=only)
        sendable = [inv for inv in sendable if inv["entity_id"] not in held]
        result.attention = [_upsert.push_attention(inv, held[inv["entity_id"]])
                            for inv in invoices if inv["entity_id"] in held]

        base = f"{_API_BASE}/{realm_id}"
        async with RateLimitedClient(require_execution=True) as client:
            for inv in sendable:
                try:
                    currency = inv.get(CURRENCY)
                    priced = []
                    for line in _upsert.push_lines(inv):
                        amount, quantity = document_line_amount(line, currency) or 0, float(line.get("quantity", 1))
                        # QuickBooks holds no line discount, so the price is the one after it. It refuses
                        # a line that does not multiply out to its amount, so such a line goes as one.
                        price = document_line_unit(line, currency) if line.get("discount_pct") else line.get("unit_price", 0)
                        price = round_places(price or 0, rate_dp(currency))
                        if round_money(price * to_decimal(quantity), currency) != amount:
                            quantity, price = 1.0, amount
                        priced.append((line, amount, quantity, price))
                    line_items = [
                        {
                            "DetailType": "SalesItemLineDetail",
                            "Amount": to_stored_float(amount, posted=True),
                            "Description": line.get("description", ""),
                            "SalesItemLineDetail": {
                                "ItemRef": {"value": item},
                                **({"TaxCodeRef": {"value": "NON"}} if us else {}),
                                "Qty": quantity,
                                "UnitPrice": to_stored_float(price, posted=True),
                            },
                        }
                        for line, amount, quantity, price in priced
                    ]
                    if inv.get("discount"):
                        line_items.append({"DetailType": "DiscountLineDetail", "Amount": inv["discount"],
                                           "DiscountLineDetail": {"PercentBased": False}})
                    payload = {
                        "CustomerRef": {"value": inv["customer_external_id"]},
                        "CurrencyRef": {"value": currency},
                        # A US company takes no such field; its lines say NON instead.
                        **({} if us else {"GlobalTaxCalculation": "NotApplicable"}),
                        "Line": line_items,
                        "DocNumber": inv.get("ref_id"),
                    }
                    resp = await client.post(
                        f"{base}/invoice",
                        headers=_headers(ctx),
                        params={"minorversion": "65"},
                        json=payload,
                    )
                    resp.raise_for_status()
                    # Write-back: stamp the returned QB invoice id so the next run's
                    # list_unsynced_invoices skips this doc — never created in QB twice.
                    qb_id = ((resp.json() or {}).get("Invoice") or {}).get("Id")
                    if qb_id and inv.get("entity_id"):
                        await _upsert.mark_doc_pushed(ctx.company_id, inv["entity_id"], "quickbooks", qb_id)
                    result.created += 1
                except Exception as exc:
                    errors.append(stored_line(exc, self.name, f"Invoice {inv.get('ref_id')}"))

        result.errors = errors or None
        log.info(
            "quickbooks.sync_invoices_out company=%s created=%d errors=%d",
            ctx.company_id, result.created, len(errors),
        )
        return result
