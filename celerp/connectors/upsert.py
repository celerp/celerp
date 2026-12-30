# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Shared upsert helpers for all connectors. Single source of truth.

Each helper opens its own DB session (via the target service) so connectors
never manage session lifecycle. Imports are deferred to keep connector import
light and to respect default-module load order.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from celerp.connectors.http import is_request_refused
from celerp.modules.boundary import needs_modules

log = logging.getLogger(__name__)

# What reading a record of an unexpected shape raises.
_MALFORMED = (ArithmeticError, AttributeError, LookupError, TypeError, ValueError)

# The kind of the attention entry of a record that did not come in: each run reads it again
# (to_retry) and lists it anew while it still does not.
UNWRITTEN = "unwritten"
# The kind of a record a preview got no answer for: the first sync asks for it again, and fails
# while there is none.
UNANSWERED = "unanswered"
# The kind of the entry of a product whose item has no quantity: it stays until the item has
# one, whatever the store sends meanwhile (hold_unknown_stock).
STOCK_UNKNOWN = "stock_unknown"
# On the entry of a product whose store values a first sync was to take: its item, which keeps
# Celerp's values when a later sync brings the product in.
VALUES_KEPT = "values_kept"
# On the entry of a store order that did not come in: the linked products it names, whose stock
# is not sent to the store while the order waits, because the store took its goods and Celerp's
# figure does not count them yet (hold_order_stock).
STOCK_HELD = "stock_held"
# The kinds of entry a listed record that did not come in can have: each run reads it again, so
# it leaves the list once it is corrected or deleted on the platform.
_NOT_IN = (UNWRITTEN, "no_sku", "unsupported", "unreviewed")
_NO_ID = "unread:"  # the id of such an entry for a record that states no id of its own
_RETRY_CHUNK = 50


@dataclass(frozen=True)
class UnreadRecord:
    """One record a platform sent in a form the import cannot read: its remote id, None when
    it states none that can be used, and what a person knows it by."""
    key: str | None
    label: str
    service: str
    reason: dict | str | None = None  # why it was left out, when it is not that it cannot be read
    kind: str = UNWRITTEN

    @property
    def entry(self) -> dict:
        """Its attention entry."""
        from celerp.accounting_roles import catalog_refusal

        return {"id": self.key or f"{_NO_ID}{self.label}", "label": self.label, "kind": self.kind,
                "reason": self.reason or catalog_refusal("connectors.record_unreadable", service=self.service)}


def hold_unread(pending: dict, unread: list[UnreadRecord]) -> None:
    """List the records that could not be read, each on its own: those that state no id of their
    own can share what they are known by, or the product they are part of."""
    listed: dict[str, UnreadRecord] = {}
    for record in unread:
        key = shared = record.entry["id"]
        number = 1
        while key in listed and (record.key is None or listed[key].label != record.label):
            number += 1
            key = f"{shared}:#{number}"
        listed[key] = record
        pending[key] = {**record.entry, "id": key}


def hold_unwritten(exc: Exception, connector, *, key: str, label: str, pending: dict, errors: list[str],
                   failed: set[str]) -> None:
    """Keep what stopped one record from being written. A problem of the record waits on a
    person in ``pending``; a failure of anything else (the database, the network, a sign-in, a
    module being changed) is an error of the run, whose cursor then stays, and the record is
    listed as it was (``failed``, carried_attention)."""
    from fastapi import HTTPException
    from sqlalchemy.exc import IntegrityError

    from celerp.accounting_roles import refusal_detail
    from celerp.connectors.execution import stored_line
    from celerp.db import is_value_error
    from celerp.modules.boundary import ModuleRefused

    log.warning("%s: %s was not imported: %r", connector.name, label, exc)
    refused = isinstance(exc, HTTPException) and exc.status_code < 500 and not isinstance(exc, ModuleRefused)
    if not refused and not isinstance(exc, (*_MALFORMED, IntegrityError)) and not is_value_error(exc):
        errors.append(stored_line(exc, connector.name, label))
        failed.add(key)
        return
    # A refusal says what to do; what a malformed value raised says nothing to a person.
    says = refused or hasattr(exc, "detail") or type(exc) is ValueError
    pending[key] = UnreadRecord(key, label, connector.display_name, refusal_detail(exc) if says else None).entry


