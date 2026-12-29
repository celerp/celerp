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
    listed,
)
import celerp.connectors.upsert as _upsert
from celerp.modules.boundary import needs_modules
from ui.i18n import t
from celerp.services.money import CURRENCY, document_line_amount, round_money, round_places, to_decimal, to_float, to_stored_float

if TYPE_CHECKING:
    from celerp.connectors.outbound_queue import OutboundOperation

log = logging.getLogger(__name__)

_PAGE_SIZE = 100


def _api_base() -> str:
    from celerp.gateway.state import relay_http_url
    return f"{relay_http_url()}/connectors/xero/api"


# Longer than the relay's own 30s timeout for Xero, so the relay normally
# settles the outcome of a call before the desktop gives up on it.
_RELAY_TIMEOUT_S = 45.0


# Resending a create with the same Idempotency-Key is safe only while Xero still
# remembers the key; past this age Celerp looks the invoice up instead.
_KEY_WINDOW = timedelta(minutes=6)


# Xero rounds a unit price to 2 decimals unless the call asks for the 4 it can hold.
_UNIT_DP = 4


def _invoice_request(inv: dict) -> dict:
    """The Xero request creating ``inv``, an invoice with no tax. Xero reads LineAmount as Quantity x
    UnitAmount less DiscountRate, so a line's discount is sent as its rate and the line total after
    it; a line that does not multiply out to its total goes as one at that total. Xero holds no
    discount on the invoice itself, so it is a line of its own below zero."""
    currency = inv.get(CURRENCY)

    def item(line: dict) -> dict:
        amount = to_stored_float(document_line_amount(line, currency) or 0, posted=True)
        quantity, price = float(line.get("quantity", 1)), to_float(line.get("unit_price", 0))
        discount = to_float(line["discount_pct"]) if line.get("discount_pct") else 0
        charged = to_decimal(quantity) * round_places(price, _UNIT_DP) * (100 - to_decimal(discount)) / 100
        if round_money(charged, currency) != to_decimal(amount):
            quantity, price, discount = 1.0, amount, 0
        return {"Description": line.get("description", ""), "Quantity": quantity, "UnitAmount": price,
                **({"DiscountRate": discount} if discount else {}), "LineAmount": amount}

    lines = _upsert.push_lines(inv)
    if inv.get("discount"):
        lines.append({"description": t("label.discount", _upsert.PUSH_LANG), "quantity": 1, "unit_price": -inv["discount"],
                      "line_total": -inv["discount"]})
    return {
        "Invoices": [{
            "Type": "ACCREC",
            "InvoiceNumber": inv["ref_id"],
            "Contact": {"ContactID": contact} if (contact := inv.get("customer_external_id")) else {
                "Name": inv["customer_name"]},
            "CurrencyCode": currency,
            "LineAmountTypes": "NoTax",
            "LineItems": [item(line) for line in lines],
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
            and all((remote.get("Contact") or {}).get(key) == value for key, value in sent["Contact"].items())
            and all(remote.get(field) == sent[field] for field in ("CurrencyCode", "LineAmountTypes") if field in sent)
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


def _with_ids(field: str, ids: list[str]) -> str:
    """The Xero filter for the records of ``ids``. The relay passes ``where`` on and refuses
    Xero's own ``IDs`` parameter."""
    return " OR ".join(f'{field}==guid("{key}")' for key in ids)


def _from_date(orders_from: datetime | None) -> str | None:
    """The Xero filter keeping invoices dated on or after the connection's earliest order date."""
    if orders_from is None:
        return None
    return f"Date>=DateTime({orders_from.year},{orders_from.month:02d},{orders_from.day:02d})"


def _xero_when(value) -> datetime | None:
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


def _xero_item(item: dict) -> tuple[str, dict]:
    """An item as the import reads it: its SKU and itself."""
    return (item.get("Code") or "").strip(), item


# Every kind Xero keeps among its invoices; the orders import brings in the first, a sale.
_INVOICE_TYPES = ("ACCREC", "ACCPAY", "ACCPAYCREDIT", "APOVERPAYMENT", "APPREPAYMENT",
                  "ACCRECCREDIT", "AROVERPAYMENT", "ARPREPAYMENT")


def _xero_invoice(inv: dict) -> dict:
    """An invoice as the import reads it: itself. One whose type is not known cannot be read."""
    if inv.get("Type") not in _INVOICE_TYPES:
        raise ValueError("no known Type")
    return inv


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
        """Fetch a resource. Paginating endpoints (Invoices, Contacts) use Xero's
        page-based paging; endpoints that return the full set in one response
        (Items) pass paginated=False and are fetched in a single request."""
        headers = _headers()
        if since:
            headers["If-Modified-Since"] = since.strftime("%a, %d %b %Y %H:%M:%S GMT")
        async with RateLimitedClient(timeout=_RELAY_TIMEOUT_S, require_execution=True) as client:
            async def ask(params: dict[str, Any]) -> tuple[list, dict[str, Any] | None]:
                resp = await client.get(f"{_api_base()}{path}", headers=headers, params=params)
                resp.raise_for_status()
                items = listed(resp.json(), key, self.display_name)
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
        failed: set[str] = set()
        pending: dict[str, dict] = {}
        processed: set[str] = set()

        try:
            # Every item comes in one answer: with one to read again, that answer is all of them.
            held, since = _upsert.to_retry(attention, since)
            items = await self._paginate(ctx, "/Items", "Items", since=None if held else since, paginated=False)
        except httpx.HTTPStatusError as exc:
            result.errors = [f"Xero API error: {exc}"]
            return result

        unread: list[_upsert.UnreadRecord] = []
        for item_id, label, (sku, xero_item) in _upsert.read_records(
                self, "Item", items, id_field="ItemID", name_field="Name", unread=unread,
                parse=_xero_item):
            processed.add(item_id)
            if not sku:
                pending[item_id] = _upsert.no_sku_entry(self, item_id, label)
                result.skipped += 1
                continue

            idempotency_key = f"xero:item:{item_id}"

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
                result.record(await _upsert.upsert_item(ctx.company_id, item, first_sync))
            except Exception as exc:
                _upsert.hold_unwritten(exc, self, key=item_id, label=label, pending=pending, errors=errors, failed=failed)

        _upsert.hold_unread(pending, unread)
        result.errors = errors or None
        result.attention = _upsert.carried_attention(attention, pending, processed, failed)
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
        failed: set[str] = set()
        pending: dict[str, dict] = {}
        processed: set[str] = set()
        unread: list[_upsert.UnreadRecord] = []

        try:
            held, since = _upsert.to_retry(attention, since)
            invoices = await _upsert.with_retries(
                self, await self._paginate(ctx, "/Invoices", "Invoices", since=since, where=_from_date(orders_from)),
                held, "InvoiceID",
                lambda chunk: self._paginate(ctx, "/Invoices", "Invoices", where=_with_ids("InvoiceID", chunk)), unread)
        except httpx.HTTPStatusError as exc:
            result.errors = [f"Xero API error: {exc}"]
            return result

        # An invoice Celerp may have created but not yet confirmed is left to the
        # outbound sync to link, so it is never imported as a second invoice.
        unresolved = {
            state["invoice_number"]
            for state in await queued_payloads(str(ctx.company_id), self.name, "invoice")
            if state.get("tenant_id") == ctx.store_handle
        }
        for invoice_id, label, inv in _upsert.read_records(
                self, "Invoice", invoices, id_field="InvoiceID", name_field="InvoiceNumber", unread=unread,
                parse=_xero_invoice):
            if inv["Type"] != "ACCREC" or inv.get("InvoiceNumber") in unresolved:
                result.skipped += 1
                continue
            processed.add(invoice_id)
            try:
                result.record(await _upsert.upsert_invoice_from_xero(ctx.company_id, inv, first_sync))
            except GovernedChange as change:
                _upsert.hold_issued_change(pending, attention, invoice_id, str(inv.get("InvoiceNumber") or invoice_id), change)
            except Exception as exc:
                _upsert.hold_unwritten(exc, self, key=invoice_id, label=label, pending=pending, errors=errors, failed=failed)

        _upsert.hold_unread(pending, unread)
        result.errors = errors or None
        result.attention = await _upsert.invoices_awaiting_issue(
            ctx.company_id, self.name
        ) + await _upsert.issued_change_attention(
            ctx.company_id, self, attention, pending, processed, failed)
        log.info(
            "xero.sync_orders company=%s created=%d skipped=%d errors=%d",
            ctx.company_id, result.created, result.skipped, len(errors),
        )
        return result

    async def preview_products(self, ctx: ConnectorContext) -> list[RemoteProduct]:
        items = await self._paginate(ctx, "/Items", "Items", paginated=False)
        unread: list[_upsert.UnreadRecord] = []
        read = _upsert.read_records(
            self, "Item", items, id_field="ItemID", name_field="Name", unread=unread, parse=_xero_item)
        return [*(RemoteProduct(
            key=key, product_id=key, variation_id=None, sku=sku, name=i.get("Name") or "",
            description=i.get("Description"),
            price=to_float((i.get("SalesDetails") or {}).get("UnitPrice"), tolerant=True),
            modified=_xero_when(i.get("UpdatedDateUTC")),
        ) for key, _, (sku, i) in read), *unread]

    async def preview_orders(self, ctx: ConnectorContext, orders_from: datetime) -> list[RemoteOrder]:
        invoices = await self._paginate(ctx, "/Invoices", "Invoices", where=_from_date(orders_from))
        unread: list[_upsert.UnreadRecord] = []
        read = _upsert.read_records(
            self, "Invoice", invoices, id_field="InvoiceID", name_field="InvoiceNumber", unread=unread,
            parse=_xero_invoice)
        return [*(RemoteOrder(
            id=key, number=str(inv.get("InvoiceNumber") or key),
            status=str(inv.get("Status") or "").lower(),
            created=_xero_when(inv.get("DateString") or inv.get("Date")),
            total=to_float(inv.get("Total"), tolerant=True), currency=inv.get("CurrencyCode"), posts=False,
        ) for key, _, inv in read if inv["Type"] == "ACCREC"), *unread]

    # -- Contacts --------------------------------------------------------------

    @needs_modules("celerp-contacts")
    async def sync_contacts(self, ctx: ConnectorContext, since: datetime | None = None,
                            attention: list[dict] | None = None) -> SyncResult:
        """Pull Xero Contacts -> Celerp CRM contacts."""
        result = SyncResult(entity=SyncEntity.CONTACTS)
        errors: list[str] = []
        failed: set[str] = set()
        pending: dict[str, dict] = {}
        unread: list[_upsert.UnreadRecord] = []

        try:
            held, since = _upsert.to_retry(attention, since)
            contacts = await _upsert.with_retries(
                self, await self._paginate(ctx, "/Contacts", "Contacts", since=since), held, "ContactID",
                lambda chunk: self._paginate(ctx, "/Contacts", "Contacts", where=_with_ids("ContactID", chunk)), unread)
        except httpx.HTTPStatusError as exc:
            result.errors = [f"Xero API error: {exc}"]
            return result

        for contact_id, label, contact in _upsert.read_records(
                self, "Contact", contacts, id_field="ContactID", name_field="Name", unread=unread):
            try:
                result.record(await _upsert.unless_deleted(
                    _upsert.upsert_contact_from_xero(ctx.company_id, contact)))
            except Exception as exc:
                _upsert.hold_unwritten(exc, self, key=contact_id, label=label, pending=pending, errors=errors, failed=failed)

        _upsert.hold_unread(pending, unread)
        result.errors = errors or None
        result.attention = _upsert.carried_attention(attention, pending, set(), failed)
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

        # One already queued may have reached Xero, so its own delivery decides.
        held = {str(inv["entity_id"]): reason for inv in invoices if str(inv["entity_id"]) not in queued
                and (reason := _upsert.push_hold(inv, self.display_name))}
        result.attention = [_upsert.push_attention(inv, held[str(inv["entity_id"])])
                            for inv in invoices if str(inv["entity_id"]) in held]
        labels = {doc_id: doc_id for doc_id in queued}
        labels.update({doc_id: inv.get("ref_id") for inv in invoices if (doc_id := str(inv["entity_id"])) not in held})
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
        number up in Xero and finding nothing. An invoice voided meanwhile is
        only looked up, never sent again. The id is committed before the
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
            if doc is None or doc["pushed_id"] or doc["imported"] or not doc["issued"]:
                result.skipped = 1
                return result
            if not doc["ref_id"]:
                raise OutboundRejected("It has no invoice number.")
            if (reason := _upsert.push_hold(doc, self.display_name)):
                raise OutboundRejected(reason)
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
            # Compared on what the request stated, so one saved before a field was sent still agrees,
            # as does one sent by its customer's name before the contact's id in Xero was known.
            [sent], [now] = state["request"]["Invoices"], _invoice_request(doc)["Invoices"]
            if sent["Contact"].keys() != now["Contact"].keys():
                now["Contact"] = sent["Contact"]
            if not doc["issued"] or _upsert.push_hold(doc, self.display_name) or any(now[field] != value for field, value in sent.items()):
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
            if state["held"] or age >= _KEY_WINDOW or not doc["issued"]:
                found = await client.get(
                    f"{_api_base()}/Invoices",
                    headers=_headers(),
                    params={
                        "where": f'Type=="ACCREC" AND InvoiceNumber=="{_where_literal(number)}"',
                        # Xero includes line items only in paged responses.
                        "page": 1,
                        "unitdp": _UNIT_DP,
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
                if not doc["issued"]:
                    # Xero holds nothing by its number, and an invoice no longer owed is not sent.
                    result.skipped = 1
                    return result
                if state["held"]:
                    # Once a conflict was seen, whether Celerp's invoice reached
                    # Xero is unknown, so it is never sent again.
                    raise OutboundNeedsReconciliation(
                        f"Xero has no invoice numbered {number}. Create it in Xero to match "
                        "this invoice, then sync again."
                    )
                if (reason := _upsert.push_hold(doc, self.display_name)):
                    raise OutboundRejected(reason)
                current = _invoice_request(doc)
                if current != state["request"] and doc["ref_id"]:
                    # Nothing reached Xero, so the invoice is sent as it is now.
                    state = {**state, "request": current, "invoice_number": doc["ref_id"]}
                state = _new_attempt(state)
                await operation.save(state)

            resp = await client.put(
                f"{_api_base()}/Invoices",
                headers={**_headers(), "Idempotency-Key": state["idempotency_key"]},
                params={"unitdp": _UNIT_DP},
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
