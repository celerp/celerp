# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""
Xero connector.

OAuth model: CelERP relay service holds one registered Xero app.
Paying customers authorize via relay, and the relay keeps the Xero
connection. API calls are sent to the relay, which forwards them to the
Xero Accounting API for the connected organisation.

Xero token model:
  - Access tokens expire after 30 minutes
  - Refresh tokens are long-lived (rotate on each refresh)
  - One token per (instance_id, tenant_id)

API version: Xero Accounting API v2 (https://api.xero.com/api.xro/2.0)
"""
from __future__ import annotations

import logging
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

import httpx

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
    follow_pages,
)
import celerp.connectors.upsert as _upsert
from celerp.importers.adapters.exports.xero import RECORD_IDS
from celerp.modules.boundary import needs_modules
from celerp.services.money import to_decimal, to_float

if TYPE_CHECKING:
    from celerp.connectors.outbound_queue import OutboundOperation

log = logging.getLogger(__name__)

_PAGE_SIZE = 100
_READS = 5  # whole reads of a paged list tried before a sync whose records keep changing stops
# How far before its first page a read's closing pass looks back, so a clock ahead of Xero's
# never hides a record saved during the read; a record re-sent unchanged costs nothing.
_CLOCK_MARGIN = timedelta(minutes=5)


class XeroReadUnsettled(ValueError):
    """Xero records kept being saved while their list was read, so no complete read was had.
    A ValueError, so every caller that answers a failed store read by name answers this too."""


def _api_base() -> str:
    from celerp.gateway.state import relay_http_url
    return f"{relay_http_url()}/connectors/xero/api"


# Longer than the relay's own 30s timeout for Xero, so the relay normally
# settles the outcome of a call before the desktop gives up on it.
_RELAY_TIMEOUT_S = 45.0


# Resending a create with the same Idempotency-Key is safe only while Xero still
# remembers the key; past this age Celerp looks the invoice up instead.
_KEY_WINDOW = timedelta(minutes=6)


def _invoice_request(inv: dict) -> dict:
    return {
        "Invoices": [{
            "Type": "ACCREC",
            "InvoiceNumber": inv["ref_id"],
            "Contact": {"ContactID": inv.get("customer_external_id") or inv.get("customer_name", "")},
            "LineItems": [
                {
                    "Description": line.get("description", ""),
                    "Quantity": float(line.get("quantity", 1)),
                    "UnitAmount": to_float(line.get("unit_price", 0)),
                    "LineAmount": to_float(line.get("total", 0)),
                }
                for line in (inv.get("line_items") or [])
            ],
            "Status": "AUTHORISED",
        }]
    }


def _new_attempt(state: dict) -> dict:
    return {
        **state,
        "idempotency_key": uuid.uuid4().hex,
        "attempted_at": datetime.now(timezone.utc).isoformat(),
    }


def _line_signatures(invoice: dict) -> Counter:
    def number(value) -> Decimal:
        return to_decimal(value)

    return Counter(
        (line.get("Description") or "", number(line.get("Quantity")),
         number(line.get("UnitAmount")), number(line.get("LineAmount")))
        for line in invoice.get("LineItems") or []
    )


def _is_sent_invoice(remote: dict, sent: dict) -> bool:
    """Whether a Xero invoice with the sent number is the one Celerp created.

    Every field Xero echoes back must match: a wrong link is permanent, while a
    miss only parks the invoice for review. Status is not compared, since the
    invoice may since have been paid."""
    try:
        return (
            remote.get("Type") == sent["Type"]
            and remote.get("InvoiceNumber") == sent["InvoiceNumber"]
            and (remote.get("Contact") or {}).get("ContactID") == sent["Contact"]["ContactID"]
            and _line_signatures(remote) == _line_signatures(sent)
        )
    except (InvalidOperation, TypeError):
        return False


def _where_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _validation_message(resp: httpx.Response) -> str:
    try:
        body = resp.json() or {}
    except ValueError:
        body = {}
    messages = [
        error.get("Message")
        for element in body.get("Elements") or []
        for error in element.get("ValidationErrors") or []
        if error.get("Message")
    ]
    return "Xero rejected it: " + ("; ".join(messages) or body.get("Message") or "invalid invoice")


def _headers() -> dict[str, str]:
    from celerp.gateway.state import relay_session_headers
    return {
        **relay_session_headers(),
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _from_date(orders_from: datetime | None) -> str | None:
    """The Xero filter keeping invoices dated on or after the connection's earliest order date."""
    if orders_from is None:
        return None
    return f"Date>=DateTime({orders_from.year},{orders_from.month:02d},{orders_from.day:02d})"


def xero_when(value) -> datetime | None:
    """A Xero date, ISO ("2026-09-01T00:00:00") or JSON ("/Date(1788220800000+0000)/")."""
    import re
    from datetime import timezone

    if not value:
        return None
    match = re.match(r"/Date\((-?\d+)", str(value))
    if match:
        return datetime.fromtimestamp(int(match.group(1)) / 1000, tz=timezone.utc)
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def invoice_identity(invoice_id: str) -> tuple[str, str]:
    """The state field and value a Celerp document carries for one Xero invoice, whichever
    way it arrived: synced from Xero, pushed to it, or read from a Xero snapshot. A sync
    that finds a document by it leaves that document as it is."""
    return XeroConnector.imported_doc_marker, str(invoice_id)


def contact_identity(contact_id: str) -> tuple[str, str]:
    """The state field and value a Celerp contact carries for one Xero contact, whether a
    sync created it or a Xero snapshot did: the key a sync finds the contact by and updates."""
    return "idempotency_key", f"xero:contact:{contact_id}"


def item_identity(item_id: str) -> tuple[str, str]:
    """The state field and value a Celerp item carries for one Xero item, whether a sync
    created it or a Xero snapshot did: the key a sync finds the item by and updates."""
    return "idempotency_key", f"xero:item:{item_id}"


class XeroConnector(ConnectorBase):
    name = "xero"
    display_name = "Xero"
    store_scoped_ids = False  # Xero ids are unique across all organisations
    imported_doc_marker = "xero_invoice_id"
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

    # -- Internal helpers ------------------------------------------------------

    async def _paginate(
        self,
        ctx: ConnectorContext,
        path: str,
        key: str,
        since: datetime | None = None,
        paginated: bool = True,
        where: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch a resource, each record once. Endpoints that return the full set in one
        response (Items) pass paginated=False and are fetched in a single request.

        Xero pages Invoices and Contacts in no fixed order, saving a record moves it, and a
        record can leave the list (a contact archived, an invoice moved out of *where*), so a
        change made while the pages are read can shift an unread record onto a page already
        read. A list longer than one page is therefore read until a whole read holds every
        record the read before it held: a record a change hid from one read is in the other,
        and a record that left is missing from the later one, so the list is read again. The
        read that passes is then checked by one closing pass of the records modified since the
        read before it began: one saved after its own page was read starts the read over; one
        only the closing pass saw (created meanwhile) is added. A record saved before both of
        those reads is read as saved by both, so the pass leaves it out, and a burst of saves
        early on does not keep every later read from settling."""
        async with RateLimitedClient(timeout=_RELAY_TIMEOUT_S, require_execution=True) as client:
            if not paginated:
                return await self._pages(client, path, key, since, where, paginated=False)
            id_field = RECORD_IDS[key]
            began: datetime | None = None
            held: set[str] | None = None
            for _ in range(_READS):
                before, began = began, datetime.now(timezone.utc) - _CLOCK_MARGIN
                rows = await self._pages(client, path, key, since, where)
                records = {row[id_field]: row for row in rows}
                whole = len(rows) < _PAGE_SIZE or (held is not None and held <= records.keys())
                held = set(records)
                if not whole:
                    continue
                closing = await self._pages(client, path, key, before or began, where)
                if len(closing) < _PAGE_SIZE and all(
                        records.setdefault(row[id_field], row) == row for row in closing):
                    return list(records.values())
        from ui.i18n import t

        raise XeroReadUnsettled(t("connectors.xero_read_unsettled"))

    async def _pages(self, client, path: str, key: str, since: datetime | None, where: str | None,
                     paginated: bool = True) -> list[dict[str, Any]]:
        """Every page of one read of *path*, modified since *since* when given."""
        headers = _headers()
        if since:
            headers["If-Modified-Since"] = since.strftime("%a, %d %b %Y %H:%M:%S GMT")

        async def ask(params: dict[str, Any]) -> tuple[list, dict[str, Any] | None]:
            resp = await client.get(f"{_api_base()}{path}", headers=headers, params=params)
            resp.raise_for_status()
            items = resp.json().get(key, [])
            more = paginated and len(items) >= _PAGE_SIZE
            return items, {**params, "page": params["page"] + 1} if more else None

        first = {"page": 1, "pageSize": _PAGE_SIZE} if paginated else {}
        return await follow_pages(ask, {**first, "where": where} if where else first)

    # -- Products (Items in Xero) ----------------------------------------------

    @needs_modules("celerp-inventory")
    async def sync_products(
        self, ctx: ConnectorContext, since: datetime | None = None,
        attention: list[dict] | None = None, first_sync: FirstSync | None = None,
    ) -> SyncResult:
        """
        Pull Xero Items -> Celerp items.

        Mapping:
          Item.Code          -> item.sku
          Item.Name          -> item.name
          Item.Description   -> item.description
          Item.SalesDetails.UnitPrice -> item.sale_price
          Item.PurchaseDetails.UnitPrice -> item.cost_price
          Item.ItemID        -> idempotency_key
        """
        result = SyncResult(entity=SyncEntity.PRODUCTS)
        errors: list[str] = []
        pending: dict[str, dict] = {}
        processed: set[str] = set()

        try:
            items = await self._paginate(ctx, "/Items", "Items", since=since, paginated=False)
        except httpx.HTTPStatusError as exc:
            result.errors = [f"Xero API error: {exc}"]
            return result

        for xero_item in items:
            sku = (xero_item.get("Code") or "").strip()
            if not sku:
                result.skipped += 1
                continue

            _, idempotency_key = item_identity(xero_item["ItemID"])

            try:
                from celerp_inventory.routes import ItemCreate
                item = ItemCreate(
                    sku=sku,
                    name=xero_item.get("Name") or sku,
                    description=xero_item.get("Description") or "",
                    sell_by="piece",
                    sale_price=to_float((xero_item.get("SalesDetails") or {}).get("UnitPrice"), tolerant=True),
                    cost_price=to_float((xero_item.get("PurchaseDetails") or {}).get("UnitPrice"), tolerant=True),
                    idempotency_key=idempotency_key,
                )
                await _upsert.import_accounting_item(ctx, self, item, result=result, pending=pending,
                                                     processed=processed, first_sync=first_sync)
            except Exception as exc:
                errors.append(stored_line(exc, self.name, f"SKU {sku}"))

        result.errors = errors or None
        result.attention = _upsert.carried_attention(attention, pending, processed)
        log.info(
            "xero.sync_products company=%s created=%d skipped=%d errors=%d",
            ctx.company_id, result.created, result.skipped, len(errors),
        )
        return result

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

        Pull Xero Invoices (ACCREC type) -> Celerp documents, none dated before
        ``orders_from``.

        Mapping:
          Invoice.InvoiceNumber  -> doc.ref_id
          Invoice.Contact.Name   -> customer_name
          Invoice.LineItems      -> doc line_items
          Invoice.Status         -> doc.status (PAID->paid, AUTHORISED->final, DRAFT->draft)
          Invoice.InvoiceID      -> idempotency_key
        """
        from celerp.connectors.outbound_queue import queued_payloads

        result = SyncResult(entity=SyncEntity.ORDERS)
        errors: list[str] = []
        pending: dict[str, dict] = {}
        processed: set[str] = set()

        try:
            invoices = await self._paginate(ctx, "/Invoices", "Invoices", since=since,
                                            where=_from_date(orders_from))
        except httpx.HTTPStatusError as exc:
            result.errors = [f"Xero API error: {exc}"]
            return result
        except XeroReadUnsettled as exc:
            result.errors = [stored_line(exc, self.name)]
            return result

        # An invoice Celerp may have created but not yet confirmed is left to the
        # outbound sync to link, so it is never imported as a second invoice.
        unresolved = {
            state["invoice_number"]
            for state in await queued_payloads(str(ctx.company_id), self.name, "invoice")
            if state.get("tenant_id") == ctx.store_handle
        }
        for inv in invoices:
            if inv.get("Type") != "ACCREC" or inv.get("InvoiceNumber") in unresolved:
                result.skipped += 1
                continue
            processed.add(str(inv["InvoiceID"]))
            try:
                result.record(await _upsert.upsert_invoice_from_xero(ctx.company_id, inv, first_sync))
            except GovernedChange as change:
                _upsert.hold_issued_change(pending, attention, str(inv["InvoiceID"]), str(inv.get("InvoiceNumber") or inv["InvoiceID"]), change)
            except Exception as exc:
                errors.append(stored_line(exc, self.name, f"Invoice {inv.get('InvoiceNumber')}"))

        result.errors = errors or None
        result.attention = await _upsert.invoices_awaiting_issue(
            ctx.company_id, self.name
        ) + await _upsert.issued_change_attention(ctx.company_id, self, attention, pending, processed)
        log.info(
            "xero.sync_orders company=%s created=%d skipped=%d errors=%d",
            ctx.company_id, result.created, result.skipped, len(errors),
        )
        return result

    async def preview_products(self, ctx: ConnectorContext) -> list[RemoteProduct]:
        items = await self._paginate(ctx, "/Items", "Items", paginated=False)
        return [RemoteProduct(
            key=str(i["ItemID"]), product_id=str(i["ItemID"]), variation_id=None,
            sku=(i.get("Code") or "").strip(), name=i.get("Name") or "",
            description=i.get("Description"),
            price=to_float((i.get("SalesDetails") or {}).get("UnitPrice"), tolerant=True),
            modified=xero_when(i.get("UpdatedDateUTC")),
        ) for i in items]

    async def preview_orders(self, ctx: ConnectorContext, orders_from: datetime) -> list[RemoteOrder]:
        invoices = await self._paginate(ctx, "/Invoices", "Invoices", where=_from_date(orders_from))
        return [RemoteOrder(
            id=str(inv["InvoiceID"]), number=str(inv.get("InvoiceNumber") or inv["InvoiceID"]),
            status=str(inv.get("Status") or "").lower(),
            created=xero_when(inv.get("DateString") or inv.get("Date")),
            total=to_float(inv.get("Total"), tolerant=True), currency=inv.get("CurrencyCode"), posts=False,
        ) for inv in invoices if inv.get("Type") == "ACCREC"]

    # -- Contacts --------------------------------------------------------------

    @needs_modules("celerp-contacts")
    async def sync_contacts(self, ctx: ConnectorContext, since: datetime | None = None) -> SyncResult:
        """Pull Xero Contacts -> Celerp CRM contacts."""
        result = SyncResult(entity=SyncEntity.CONTACTS)
        errors: list[str] = []

        try:
            contacts = await self._paginate(ctx, "/Contacts", "Contacts", since=since)
        except httpx.HTTPStatusError as exc:
            result.errors = [f"Xero API error: {exc}"]
            return result
        except XeroReadUnsettled as exc:
            result.errors = [stored_line(exc, self.name)]
            return result

        for contact in contacts:
            try:
                result.record(await _upsert.upsert_contact_from_xero(ctx.company_id, contact))
            except Exception as exc:
                errors.append(stored_line(exc, self.name, f"Contact {contact.get('ContactID')}"))

        result.errors = errors or None
        return result

    # -- Outbound: Invoices push -----------------------------------------------

    @needs_modules("celerp-docs")
    async def sync_invoices_out(self, ctx: ConnectorContext) -> SyncResult:
        """Push Celerp invoices -> Xero (outbound). Each invoice is queued and
        delivered through the outbound queue, so an interrupted push resumes as
        the same Xero create. Invoices already queued, including parked ones,
        are rechecked too."""
        from celerp.connectors.outbound_queue import (
            enqueue_outbound,
            process_outbound_identity,
            queued_outbound,
        )

        result = SyncResult(entity=SyncEntity.INVOICES, direction=SyncDirection.OUTBOUND)
        errors: list[str] = []
        company_id = str(ctx.company_id)

        try:
            invoices = await _upsert.list_unsynced_invoices(company_id, platform="xero")
            queued = await queued_outbound(company_id, self.name, "invoice")
        except Exception as exc:
            result.errors = [stored_line(exc, self.name, "Failed to load invoices")]
            return result

        labels = {doc_id: doc_id for doc_id in queued}
        labels.update({str(inv["entity_id"]): inv.get("ref_id") for inv in invoices})
        for doc_id, label in labels.items():
            try:
                if doc_id not in queued:
                    await enqueue_outbound(company_id, self.name, "invoice", doc_id)
                outcome = await process_outbound_identity(company_id, self.name, "invoice", doc_id)
            except Exception as exc:
                errors.append(stored_line(exc, self.name, f"Invoice {label}"))
                continue
            if outcome.error:
                errors.append(f"Invoice {label}: {outcome.error}")
            elif outcome.result is not None:
                result.created += outcome.result.created
                result.skipped += outcome.result.skipped

        result.errors = errors or None
        log.info(
            "xero.sync_invoices_out company=%s created=%d errors=%d",
            ctx.company_id, result.created, len(errors),
        )
        return result

    @needs_modules("celerp-docs")
    async def sync_invoice_identity_out(
        self, ctx: ConnectorContext, operation: OutboundOperation
    ) -> SyncResult:
        """Create one Celerp invoice in Xero, exactly once.

        The Xero organisation, the request, its invoice number and an
        Idempotency-Key are committed before the first call. Until Xero's
        invoice id is known, the operation re-sends that request: with the same
        key while Xero remembers it, and otherwise only after looking the
        number up in Xero and finding nothing. The id is committed before the
        invoice is linked. If the invoice was edited in Celerp after it was
        sent, it is linked but held until the two agree.
        """
        from celerp.connectors.outbound_queue import (
            OutboundNeedsReconciliation,
            OutboundRejected,
        )

        result = SyncResult(entity=SyncEntity.INVOICES, direction=SyncDirection.OUTBOUND)
        doc = await _upsert.invoice_for_push(ctx.company_id, operation.identity, "xero")
        state = operation.state

        if not ctx.store_handle:
            raise RuntimeError("The connected Xero organisation is not known yet.")
        if not state:
            if doc is None or doc["pushed_id"] or doc["imported"]:
                result.skipped = 1
                return result
            if not doc["ref_id"]:
                raise OutboundRejected("It has no invoice number.")
            state = _new_attempt({
                "tenant_id": ctx.store_handle,
                "request": _invoice_request(doc),
                "invoice_number": doc["ref_id"],
                "remote_id": None,
                "held": False,
            })
            await operation.save(state)

        number = state["invoice_number"]
        if state["tenant_id"] != ctx.store_handle:
            raise OutboundNeedsReconciliation(
                f"Invoice {number} was sent to a different Xero organisation. Reconnect "
                "that organisation, then sync again."
            )
        if doc is None:
            raise OutboundNeedsReconciliation(
                f"Invoice {number} was removed from Celerp while its creation in Xero "
                "was unresolved."
            )

        async def settle(remote_id: str) -> SyncResult:
            await _upsert.mark_doc_pushed(ctx.company_id, operation.identity, "xero", remote_id)
            if _invoice_request(doc) != state["request"]:
                raise OutboundNeedsReconciliation(
                    f"Xero has invoice {number} as Celerp first sent it, and it has "
                    "changed in Celerp since. Make the two match, then sync again."
                )
            result.created = 1
            return result

        if state["remote_id"]:
            return await settle(state["remote_id"])
        if doc["pushed_id"]:
            result.skipped = 1
            return result

        sent = state["request"]["Invoices"][0]
        async with RateLimitedClient(timeout=_RELAY_TIMEOUT_S, require_execution=True) as client:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(state["attempted_at"])
            if state["held"] or age >= _KEY_WINDOW:
                found = await client.get(
                    f"{_api_base()}/Invoices",
                    headers=_headers(),
                    params={
                        "where": f'Type=="ACCREC" AND InvoiceNumber=="{_where_literal(number)}"',
                        # Xero includes line items only in paged responses.
                        "page": 1,
                    },
                )
                found.raise_for_status()
                matches = (found.json() or {}).get("Invoices") or []
                if len(matches) == 1 and _is_sent_invoice(matches[0], sent):
                    state = {**state, "remote_id": matches[0]["InvoiceID"]}
                    await operation.save(state)
                    return await settle(state["remote_id"])
                if matches:
                    await operation.save({**state, "held": True})
                    raise OutboundNeedsReconciliation(
                        f"Xero has an invoice numbered {number} that does not match the one "
                        "Celerp sent. Correct it in Xero, then sync again."
                    )
                if state["held"]:
                    # Once a conflict was seen, whether Celerp's invoice reached
                    # Xero is unknown, so it is never sent again.
                    raise OutboundNeedsReconciliation(
                        f"Xero has no invoice numbered {number}. Create it in Xero to match "
                        "this invoice, then sync again."
                    )
                current = _invoice_request(doc)
                if current != state["request"] and doc["ref_id"]:
                    # Nothing reached Xero, so the invoice is sent as it is now.
                    state = {**state, "request": current, "invoice_number": doc["ref_id"]}
                state = _new_attempt(state)
                await operation.save(state)

            resp = await client.put(
                f"{_api_base()}/Invoices",
                headers={**_headers(), "Idempotency-Key": state["idempotency_key"]},
                json=state["request"],
            )
        if resp.status_code == 400:
            raise OutboundRejected(_validation_message(resp))
        resp.raise_for_status()
        xero_id = ((resp.json() or {}).get("Invoices") or [{}])[0].get("InvoiceID")
        if not xero_id:
            raise RuntimeError("Xero did not confirm the invoice.")
        state = {**state, "remote_id": xero_id}
        await operation.save(state)
        return await settle(xero_id)