async def hold_order_stock(ctx, connector, entry: dict, order: dict, signature: str | None) -> None:
    """Keep the stock of the linked products ``order`` names from being sent while its ``entry``
    waits. A person who dealt with the order by hand marks that ``signature`` reconciled; an
    order whose state cannot be read has none, and is corrected in the store."""
    from celerp.connectors.outbound_queue import link_identity
    from celerp.connectors.product_links import linked_identities
    from celerp.db import SessionLocal

    lines = order.get("line_items")
    # WooCommerce writes 0 for a line without a variation.
    named = {link_identity({**line, "variation_id": line.get("variation_id") or None})
             for line in (lines if isinstance(lines, list) else ()) if isinstance(line, dict) and line.get("product_id")}
    async with SessionLocal() as session:
        held = await linked_identities(session, ctx.company_id, connector.name, sorted(named))
    if held:
        entry.update({STOCK_HELD: held, **({"signature": signature} if signature else {})})


def held_stock(entries: list[dict]) -> set[str]:
    """The products whose stock the waiting orders in ``entries`` hold."""
    return {key for entry in entries if not entry.get("reconciled") for key in entry.get(STOCK_HELD) or ()}


async def send_freed_stock(company_id: str, platform: str, products) -> None:
    """Queue the stock of ``products`` an order no longer holds: what changed while it waited
    was not sent. One that another order still holds is left out when its turn comes."""
    from celerp.connectors.outbound_queue import enqueue_outbound

    for product in sorted(products):
        await enqueue_outbound(str(company_id), platform, "inventory", product)


async def _without_held_stock(company_id: str, platform: str, rows: list[dict]) -> list[dict]:
    """The stock ``rows`` to send, without those of products a waiting order holds."""
    from celerp.connectors.outbound_queue import link_identity
    from celerp.connectors.sync_runner import attention_entries

    if not rows or platform != "woocommerce":
        return rows
    held = held_stock(await attention_entries(str(company_id), platform, "orders"))
    return [row for row in rows if link_identity(row["external_link"]) not in held]


def to_retry(attention: list[dict] | None, since) -> tuple[list[dict], Any]:
    """The entries of the listed records that did not come in, to be read again by id
    (with_retries), and when this run reads from: the start, which reads them all, when one
    of them has no id to be read by."""
    held = [entry for entry in attention or [] if entry.get("kind") in _NOT_IN]
    if since is None or any(str(entry["id"]).startswith(_NO_ID) for entry in held):
        return [], None
    return held, since


def listed_products(attention: list[dict] | None) -> list[dict]:
    """The listed products that wait to come in and can be read again by id."""
    return [entry for entry in attention or [] if entry.get("kind") in _NOT_IN
            and not str(entry["id"]).startswith(_NO_ID)]


async def to_link(ctx, connector, products: list, held: Sequence[dict]) -> list:
    """The ``products`` the ``held`` entries name that no item is linked to yet; an entry of a
    whole product names each of its variations."""
    from celerp.db import SessionLocal
    from celerp_inventory.services import resolve_external_product

    named = {str(entry["id"]) for entry in held}
    async with SessionLocal() as session:
        return [remote for remote in products if not named.isdisjoint((remote.key, remote.product_id))
                and await resolve_external_product(
                    session, ctx.company_id, connector.name, remote.product_id, remote.variation_id) is None]


def settle_listed(attention: list[dict] | None, held: Sequence[dict], processed: set[str], failed: set[str]) -> None:
    """A run that read the ``held`` products only: each is this run's to list, unless its
    product ``failed``, and one that has no id to be read by stays listed."""
    processed.update(str(entry["id"]) for entry in held if str(entry["id"]).partition(":")[0] not in failed)
    failed.update(str(entry["id"]) for entry in attention or [] if str(entry["id"]).startswith(_NO_ID))


