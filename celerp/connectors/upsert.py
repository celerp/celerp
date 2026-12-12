# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Shared upsert helpers for all connectors. Single source of truth.

Each helper opens its own DB session (via the target service) so connectors
never manage session lifecycle. Imports are deferred to keep connector import
light and to respect default-module load order.
"""
from __future__ import annotations


async def import_store_product(
    ctx, connector, *, key: str, label: str, result, pending: dict, first_sync=None,
    errors: list[str], **fields,
) -> str | None:
    """Import one store product for a product pull and return the item it landed on,
    or None when nothing more should happen to it (no SKU, refused, disabled, or left
    alone by a first sync that creates nothing or was not reviewed for it).

    A product with no SKU is not imported and waits on a person (``pending``, keyed
    by ``key``). A linked product changed in both systems keeps Celerp's values and
    waits on a person with both. ``first_sync`` carries the first sync's choices and
    collects what it did; it acts only on the store products its preview showed, each
    resolving to the item shown, and any other waits on a person."""
    from celerp.connectors.base import ExternalImportRecord
    from celerp_inventory.services import upsert_external_product
    from ui.i18n import t

    sku = fields.pop("sku")
    if not sku:
        pending[key] = {"id": key, "label": label, "kind": "no_sku",
                        "reason": t("connectors.attention_no_sku", service=connector.display_name)}
        result.skipped += 1
        return None
    # A store product the preview did not show (in the store since) is left alone.
    outcome = "unreviewed" if first_sync is not None and key not in first_sync.reviewed else None
    record = ExternalImportRecord(first_sync=None if first_sync is None else first_sync.record.first_sync)
    options = {} if first_sync is None else {
        "link_only": first_sync.match == "keep",
        "create": first_sync.create,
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
        errors.append(f"SKU {sku}: {exc}")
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
    return None if outcome in ("disabled", "skipped") else entity_id


def carried_attention(attention: list[dict] | None, pending: dict, processed: set[str]) -> list[dict]:
    """This run's entries, then the previous run's for records this run did not read."""
    return list(pending.values()) + [
        entry for entry in (attention or [])
        if entry.get("id") and str(entry["id"]) not in processed
    ]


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
                                  processed: set[str]) -> list[dict]:
    """The entries of issued invoices their platform changed (``hold_issued_change``): this
    run's, then the previous run's for orders this run did not read. A payment that waited is
    recorded here once it can be, so it never depends on the platform sending the order again."""
    from celerp.connectors.base import GovernedChange
    from celerp_docs import doc_service as docs_svc

    for entry in attention or []:
        record_id = str(entry.get("id"))
        if not entry.get("payment") or record_id in processed:
            continue
        processed.add(record_id)
        try:
            await docs_svc.record_waiting_payment(company_id, connector.display_name, entry)
        except GovernedChange as change:
            hold_issued_change(pending, attention, record_id, entry.get("label") or record_id, change)
    return carried_attention(
        [e for e in attention or [] if e.get("signature") or e.get("payment")], pending, processed)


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


def woocommerce_reconciliation_signature(order: dict) -> str:
    from celerp_docs import doc_service as docs_svc
    return docs_svc.woocommerce_reconciliation_signature(order)


async def list_imported_woocommerce_order_ids(company_id: str) -> list[str]:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.list_imported_woocommerce_order_ids(company_id)


async def hold_missing_woocommerce_order(company_id: str, order_id: str) -> dict | None:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.hold_missing_woocommerce_order(company_id, order_id)


async def upsert_contact_from_shopify(company_id: str, customer: dict) -> str:
    from celerp_contacts import services as contacts_svc
    return await contacts_svc.upsert_contact_from_shopify(company_id, customer)


async def upsert_contact_from_quickbooks(company_id: str, customer: dict) -> str:
    from celerp_contacts import services as contacts_svc
    return await contacts_svc.upsert_contact_from_quickbooks(company_id, customer)


async def upsert_contact_from_xero(company_id: str, contact: dict) -> str:
    from celerp_contacts import services as contacts_svc
    return await contacts_svc.upsert_contact_from_xero(company_id, contact)


# -- Outbound: read the Celerp-side list of records to push ---------------------

async def list_items_with_external_id(company_id: str, platform: str) -> list:
    from celerp_inventory import services as items_svc
    return await items_svc.list_items_with_external_id(company_id, platform=platform)


async def list_item_for_external_identity(
    company_id: str, platform: str, product_id: str, variation_id: str | None
) -> list:
    from celerp_inventory import services as items_svc
    return await items_svc.list_item_for_external_identity(
        company_id, platform, product_id, variation_id
    )


async def list_items_modified_since_last_sync(company_id: str, platform: str) -> list:
    from celerp_inventory import services as items_svc
    return await items_svc.list_items_modified_since_last_sync(company_id, platform=platform)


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


async def list_unsynced_invoices(company_id: str, platform: str) -> list:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.list_unsynced_invoices(company_id, platform=platform)


async def invoice_for_push(company_id: str, entity_id: str, platform: str) -> dict | None:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.invoice_for_push(company_id, entity_id, platform)


async def mark_doc_pushed(company_id: str, entity_id: str, platform: str, external_id: str, entity: str = "invoice") -> None:
    from celerp_docs import doc_service as docs_svc
    return await docs_svc.mark_doc_pushed(company_id, entity_id, platform, external_id, entity=entity)