def reread_refused(connector) -> dict:
    """Why a listed record waits when the platform did not accept being asked for it by id."""
    from celerp.accounting_roles import catalog_refusal

    return catalog_refusal("connectors.attention_reread_refused", service=connector.display_name)


async def with_retries(connector, rows: list, held: Sequence[dict], id_field: str,
                       read: Callable[[list[str]], Any], unread: list[UnreadRecord]) -> list:
    """``rows`` and the records of the ``held`` entries they do not hold, as ``read`` answers
    them by id. One the platform no longer has is not answered, and so leaves the list; those of
    a request it does not accept are kept on ``unread``, and the rest of the run goes on."""
    came = {_text(row.get(id_field)) for row in rows if isinstance(row, dict)}
    missing: dict[str, list[dict]] = {}
    for entry in held:
        key = str(entry["id"]).partition(":")[0]
        if key not in came:
            missing.setdefault(key, []).append(entry)
    keys = list(missing)
    for start in range(0, len(keys), _RETRY_CHUNK):
        chunk = keys[start:start + _RETRY_CHUNK]
        try:
            rows = rows + await read(chunk)
        except Exception as exc:
            if not is_request_refused(exc):
                raise
            log.warning("%s: %d listed records could not be read by id: %r", connector.name, len(chunk), exc)
            unread += [UnreadRecord(str(entry["id"]), entry["label"], connector.display_name, reread_refused(connector))
                       for key in chunk for entry in missing[key]]
    return rows


def read_records(connector, kind: str, rows: list, *, id_field: str, name_field: str,
                 unread: list[UnreadRecord], parse: Callable[[dict], Any] = lambda row: row,
                 ) -> list[tuple[str, str, Any]]:
    """Each of a platform's ``rows`` as (its remote id, what a person knows it by, ``parse`` of
    it). A row with no usable id, or one ``parse`` cannot read, stops at itself: it is kept on
    ``unread``, named by its name, its id or its place in the list, and the rest are read."""
    records = []
    for position, row in enumerate(rows, 1):
        key, name = ((_text(row.get(field)) for field in (id_field, name_field))
                     if isinstance(row, dict) else (None, None))
        label = f"{kind} {name or key or f'at position {position}'}"
        try:
            if key is None:
                raise ValueError(f"no {id_field}")
            records.append((key, label, parse(row)))
        except _MALFORMED as exc:
            log.warning("%s: %s could not be read: %r", connector.name, label, exc)
            unread.append(UnreadRecord(key, label, connector.display_name))
    return records


def _text(value) -> str | None:
    """A remote id or name as text; None for anything else."""
    return (str(value).strip() or None) if isinstance(value, (str, int)) and not isinstance(value, bool) else None


def no_sku_entry(connector, key: str, label: str) -> dict:
    """The attention entry of a product the platform holds without a SKU."""
    from ui.i18n import t

    return {"id": key, "label": label, "kind": "no_sku",
            "reason": t("connectors.attention_no_sku", service=connector.display_name)}


async def import_store_product(
    ctx, connector, *, key: str, label: str, result, pending: dict, first_sync=None,
    errors: list[str], failed: set[str], stock_unknown: bool = False,
    listed_only: bool = False, **fields,
) -> str | None:
    """Import one store product for a product pull and return the item it landed on,
    or None when nothing more should happen to it (no SKU, refused, disabled, or left
    alone by a first sync that creates nothing or was not reviewed for it).

    A product with no SKU is not imported and waits on a person (``pending``, keyed
    by ``key``). A linked product changed in both systems keeps Celerp's values and
    waits on a person with both. ``first_sync`` carries the first sync's choices and
    collects what it did; it acts only on the store products its preview showed, each
    resolving to the item shown, and any other waits on a person. ``stock_unknown`` is a
    product the store counts without giving a figure: it comes in, and waits on a person
    until its item has a quantity in Celerp. ``listed_only`` links the
    product (to_link) to the item Celerp has: none is created or given files."""
    from celerp.connectors.base import ExternalImportRecord
    from celerp_inventory.services import upsert_external_product
    from ui.i18n import t

    sku = fields.pop("sku")
    if not sku:
        pending[key] = no_sku_entry(connector, key, label)
        result.skipped += 1
        return None
    # A store product the preview did not show (in the store since) is left alone.
    outcome = "unreviewed" if first_sync is not None and key not in first_sync.reviewed else None
    record = ExternalImportRecord(first_sync=None if first_sync is None else first_sync.record.first_sync)
    options = {"create": not listed_only if first_sync is None else first_sync.create}
    if first_sync is not None:
        options |= {
            "link_only": first_sync.match == "keep",
            "opening_operation": first_sync.batch_id,
            "expected_entity": first_sync.reviewed.get(key),
        }
    entity_id = None
    try:
        if outcome is None:
            outcome, entity_id = await upsert_external_product(
                ctx.company_id, platform=connector.name, sku=sku, record=record, **options, **fields,
            )
    except Exception as exc:
        hold_unwritten(exc, connector, key=key, label=label or f"SKU {sku}", pending=pending, errors=errors,
                       failed=failed)
        if key in pending and options.get("expected_entity") and not options["link_only"]:
            pending[key][VALUES_KEPT] = options["expected_entity"]
        return None
    result.record(outcome)
    if outcome == "unreviewed":
        pending[key] = {"id": key, "label": label, "kind": "unreviewed",
                        "reason": t("connectors.attention_unreviewed", service=connector.display_name)}
        return None
    if first_sync is not None:
        first_sync.record.created += record.created
        first_sync.record.linked += record.linked
    for conflict in record.conflicts:
        pending[key] = {
            "id": key, "label": label, "kind": "conflict",
            "entity_id": conflict["entity_id"], "fields": conflict["fields"],
            "reason": t("connectors.attention_conflict", service=connector.display_name,
                        fields=", ".join(t(f"connectors.conflict_field_{f}")
                                         for f in conflict["fields"])),
        }
    if outcome in ("disabled", "skipped"):
        return None
    if stock_unknown and key not in pending:
        pending[key] = {"id": key, "label": label, "kind": STOCK_UNKNOWN, "entity_id": entity_id,
                        "reason": t("connectors.attention_stock_unknown", service=connector.display_name)}
    return None if listed_only else entity_id


async def hold_unknown_stock(company_id: str, attention: list[dict] | None, pending: dict) -> None:
    """Keep listed the products, of this run and of the runs before it, whose item has no
    quantity in Celerp; one that has a quantity, or whose item is gone, leaves the list."""
    waiting = {str(entry["id"]): entry for entry in [*(attention or []), *pending.values()]
               if entry.get("kind") == STOCK_UNKNOWN}
    if not waiting:
        return
    from celerp.db import SessionLocal
    from celerp_inventory.services import sellable_quantities

    async with SessionLocal() as session:
        quantities = await sellable_quantities(session, company_id)
    for key, entry in waiting.items():
        if quantities.get(entry["entity_id"], 0) is None:
            pending.setdefault(key, entry)
        elif pending.get(key) is entry:
            del pending[key]


def carried_attention(attention: list[dict] | None, pending: dict, processed: set[str], failed: set[str]) -> list[dict]:
    """This run's entries, then the previous run's for records this run did not read, or whose
    write or product ``failed`` for no reason of their own; one that did not come in (to_retry)
    or has no quantity (hold_unknown_stock) is otherwise this run's to list. One listed again
    still names the item whose values are kept (VALUES_KEPT)."""
    for entry in attention or []:
        if entry.get(VALUES_KEPT) and (again := pending.get(entry["id"])) and again.get("kind") == UNWRITTEN:
            again[VALUES_KEPT] = entry[VALUES_KEPT]

    def carried(entry: dict) -> bool:
        key, kind = str(entry.get("id") or ""), entry.get("kind")
        if not key or kind == STOCK_UNKNOWN:
            return False
        if kind in _NOT_IN:
            return key not in pending and not failed.isdisjoint((key, key.partition(":")[0]))
        return key not in processed or key in failed and key not in pending

    return list(pending.values()) + [entry for entry in attention or [] if carried(entry)]


def not_brought_in(pending: dict, failed: set[str]) -> set[str]:
    """The records this run met without bringing in their present state: what waited on one
    still waits, and nothing is recorded from what it said before."""
    return failed | {key for key, entry in pending.items() if entry.get("kind") == UNWRITTEN}


def hold_issued_change(pending: dict, attention: list[dict] | None, record_id: str, label: str, change) -> None:
    """List the order ``change`` (GovernedChange) left unrecorded. A person's Mark reconciled
    stays while the order is still the state they reviewed."""
    entry = {"id": record_id, "label": label, "doc_id": change.doc_id, "reason": change.detail}
    if change.signature:
        entry["signature"] = change.signature
        marked = next((e for e in attention or [] if str(e.get("id")) == record_id), {})
        if marked.get("reconciled") and marked.get("signature") == change.signature:
            entry = marked
    if change.payment:
        entry["payment"] = change.payment
    pending[record_id] = entry


async def issued_change_attention(company_id: str, connector, attention: list[dict] | None, pending: dict,
                                  processed: set[str], failed: set[str]) -> list[dict]:
    """The entries of issued invoices their platform changed (``hold_issued_change``): this
    run's, then the previous run's for orders this run did not bring in. A payment that waited is
    recorded here once it can be, so it never depends on the platform sending the order again;
    while the order's present state did not come in (``not_brought_in``) it waits with it. That
    entry is last, so an order's id finds the one a person decides on."""
    from celerp.connectors.base import GovernedChange
    from celerp_docs import doc_service as docs_svc

    waits = not_brought_in(pending, failed)
    for entry in attention or []:
        record_id = str(entry.get("id"))
        if not entry.get("payment") or record_id in processed | waits:
            continue
        processed.add(record_id)
        try:
            await docs_svc.record_waiting_payment(company_id, connector.display_name, entry)
        except GovernedChange as change:
            hold_issued_change(pending, attention, record_id, entry.get("label") or record_id, change)
    listed = [e for e in attention or [] if e.get("signature") or e.get("payment") or e.get("kind") == UNWRITTEN]
    return sorted(carried_attention(listed, pending, processed - waits, failed),
                  key=lambda entry: entry.get("kind") == UNWRITTEN)


def _operation(first_sync) -> str | None:
    """The first sync a document import belongs to, recorded on the document's creation."""
    return None if first_sync is None else first_sync.operation


async def upsert_item(company_id: str, item, first_sync=None) -> str:
    """One accounting item, recorded on a first sync when it creates one."""
    from celerp_inventory import services as items_svc
    if first_sync is None:
        return await items_svc.upsert_from_connector(company_id, item)
    return await items_svc.upsert_from_connector(
        company_id, item, record=first_sync.record, opening_operation=first_sync.batch_id)


async def upsert_order_from_shopify(company_id: str, order: dict, first_sync=None) -> str:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.upsert_order_from_shopify(company_id, order, operation=_operation(first_sync))


async def draw_shopify_order_stock(company_id: str, order_id: str) -> list[str]:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.draw_shopify_order_stock(company_id, order_id)


async def upsert_invoice_from_quickbooks(company_id: str, invoice: dict, first_sync=None) -> str:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.upsert_invoice_from_quickbooks(company_id, invoice, operation=_operation(first_sync))


async def upsert_invoice_from_xero(company_id: str, invoice: dict, first_sync=None) -> str:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.upsert_invoice_from_xero(company_id, invoice, operation=_operation(first_sync))


async def invoices_awaiting_issue(company_id: str, connector: str, refused: dict | None = None) -> list[dict]:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.invoices_awaiting_issue(company_id, connector, refused)


async def upsert_order_from_woocommerce(company_id: str, order: dict, first_sync=None, *,
                                        take_next_number: bool = False) -> str:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.upsert_order_from_woocommerce(
        company_id, order, operation=_operation(first_sync), take_next_number=take_next_number)


async def upsert_invoice_from_stripe(company_id: str, invoice: dict, first_sync=None, place=None) -> str:
    """One Stripe invoice; ``place`` (place_stripe_invoice) places a new one on the agreement
    of its subscription."""
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.upsert_invoice_from_stripe(company_id, invoice, operation=_operation(first_sync),
                                                     place=place)


async def place_stripe_invoice(session, company_id, doc_id: str) -> None:
    from celerp_subscriptions.stripe_link import place_stripe_invoice as place
    await place(session, company_id, doc_id)


async def upsert_agreement_from_stripe(company_id: str, sub: dict) -> tuple[str, str | None]:
    from celerp_subscriptions.stripe_link import upsert_agreement_from_stripe as upsert
    return await upsert(company_id, sub)


async def settle_moving_agreements(company_id: str) -> dict[str, Exception]:
    from celerp_subscriptions.takeover import settle_moving
    return await settle_moving(company_id)


async def record_stripe_payout(company_id: str, payout: dict) -> str:
    from celerp_accounting.stripe_payouts import record_stripe_payout as record
    return await record(company_id, payout)


async def stripe_opening_balance(company_id: str) -> dict:
    from celerp_accounting.stripe_payouts import stripe_opening_balance as opening
    return await opening(company_id)


async def record_stripe_balance_move(company_id: str, move: dict,
                                     recorded: int = 0) -> tuple[str, str, int | None, int]:
    from celerp_accounting.stripe_payouts import record_stripe_balance_move as record
    return await record(company_id, move, recorded)


async def stripe_balance_marks(company_id: str) -> dict[str, dict]:
    import uuid

    from celerp.db import SessionLocal
    from celerp_accounting.stripe_payouts import balance_marks
    async with SessionLocal() as session:
        return await balance_marks(session, uuid.UUID(str(company_id)))


async def latest_reconciled_marks(company_id: str, platform: str) -> dict[str, dict]:
    """The newest mark that counts on each record of *platform* a person marked reconciled
    (reconciled_marks.marks), by record id."""
    import uuid

    from celerp.db import SessionLocal
    from celerp.services import reconciled_marks
    async with SessionLocal() as session:
        marks = await reconciled_marks.marks(session, uuid.UUID(str(company_id)), platform)
    return {rid: m["latest"] for rid, m in marks.items() if m["latest"] is not None}


async def mark_stripe_balance_move(session, company_id, entry: dict) -> None:
    import uuid

    from celerp_accounting.stripe_payouts import mark_balance_move
    await mark_balance_move(session, uuid.UUID(str(company_id)), entry)


async def upsert_credit_note_from_stripe(company_id: str, note: dict, first_sync=None) -> str:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.upsert_credit_note_from_stripe(company_id, note, operation=_operation(first_sync))


async def settle_stripe_customer_credit(company_id: str, invoice_id: str):
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.settle_stripe_customer_credit(company_id, invoice_id)


async def stripe_invoice_adoption(company_id: str, invoice: dict) -> tuple[str, dict] | None:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.stripe_invoice_adoption(company_id, invoice)


async def stripe_invoices_settled(company_id: str, invoice_ids: list[str]) -> set[str]:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.stripe_invoices_settled(company_id, invoice_ids)


async def stripe_payment_books(company_id: str) -> dict:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.stripe_payment_books(company_id)


def woocommerce_reconciliation_signature(order: dict) -> str:
    from celerp_docs import doc_service as docs_svc
    return docs_svc.woocommerce_reconciliation_signature(order)


async def list_imported_woocommerce_order_ids(company_id: str) -> list[str]:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.list_imported_woocommerce_order_ids(company_id)


async def hold_missing_woocommerce_order(company_id: str, order_id: str) -> dict | None:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.hold_missing_woocommerce_order(company_id, order_id)


async def upsert_contact_from_shopify(company_id: str, customer: dict, *, store: str) -> str:
    from celerp_contacts import services as contacts_svc
    return await contacts_svc.upsert_contact_from_shopify(company_id, customer, store=store)


async def unless_deleted(write: Awaitable[str]) -> str:
    """The outcome of writing a platform's customer; "noop" when the person deleted its contact
    in Celerp: it stays deleted, and nothing about it waits on them."""
    from celerp_contacts.services import ContactGone
    try:
        return await write
    except ContactGone:
        return "noop"


# A Shopify privacy request reaches the contacts only while Contacts runs; refused before,
# so the delivery is not acknowledged and comes again.
_on_contacts = needs_modules("celerp-contacts", company=lambda company_id, customer_id: company_id)


@_on_contacts
async def shopify_customer_contacts(company_id: str, customer_id) -> dict:
    from celerp_contacts import services as contacts_svc
    return await contacts_svc.shopify_customer_contacts(company_id, customer_id)


@_on_contacts
async def redact_shopify_customer(company_id: str, customer_id) -> None:
    from celerp_contacts import services as contacts_svc
    await contacts_svc.redact_shopify_customer(company_id, customer_id)


async def upsert_contact_from_quickbooks(company_id: str, customer: dict) -> str:
    from celerp_contacts import services as contacts_svc
    return await contacts_svc.upsert_contact_from_quickbooks(company_id, customer)


async def upsert_contact_from_xero(company_id: str, contact: dict) -> str:
    from celerp_contacts import services as contacts_svc
    return await contacts_svc.upsert_contact_from_xero(company_id, contact)


# -- Outbound: read the Celerp-side list of records to push ---------------------

async def _shown_to_first_sync(company_id: str, platform: str, items: list) -> list:
    """Of ``items`` the ones a running first sync may send to their store product: those its
    preview showed (ConnectorFirstSync.reviewed), as its import acts on those only. An item
    linked to a store product the preview could not show goes with the next sync. Outside a
    running first sync, all of them."""
    from celerp.db import SessionLocal as AsyncSessionLocal
    from celerp.models.connector_first_sync import ConnectorFirstSync
    from celerp_inventory.services import external_identity_key

    async with AsyncSessionLocal() as session:
        row = await session.get(ConnectorFirstSync, (str(company_id), platform))
        if row is None or row.state != "running":
            return items
        reviewed = set(row.reviewed or {})

    def key(item: dict) -> str:
        product_id, variant = external_identity_key(platform, item.get("external_link") or {})
        return f"{product_id}:{variant}" if variant else product_id

    return [item for item in items if key(item) in reviewed]


async def list_items_with_external_id(company_id: str, platform: str) -> list:
    from celerp_inventory import services as items_svc
    return await _shown_to_first_sync(company_id, platform, await _without_held_stock(
        company_id, platform, await items_svc.list_items_with_external_id(company_id, platform=platform)))


async def items_awaiting_shop_sync(company_id: str) -> list:
    from celerp_inventory import services as items_svc
    return await items_svc.items_awaiting_shop_sync(company_id)


def stock_entry(item: dict, reason: str) -> dict:
    """The attention entry of an item whose stock was not sent."""
    return {"id": str(item.get("entity_id") or ""), "label": item.get("name") or item.get("sku") or "",
            "kind": "stock", "reason": reason}


async def repeated_sku_entries(company_id: str, platform: str, service: str) -> list[dict]:
    """The attention entries of the items whose stock stays here because of a repeated SKU
    (items_repeating_sku), each with how to mend it. Built anew by every stock push, so an
    entry goes once the SKUs differ."""
    from celerp_inventory import services as items_svc
    from ui.i18n import t

    return [stock_entry(item, t("connectors.stock_sku_undivided" if item["linked"] else "connectors.stock_sku_repeated",
                                service=service, sku=item["sku"]))
            for item in await items_svc.items_repeating_sku(company_id, platform)]


async def list_item_for_external_identity(
    company_id: str, platform: str, product_id: str, variation_id: str | None
) -> list:
    from celerp_inventory import services as items_svc
    return await _without_held_stock(company_id, platform, await items_svc.list_item_for_external_identity(
        company_id, platform, product_id, variation_id
    ))


async def list_items_modified_since_last_sync(company_id: str, platform: str) -> list:
    from celerp_inventory import services as items_svc
    return await _shown_to_first_sync(
        company_id, platform, await items_svc.list_items_modified_since_last_sync(company_id, platform=platform))


async def record_link_push(ctx, platform: str, item: dict, link: dict, updates: dict) -> None:
    """Record on an item's store link what the store now holds after a push (agreed field
    fingerprints, the image ids it returned), so the next run sends only changes and
    images by id. Refused when the link was moved to another store product meanwhile."""
    from celerp.db import SessionLocal as AsyncSessionLocal
    from celerp_inventory.services import external_identity_key, set_external_link_state

    async with AsyncSessionLocal() as session:
        await set_external_link_state(
            session, ctx.company_id, item["entity_id"], platform, link_updates=updates,
            expected_identity=external_identity_key(platform, link),
        )
        await session.commit()


async def first_sync_reviewed_stock(company_id: str, platform: str) -> dict:
    """The store stock figure per item the person reviewed on the connection's first sync,
    with where it was read (ConnectorFirstSync.reviewed_stock); empty when none was reviewed."""
    from celerp.db import SessionLocal as AsyncSessionLocal
    from celerp.models.connector_first_sync import ConnectorFirstSync

    async with AsyncSessionLocal() as session:
        row = await session.get(ConnectorFirstSync, (str(company_id), platform))
        return dict(row.reviewed_stock or {}) if row is not None else {}


async def list_unsynced_invoices(company_id: str, platform: str) -> list:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.list_unsynced_invoices(company_id, platform=platform)


async def invoice_for_push(company_id: str, entity_id: str, platform: str) -> dict | None:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.invoice_for_push(company_id, entity_id, platform)


# A line Celerp adds is always worded the same, so a request compares equal whoever's sync builds it.
PUSH_LANG = "en"


def push_lines(inv: dict) -> list[dict]:
    """The lines an invoice is sent with: its own, then its shipping as one more."""
    from ui.i18n import t

    shipping = inv.get("shipping")
    return [*(inv.get("line_items") or []), *([{
        "description": t("field.shipping", PUSH_LANG), "quantity": 1, "unit_price": shipping, "line_total": shipping,
    }] if shipping else [])]


def push_hold(inv: dict, service: str) -> str | None:
    """Why an invoice cannot be sent to ``service`` at its own total, or None. Its tax needs a tax
    code of ``service``, which Celerp does not hold and never guesses. QuickBooks takes a customer
    only by its id there; Xero takes a name too, and finds or adds the contact of that name."""
    from celerp.services.money import CURRENCY, document_line_amount, money_text, money_total, to_decimal
    from ui.i18n import t

    if inv.get("tax"):
        return t("connectors.attention_push_tax", service=service)
    currency = inv.get(CURRENCY)
    charged = money_text(money_total([
        *(document_line_amount(line, currency) or 0 for line in push_lines(inv)),
        -to_decimal(inv.get("discount") or 0),
    ]), currency)
    total = charged if inv.get("total") is None else money_text(inv["total"], currency)
    if charged != total:
        return t("connectors.attention_push_total", service=service, sum=f"{currency} {charged}",
                 total=f"{currency} {total}")
    if inv.get("customer_external_id") or (service.casefold() == "xero" and inv.get("customer_name")):
        return None
    return t("connectors.attention_push_customer", service=service)


def push_attention(inv: dict, reason: str) -> dict:
    """The attention entry of an invoice that was not sent, linked to the invoice."""
    return {"id": inv["entity_id"], "label": inv.get("ref_id") or inv["entity_id"], "doc_id": inv["entity_id"],
            "reason": reason}


async def mark_doc_pushed(company_id: str, entity_id: str, platform: str, external_id: str, entity: str = "invoice") -> None:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.mark_doc_pushed(company_id, entity_id, platform, external_id, entity=entity)


async def update_contact_from_stripe(company_id: str, customer: dict) -> str:
    """A change to a Stripe customer, followed by the contact imported for it, if any."""
    from celerp_contacts import services as contacts_svc
    outcome, _ = await contacts_svc.upsert_contact_from_stripe(company_id, customer, None)
    return outcome
