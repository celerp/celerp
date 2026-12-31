# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Shared activity feed helpers.

Single source of truth for event type labels, time formatting, entity URL
resolution, and detail extraction from ledger entry data dicts.

All activity/history sections should use ``activity_table()`` for DRY rendering.
"""

from __future__ import annotations
from ui.components.cards import section_header

from collections.abc import Callable
from typing import NamedTuple

from decimal import Decimal, InvalidOperation

from fasthtml.common import *
from celerp.services.field_schema import DEFAULT_ITEM_SCHEMA, cost_columns
from celerp.services.ledger_display import map_location_ids
from celerp.services.list_behavior import LINE_NAME_FIELDS, SCAN_RUNS_FIELD, SUPPLIER_DOC_TYPES
from celerp.services.money import to_decimal, to_float
from celerp.services.pricing import PRICE_LISTS_FALLBACK
from celerp.services.units import line_receive_kind
from celerp.tax_regimes import tax_entries, tax_text
from ui.i18n import t, get_lang, category_label, doc_type_label, field_label, price_list_label
from ui.components.table import EMPTY, display_enum, fmt_money, fmt_rate, searchable_select
from ui.components.deleted_items import deleted_label
from ui.components.encode import safe_url

# Known ledger event types. The label for each is resolved at render time via
# ``t("event.<event_type>")`` (see event_label); values here are those i18n keys,
# derived mechanically so the key set can never drift from the type list. Kept as a
# dict (not a set) so membership tests and the single-source guard read unchanged.
_EVENT_TYPES: tuple[str, ...] = (
    "item.created", "item.updated", "item.deleted",
    "item.quantity.adjusted", "item.quantity_adjusted", "item.transferred",
    "item.expired", "item.reserved", "item.unreserved", "item.pricing.set",
    "item.status.set", "item.split", "item.split_from", "item.merged",
    "item.transform", "item.transformed_from", "item.source_deactivated",
    "item.merge_undone", "item.unmerged",
    "item.fulfilled", "item.fulfillment_reversed", "item.consumed", "item.produced",
    "item.inventory_account.recorded", "item.inventory_account.moved", "item.consignor_payable.recorded",
    "item.consignment.bought", "item.inventory_on_books.recorded",
    "mfg.order.wip_opened", "mfg.order.wip_unresolved",
    "fa.class.created", "fa.class.updated", "fa.asset.created", "fa.asset.updated", "fa.asset.status",
    "fa.asset.financials", "fa.asset.moved", "fa.movement.recorded", "fa.movement.updated", "fa.maint.recorded", "fa.maint.status",
    "fa.asset.exception", "fa.reading.recorded", "fa.skip.recorded", "fa.skip.withdrawn",
    "fa.correction.requested", "fa.correction.applied", "fa.correction.withdrawn", "fa.correction.undone",
    "fa.review.recorded", "fa.review.status", "fa.recon.recorded",
    "fa.taxbook.recorded", "fa.taxyear.recorded", "fa.yearend.recorded",
    "fa.asset.file_attached", "fa.asset.file_tagged", "fa.asset.file_described", "fa.asset.file_deleted",
    "fa.asset.confirmed", "fa.asset.problem", "fa.check.recorded", "fa.check.removed",
    "fa.maint.updated", "fa.reminder.created", "fa.reminder.changed",
    "doc.created", "doc.updated", "doc.finalized", "doc.paid", "doc.voided",
    "doc.sent", "doc.marked_sent", "doc.converted", "doc.converted_to_bill", "doc.lines_invoiced", "doc.lines_returned",
    "doc.collection", "doc.payment.received", "doc.payment.refunded", "doc.payment.refund_reversed", "doc.payment.stripe_released", "doc.payment.disputed", "doc.payment.dispute_moved",
    "doc.payment.voided", "doc.payment.deleted", "doc.received", "doc.fulfilled", "doc.partially_fulfilled",
    "doc.fulfillment_reversed", "doc.partially_reverted", "doc.line_received",
    "doc.line_returned", "doc.items_returned", "doc.shared", "doc.reverted_to_draft", "doc.fund_changed", "doc.statutory",
    "fund.created", "fund.updated", "fund.archived", "fund.unarchived",
    "rev_schedule.created", "rev_schedule.amended", "rev_schedule.fund_changed",
    "crm.contact.created", "crm.contact.updated", "crm.contact.merged", "crm.contact.tagged",
    "crm.contact.note_added", "crm.contact.note_updated", "crm.contact.note_removed",
    "crm.contact.person_added", "crm.contact.person_updated", "crm.contact.person_removed",
    "crm.contact.address_added", "crm.contact.address_updated", "crm.contact.address_removed",
    "crm.contact.statement_sent", "crm.contact.collection_binding",
    "crm.deal.created", "crm.deal.updated", "crm.deal.stage_changed", "crm.deal.won",
    "crm.deal.lost", "crm.deal.deleted", "crm.deal.reopened",
    "memo.created", "memo.returned",
    "scan.checked_in", "scan.checked_out",
    "acc.period.closed", "acc.period.reopened", "acc.reconciliation.reopened", "acc.bank_statement.done",
    "doc.closed",
    "doc.linked", "doc.note_added", "doc.note_removed", "doc.note_updated", "doc.patched",
    "doc.pushed", "doc.receive_undone", "doc.renumbered", "doc.reopened", "doc.return_received",
    "doc.return_undone", "doc.shared_import", "doc.unvoided", "item.cost_adjusted",
    "item.landed_cost.allocated", "item.patched", "item.recipe.set", "item.returned_to_supplier",
    "item.supplier_return_undone", "doc.supplier_return_undone",
    "item.snapshot", "item.workflow.set", "item.written_off", "list.closed", "list.created",
    "list.finalized", "list.note_added", "list.note_removed", "list.note_updated", "list.patched",
    "list.reopened", "list.reverted", "list.totals_recalculated", "list.totals_restored",
    "list.updated", "list.voided", "mfg.operation.recorded",
    "mfg.order.cancelled", "mfg.order.completed", "mfg.order.created", "mfg.order.issued",
    "mfg.order.on_hold", "mfg.order.received", "mfg.order.resumed", "mfg.order.scheduled",
    "mfg.order.started", "mfg.order.returned", "mfg.order.receipt_undone", "mfg.order.reopened",
    "mfg.order.wip_reconciled", "mfg.order.output_repaired", "mp.listing.created",
    "mp.listing.published", "mp.listing.unpublished", "mp.listing.updated", "mp.order.cancelled",
    "mp.order.fulfilled", "mp.order.received", "received_doc.booked", "received_doc.draft_updated",
    "received_doc.imported", "received_doc.reconciled", "received_doc.revised",
    "shop.sync.disabled", "shop.sync.enabled", "sub.cancelled", "sub.created", "sub.expired",
    "sub.generated", "sub.paused", "sub.resumed", "sub.updated", "sys.api_key.created",
    "sys.api_key.revoked", "sys.backup.created", "sys.company.created", "sys.localization.applied",
    "sys.user.created", "sys.user.deactivated", "tax_return.amended", "tax_return.answered",
    "tax_return.carried", "tax_return.filed",
    "tax_return.line_classified", "tax_return.line_excluded", "tax_return.line_unmarked",
    "tax_return.prepared", "tax_return.record_reconciled", "tax_return.restored",
)
EVENT_TYPE_LABELS: dict[str, str] = {et: f"event.{et}" for et in _EVENT_TYPES}


# File events (item.file.*, doc.file_*, crm.contact.file_*) share one label set and one
# renderer across all entity types, keyed by the operation suffix (attached/tagged/...).
_FILE_ENTITY_SEG = {"item": "items", "contact": "contacts", "doc": "docs", "list": "lists"}
# File-op label i18n keys, resolved at render time (see event_label). Keyed by the
# operation suffix; the value is the ``event.file.<op>`` key.
_FILE_OP_LABELS = {op: f"event.file.{op}" for op in
                   ("attached", "tagged", "deleted", "description_updated", "hero_set")}


def _is_file_event(event_type: str) -> bool:
    """True for any entity's file event (item.file.*, doc.file_*, crm.contact.file_*)."""
    return ".file." in event_type or ".file_" in event_type


def _file_op(event_type: str) -> str:
    """The operation of a file event (attached/tagged/deleted/...), entity-agnostic."""
    return event_type.split("file")[-1].lstrip("._")


def _title_case(event_type: str) -> str:
    return event_type.replace(".", " ").replace("_", " ").title()


# Events kept as an email attempt record, written before the email goes out: the label follows
# the attempt state in the event's metadata result (an earlier build's record holds only a sent
# result). Sent reads as the event type's own label; failed as ``.failed``; anything else
# (sending, or cut off unanswered) as ``.unconfirmed``.
_ATTEMPT_EVENTS = frozenset({"crm.contact.statement_sent"})


def event_label(event_type: str, metadata: dict | None = None) -> str:
    """Human label for a ledger event_type string, in the current request language.

    Known types resolve their label at render time via ``t()``; an unknown type
    falls back to a title-cased form of the raw string (a data enum we do not
    ship a catalog entry for). An email attempt event reads by the state its
    ``metadata`` records (see _ATTEMPT_EVENTS); without an event's metadata (a list of
    event types) it reads as its type."""
    if _is_file_event(event_type):
        key = _FILE_OP_LABELS.get(_file_op(event_type))
        return t(key) if key else _title_case(event_type)
    if event_type in _ATTEMPT_EVENTS and metadata is not None:
        state = (metadata.get("result") or {}).get("state")
        return t(f"event.{event_type}" if state == "sent" else
                 f"event.{event_type}.{'failed' if state == 'failed' else 'unconfirmed'}")
    key = EVENT_TYPE_LABELS.get(event_type)
    return t(key) if key else _title_case(event_type)


def _file_event_detail(e: dict, data: dict, event_type: str):
    """Detail cell for file events (item/contact/doc): the filename linked to the
    file's download URL — except deletions, where the file is gone (name only).
    Old events that predate the captured filename fall back to a short file id."""
    op = _file_op(event_type)
    file_id = str(data.get("file_id") or "")
    entity_id = str(e.get("entity_id") or "")
    filename = data.get("filename") or (file_id[:8] if file_id else "file")
    seg = _FILE_ENTITY_SEG.get(str(data.get("entity_type") or ""))
    if op == "deleted" or not (seg and file_id and entity_id):
        name_ft = filename
    else:
        name_ft = A(filename, href=safe_url(f"/{seg}/{entity_id}/files/{file_id}/download"), cls="table-link")
    suffix = ""
    if op == "tagged" and data.get("document_tag"):
        suffix = f" → {data['document_tag']}"
    elif op == "description_updated" and data.get("description"):
        suffix = f": {data['description']}"
    return Span(name_ft, suffix) if suffix else name_ft


def relative_time(ts: str) -> str:
    """Format an ISO timestamp as a relative string (e.g. '3h ago')."""
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        s = int((now - dt).total_seconds())
        if s < 60:
            return t("time.just_now")
        if s < 3600:
            return t("time.minutes_ago", n=s // 60)
        if s < 86400:
            return t("time.hours_ago", n=s // 3600)
        return t("time.days_ago", n=s // 86400)
    except Exception:
        return ts[:10] if ts else ""


def entity_url(entity_id: str) -> str:
    """Return the UI URL for an entity_id, or '' if unknown."""
    if not entity_id:
        return ""
    if entity_id.startswith("item:"):
        return f"/inventory/{entity_id}"
    if entity_id.startswith("doc:"):
        return f"/docs/{entity_id}"
    if entity_id.startswith("list:"):
        return f"/lists/{entity_id}"
    if entity_id.startswith("contact:"):
        return f"/contacts/{entity_id}"
    if entity_id.startswith("deal:"):
        return f"/crm/deals/{entity_id}"
    if entity_id.startswith("je:auto:"):
        # je:auto:{doc_id}:{op} — link back to the source document
        rest = entity_id[len("je:auto:"):]  # e.g. "doc:INV-2026-0001:fin"
        parts = rest.rsplit(":", 1)
        if len(parts) == 2:
            return f"/docs/{parts[0]}"
    return ""


def fmt_qty(quantity) -> str:
    """Format a quantity/pieces/weight with the right decimal count: trims trailing
    zeros and float noise (8.0 -> '8', 7.50 -> '7.5', 7.1000000001 -> '7.1')."""
    if quantity is None:
        return ""
    try:
        d = to_decimal(quantity).normalize()
    except (InvalidOperation, ValueError, TypeError):
        return str(quantity)
    # "f" writes a normalized whole number (8E+1) in full (80), at any size.
    return format(d, "f")


def fmt_price(value, price_type: str | None = None, currency: str | None = None) -> str:
    """Format a price/amount at the right precision: per-unit ``*_price`` fields use rate
    precision (trailing zeros trimmed), totals/amounts use currency precision."""
    if value is None:
        return ""
    if price_type and price_type.endswith("_price") and price_type != "cost_total":
        return fmt_rate(value, currency)
    return fmt_money(value, currency)


def _item_brief_summary(items, limit: int = 6) -> str:
    """'SKU ×qty, SKU ×qty' from a list of {sku/item_id, quantity} dicts — used to name the
    items in document fulfillment/receipt/reversal activity entries. Received items carry their
    count as ``quantity_received``; fulfilled/reversed items as ``quantity``."""
    if not isinstance(items, list):
        return ""
    parts: list[str] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        sku = str(it.get("sku") or "")
        if not sku:
            iid = str(it.get("item_id") or "")
            sku = iid[5:] if iid.startswith("item:") else iid
        if not sku:
            sku = str(it.get("name") or "")
        if not sku:
            continue
        qty = it.get("quantity")
        if qty is None:
            qty = it.get("quantity_received")
        parts.append(f"{sku} ×{fmt_qty(qty)}" if qty is not None else sku)
    summary = ", ".join(parts[:limit])
    if len(parts) > limit:
        summary += " " + t("activity.more", n=len(parts) - limit)
    return summary


def _line_item_type(li: dict) -> str:
    """Best-effort audit label for a line item's kind. Bills/POs carry an explicit
    ``receive_as`` (stock/expense); otherwise a line that links a catalog item (has a
    sku/id) is treated as stock and a free-typed line as non-stock. The history renderer
    has no catalog access, so a service catalog item on an invoice reads as 'Stock'."""
    if not isinstance(li, dict):
        return t("activity.non_stock")
    if li.get("receive_as"):
        return t(f"doc.{line_receive_kind(li)}")
    if li.get("sku") or li.get("item_id") or li.get("entity_id"):
        return t("activity.stock")
    return t("activity.non_stock")


# scan_runs is the scan bar's idempotency ledger, not something the user edited.
_SYSTEM_FIELDS = frozenset({"updated_at", "created_at", "moved_at", "customs_saved", SCAN_RUNS_FIELD})

# Document totals that are computed from line_items + header fields (doc_money).
# Editing an item's price or quantity recalculates these, but the user's action was the line
# edit alone - so they are suppressed from change summaries to avoid noise like
# "Subtotal: x → y, Total: x → y" alongside the real "ItemName: x → y".
_DERIVED_DOC_FIELDS = frozenset({"subtotal", "total", "tax_amount", "discount_amount", "amount_outstanding"})
# Events whose change is a list's total itself (recalculated or restored), shown as "Total: x → y".
_TOTAL_EVENT_TYPES = frozenset({"list.totals_recalculated", "list.totals_restored"})

# Field keys shown in activity change summaries; the label for each is resolved at
# render time via ``t("field.<key>")`` (see _fields_changed_summary). Values are those
# i18n keys, derived mechanically so the catalog set cannot drift from the field list.
_FIELD_LABEL_KEYS: tuple[str, ...] = (
    "contact_name", "contact_company_name", "contact_id", "commission_contact_id",
    "contact_billing_address", "contact_shipping_address", "contact_phone",
    "contact_email", "contact_tax_id", "payment_terms", "ref_id", "due_date",
    "issue_date", "amount_outstanding", "total", "status", "description",
    "customer_note", "internal_note", "currency", "price_list", "terms_text",
    "shipping_attn", "doc_number", "name", "sku", "quantity", "price",
    "category", "barcode", "location", "location_id", "from_location_id", "to_location_id",
)
_FIELD_LABELS: dict[str, str] = {k: f"field.{k}" for k in _FIELD_LABEL_KEYS}
# Item fields not listed above read as their inventory column headers do.
_ITEM_FIELDS: dict[str, dict] = {f["key"]: f for f in [*DEFAULT_ITEM_SCHEMA, *cost_columns(PRICE_LISTS_FALLBACK)]}


def _field_name(key: str) -> str:
    """Display name for a changed field key; a module's own field reads by the label it
    registered (register_fields); an unknown key (a custom attribute) is title-cased as named."""
    if key in _FIELD_LABELS:
        return t(_FIELD_LABELS[key])
    if _MODULE_FIELD_LABELS.get(key):
        return t(_MODULE_FIELD_LABELS[key])
    field = _ITEM_FIELDS.get(key)
    return field_label(field) if field else key.replace("_", " ").title()

# Fields a module names itself in History: each describer reads the field's change
# ({"old", "new"} or {"old", "drop"}) and returns its line, or None to leave it out.
# Checked before the generic rendering, so no such field reads as its internal name.
_FIELD_DESCRIBERS: dict[str, Callable[[dict], str | None]] = {}
# The label key each such field reads by in History's Field filter, the one its own page
# uses; None for a field History never shows.
_MODULE_FIELD_LABELS: dict[str, str | None] = {}


def register_fields(fields: dict[str, tuple[str, Callable[[dict], str | None]] | None]) -> None:
    """Name how History shows each of a module's own fields: (label key, describer), or None
    for a field History never shows."""
    for key, entry in fields.items():
        label, describe = entry or (None, lambda c: None)
        _MODULE_FIELD_LABELS[key], _FIELD_DESCRIBERS[key] = label, describe


def change_text(label: str, old: str | None, new: str | None) -> str | None:
    """'Label: old → new', an empty side read as none; None when both sides read the same,
    so History never shows a change the page would not."""
    old, new = old or t("activity.none"), new or t("activity.none")
    return None if old == new else f"{label}: {old} → {new}"


# A document's own fund choice is named, never by its raw fund id; who set it and why are the
# choice's own record, not changed fields of their own.
register_fields({
    "fund_choice": ("fund.document_label", lambda change: t("activity.changed", item=t("fund.document_label"))),
    "fund_choice_source": None,
    "fund_choice_reason": None,
})


# ID fields that carry a raw entity-ID value; suppressed when a companion
# human-readable field is present in the same changeset.
_ID_FIELD_COMPANIONS: dict[str, str] = {
    "contact_id": "contact_name",
    "commission_contact_id": "commission_contact_name",
}


def _category(key: str, category_names: dict | None) -> str:
    """A category as the page shows it: from the caller's ``category_labels`` map, else
    ``category_label`` (a library category in the user's language, else the key)."""
    return (category_names or {}).get(key) or category_label(key)


def _price_name(price_type: str) -> str:
    """A price change's price: its field key, or a price list's name as the API also accepts;
    a system list named by name reads in the user's language."""
    label = price_list_label(price_type) if price_type else t("field.price")
    return _field_name(price_type) if label == price_type else label


_QUANTITY_EVENTS = ("item.quantity.adjusted", "item.quantity_adjusted")


def _reason(data: dict) -> list[str]:
    """The reason recorded with a change, if any, as the part shown after it."""
    return [str(data["reason"])[:80]] if data.get("reason") else []


def _event_change(data: dict, event_type: str, currency: str | None = None) -> tuple[str, str, str | None, str] | None:
    """(field key, field label, old value, new value) of an event that changes one field by its
    own kind: a move, a status, a quantity or a price. The old value is "" when there was none and None when
    the entry does not say; the new value is "" for a price change naming none.
    The whole is None for any other event, or a move, status or quantity naming no new value."""
    if event_type == "item.transferred":
        to = data.get("to_location_name") or data.get("to_location_id") or data.get("location_name") or data.get("location_id")
        frm = data.get("from_location_name") or data.get("from_location_id")
        return ("location_id", _field_name("location_id"), str(frm) if frm else None, str(to)) if to else None
    if event_type == "item.status.set" and data.get("new_status"):
        old = data.get("old_status")
        return ("status", _field_name("status"), display_enum(old, "item_status") if old else None,
                display_enum(data["new_status"], "item_status"))
    if event_type in _QUANTITY_EVENTS:
        old, new = data.get("prior_qty"), data.get("new_qty", data.get("quantity"))
        return None if new is None else ("quantity", _field_name("quantity"), None if old is None else fmt_qty(old), fmt_qty(new))
    if event_type == "item.pricing.set":
        key, old, new = data.get("price_type", ""), data.get("old_price"), data.get("new_price")
        # An entry without old_price was recorded before the replaced value was kept.
        return (key, _price_name(key), None if "old_price" not in data else "" if old is None else
                fmt_price(old, key, currency), "" if new is None else fmt_price(new, key, currency))
    return None


def detail_from_entry(data: dict, event_type: str, currency: str | None = None,
                      category_names: dict | None = None, *, docs_on: bool = False) -> str:
    """Extract a short human-readable detail string from a ledger entry's data dict.

    category_names: ``category_labels`` of the company's category names, so a renamed or
    company-made category reads as named rather than as its key.
    docs_on: the company can open Documents (``can_open``), so a line's tax change reads as one."""
    if not data or not isinstance(data, dict):
        return ""
    fields_changed = data.get("fields_changed", {})
    if fields_changed and isinstance(fields_changed, dict):
        summary = _fields_changed_summary(fields_changed, currency, category_names,
                                          show_totals=event_type in _TOTAL_EVENT_TYPES, docs_on=docs_on)
        if summary:
            return summary
        # fields_changed was present but all entries were noise (empty→empty etc.)
        # Fall through to event-type-specific detail - no generic "Updated" fallback.
    if change := _event_change(data, event_type, currency):
        key, label, old, new = change
        if key == "quantity":
            return " - ".join([t("activity.qty_to", qty=new),
                               *_reason(data)])
        if key in ("location_id", "status"):
            return f"{old} → {new}" if old else f"→ {new}"
        if not new:
            return label
        return f"{label} → {new}" if old is None else f"{label}: {old or t('activity.none')} → {new}"
    if event_type == "item.returned_to_supplier":
        return " - ".join([t("activity.qty_lc", qty=fmt_qty(data.get("qty"))),
                           *_reason(data)])
    if event_type == "doc.items_returned":
        return str(data.get("notes") or "")[:80]
    if event_type == "item.expired":
        reason = data.get("reason", "")
        return str(reason)[:60] if reason else ""
    if event_type == "item.split":
        child_skus = data.get("child_skus", [])
        if child_skus:
            return f"→ {', '.join(str(s) for s in child_skus)}"
        child_ids = data.get("child_ids", [])
        return t("activity.n_children", n=len(child_ids)) if child_ids else ""
    if event_type == "item.transform":
        child_sku = data.get("child_sku", "")
        child_category = data.get("child_category", "")
        parts = []
        if child_sku:
            parts.append(f"→ {child_sku}")
        if child_category:
            parts.append(f"({_category(child_category, category_names)})")
        return " ".join(parts) if parts else ""
    if event_type == "item.merged":
        sources = data.get("source_entity_ids", [])
        source_skus = data.get("source_skus", {})
        qty = data.get("resulting_qty")
        if source_skus:
            sku_list = ", ".join(str(v) for v in source_skus.values())
            parts = [t("activity.merged_from_skus", skus=sku_list)]
        elif sources:
            parts = [t("activity.merged_from_sources", n=len(sources))]
        else:
            parts = []
        if qty is not None:
            parts.append(t("activity.qty_eq", qty=qty))
        return " - ".join(parts) if parts else ""
    if event_type == "item.source_deactivated":
        merged_into_sku = data.get("merged_into_sku", "")
        merged_into = data.get("merged_into", "")
        original_qty = data.get("original_qty")
        label = merged_into_sku or merged_into
        parts = [f"→ {label}"] if label else []
        if original_qty is not None:
            parts.append(t("activity.qty_was_lc", qty=original_qty))
        return " - ".join(parts) if parts else ""
    if event_type == "item.consumed":
        qty = data.get("quantity_consumed")
        return t("activity.qty_consumed", qty=qty) if qty is not None else ""
    if event_type == "item.produced":
        qty = data.get("quantity_produced")
        return t("activity.qty_produced", qty=qty) if qty is not None else ""
    # --- Document-specific events ---
    doc_ref = data.get("doc_number") or data.get("ref_id") or data.get("ref") or ""
    if event_type == "doc.created":
        doc_type = data.get("doc_type", "")
        label = doc_type_label(doc_type) if doc_type else t("activity.document")
        return f"{label} {doc_ref}" if doc_ref else label
    if event_type == "doc.finalized":
        return doc_ref or ""
    if event_type == "doc.sent":
        recipient = data.get("sent_to") or data.get("recipient") or ""
        parts = []
        if doc_ref:
            parts.append(doc_ref)
        if recipient:
            parts.append(t("activity.to_recipient", recipient=recipient))
        return " ".join(parts) if parts else ""
    if event_type == "doc.marked_sent":
        return doc_ref or ""
    if event_type == "doc.paid":
        amount = data.get("amount")
        parts = [doc_ref] if doc_ref else []
        if amount is not None:
            parts.append(t("activity.amount", amount=fmt_money(amount, currency)))
        return " - ".join(parts) if parts else ""
    if event_type == "doc.payment.received":
        amount = data.get("amount")
        parts = [doc_ref] if doc_ref else []
        if amount is not None:
            parts.append(t("activity.amount", amount=fmt_money(amount, currency)))
        return " - ".join(parts) if parts else ""
    if event_type == "doc.payment.refunded":
        amount = data.get("amount")
        parts = [doc_ref] if doc_ref else []
        if amount is not None:
            parts.append(t("activity.refunded", amount=fmt_money(amount, currency)))
        return " - ".join(parts) if parts else ""
    if event_type == "doc.payment.refund_reversed":
        amount = data.get("amount")
        parts = [doc_ref] if doc_ref else []
        if amount is not None:
            parts.append(t("activity.amount", amount=fmt_money(amount, currency)))
        return " - ".join(parts) if parts else ""
    if event_type in ("doc.payment.voided", "doc.payment.deleted"):
        amount = data.get("amount")
        reason = data.get("void_reason") or data.get("delete_reason") or ""
        parts = []
        if amount is not None:
            parts.append(t("activity.amount", amount=fmt_money(amount, currency)))
        if reason:
            parts.append(str(reason)[:80])
        return " - ".join(parts) if parts else ""
    if event_type == "doc.voided":
        reason = data.get("reason", "")
        parts = [doc_ref] if doc_ref else []
        if reason:
            parts.append(str(reason)[:80])
        return " - ".join(parts) if parts else ""
    if event_type == "doc.reverted_to_draft":
        reason = data.get("reason", "")
        parts = [doc_ref] if doc_ref else []
        if reason:
            parts.append(str(reason)[:80])
        return " - ".join(parts) if parts else ""
    if event_type == "doc.line_received":
        desc = data.get("description") or data.get("sku") or ""
        qty = data.get("quantity")
        loc = data.get("location_name") or data.get("location_id") or ""
        parts = []
        if desc:
            parts.append(desc)
        if qty is not None:
            parts.append(t("activity.qty_lc", qty=qty))
        if loc:
            parts.append(t("activity.at_loc", loc=loc))
        return " - ".join(parts) if parts else ""
    if event_type == "doc.line_returned":
        desc = data.get("description") or data.get("sku") or ""
        qty = data.get("quantity")
        parts = []
        if desc:
            parts.append(desc)
        if qty is not None:
            parts.append(t("activity.qty_lc", qty=qty))
        return " - ".join(parts) if parts else ""
    if event_type == "doc.converted_to_bill":
        bill_ref = data.get("bill_number") or data.get("bill_ref") or ""
        return t("activity.bill_number", ref=bill_ref) if bill_ref else ""
    if event_type == "doc.converted":
        target_ref = data.get("target_ref") or data.get("target_doc_number") or ""
        return f"→ {target_ref}" if target_ref else (doc_ref or "")
    if event_type == "doc.updated":
        return _fields_changed_summary(fields_changed, currency, category_names, docs_on=docs_on)
    if event_type == "doc.shared":
        return doc_ref or ""
    if event_type == "doc.received":
        return _item_brief_summary(data.get("received_items"))
    if event_type in ("doc.fulfilled", "doc.partially_fulfilled"):
        summary = _item_brief_summary(data.get("fulfilled_items"))
        if event_type == "doc.partially_fulfilled":
            pending = _item_brief_summary(data.get("unfulfilled_items"))
            if summary and pending:
                return f"{summary} ({t('activity.pending', items=pending)})"
        return summary
    if event_type in ("doc.fulfillment_reversed", "doc.partially_reverted"):
        return _item_brief_summary(data.get("reversed_items"))
    return ""


# Field-type buckets for formatting change-summary values (H11).
QTY_FIELD_KEYS = frozenset({"quantity", "pieces", "reserved_quantity", "weight"})
_MONEY_FIELD_KEYS = frozenset({"cost_total", "cost_price", "total", "subtotal", "tax", "tax_total",
                               "tax_amount", "discount_amount", "amount", "amount_outstanding",
                               "price", "unit_price"})
_DATE_FIELD_KEYS = frozenset({"due_date", "issue_date", "expiry_date", "date", "payment_date"})


def is_money_field(key: str) -> bool:
    """A field holding a currency amount: the named totals and prices, or any *_price / *_total."""
    return key in _MONEY_FIELD_KEYS or key.endswith("_price") or key.endswith("_total")


def _fmt_field_value(key: str, value, currency: str | None, category_names: dict | None = None) -> str:
    """Format a single changed-field value by its field type: integer/clean pieces & qty,
    currency money, ISO dates as dates; anything else falls back to capped text."""
    if value is None:
        return t("activity.none")
    if isinstance(value, bool):
        return t("settings.yes") if value else t("settings.no")
    if key in QTY_FIELD_KEYS:
        return fmt_qty(value)
    if is_money_field(key):
        return fmt_price(value, key, currency)
    if key in _DATE_FIELD_KEYS or key.endswith("_date"):
        return str(value)[:10]
    if key == "category":
        return _category(str(value), category_names)
    s = str(value)
    return s[:40] + "…" if len(s) > 40 else s


def _change_old_new(change):
    """Unpack a fields_changed entry into (old, new). Entries are usually {"old","new"} dicts,
    but a bare value is treated as the new value with no known old."""
    if isinstance(change, dict):
        return change.get("old"), change.get("new")
    return None, change


# Fields consumed (and thus hidden from the generic summary) when a header-discount change is
# rendered semantically: the discount inputs, plus the totals it recomputes as a side effect.
_DISCOUNT_CONSUMED = frozenset({"discount", "discount_amount", "discount_type", "tax", "subtotal", "total"})


def _discount_change_summary(fields_changed: dict, currency: str | None):
    """If this changeset reflects a header-discount edit, return a semantic summary like
    "Discount Applied: $500.00, Total: 5,885.00 → 5,385.00" and the set of fields it consumes.
    Otherwise return (None, empty set).

    Detection keys on the user-controlled inputs (``discount`` / ``discount_type``), NOT on the
    derived ``discount_amount`` - the latter also shifts when a line edit changes the subtotal of
    a percentage discount, which is not itself a discount action. A missing discount reads as
    zero, and a discount type change counts only while there is a discount to apply it to: a
    save that stamps the type on a document with no discount is not a discount action.
    """
    amt_old = amt_new = None
    for key in ("discount_amount", "discount"):
        if key in fields_changed:
            amt_old, amt_new = _change_old_new(fields_changed[key])
            break
    has_amount = bool(to_float(amt_old or 0) or to_float(amt_new or 0))

    changed = False
    if "discount" in fields_changed:
        old, new = _change_old_new(fields_changed["discount"])
        changed = to_float(old or 0) != to_float(new or 0)
    if not changed and has_amount and "discount_type" in fields_changed:
        old, new = _change_old_new(fields_changed["discount_type"])
        changed = old != new
    if not changed:
        # Discount inputs that did not change the discount are hidden, not dumped as fields.
        return None, frozenset({"discount", "discount_type"})

    if to_float(amt_new or 0) > 0:
        new_str = fmt_price(amt_new, "discount_amount", currency)
        # When an existing discount is changed, show "old → new" like every other field;
        # a brand-new discount (no prior amount) just shows the applied figure.
        if amt_old is not None and to_float(amt_old) > 0 and amt_old != amt_new:
            parts = [t("activity.discount_applied_change",
                       old=fmt_price(amt_old, 'discount_amount', currency), new=new_str)]
        else:
            parts = [t("activity.discount_applied", amount=new_str)]
    else:
        parts = [t("activity.discount_removed")]

    if "total" in fields_changed:
        old, new = _change_old_new(fields_changed["total"])
        if old is not None and new is not None and old != new:
            parts.append(t("activity.total_change",
                           old=fmt_price(old, 'total', currency), new=fmt_price(new, 'total', currency)))
    return ", ".join(parts), _DISCOUNT_CONSUMED


def _line_tax_change_summary(fields_changed: dict, currency: str | None, docs_on: bool):
    """Per-item tax-rate changes from a line_items diff, then the tax the document charges as
    it was recalculated, once, e.g. 'DEMO-AUTO-007 Tax 0% → 7%, Tax: $0.00 → $453.10'. A line's
    own amount is never worked out again here: the document's discount and rounding decide it.

    Returns (parts, consumed). When any per-line tax change is shown the tax amount (``tax`` on a
    document, ``tax_amount`` on a list) is consumed so the history doesn't also dump it bare.
    """
    change = fields_changed.get("line_items")
    if not docs_on or not isinstance(change, dict):  # only Documents gives a line its tax
        return [], frozenset()
    old, new = change.get("old"), change.get("new")
    if not isinstance(old, list) or not isinstance(new, list):
        return [], frozenset()

    from celerp_docs.doc_money import line_tax_rate

    def _rate(li) -> Decimal | None:
        try:
            return line_tax_rate(li)
        except (TypeError, ValueError, InvalidOperation):
            return None

    old_by = {key: li for key, _, li in line_identities(old)}
    parts: list[str] = []
    for key, _, li in line_identities(new):
        prev = old_by.get(key)
        if prev is None:  # added lines are reported by the line_items add/remove diff
            continue
        o_rate, n_rate = _rate(prev), _rate(li)
        if o_rate == n_rate or None in (o_rate, n_rate):
            continue
        name = li.get("sku") or li.get("name") or ""
        label = f"{name} " if name else ""
        parts.append(f"{label}{t('activity.tax')} {float(o_rate):g}% → {float(n_rate):g}%")
    if not parts:
        return [], frozenset()
    scalar = "tax_amount" if "tax_amount" in fields_changed else "tax"
    o_tax, n_tax = _change_old_new(fields_changed.get(scalar) or {})
    if o_tax is not None and n_tax is not None and o_tax != n_tax:
        parts.append(f"{t('activity.tax')}: {fmt_price(o_tax, 'tax', currency)} → {fmt_price(n_tax, 'tax', currency)}")
    return parts, frozenset({"tax", "tax_amount"})


def _doc_tax_change_summary(fields_changed: dict, currency: str | None, show_total: bool):
    """Document-level tax edits from a ``doc_taxes`` diff, e.g. 'Removed Levy 5%, Total:
    210.00 → 200.00'. Returns (parts, consumed); the ``tax`` and ``total`` scalars the edit
    recomputes are consumed, and Total is shown only when no other summary already shows it."""
    change = fields_changed.get("doc_taxes")
    if not isinstance(change, dict):
        return [], frozenset()

    def _by_code(value) -> dict[str, float]:
        return {str(tx.get("code") or ""): float(tx.get("rate") or 0) for tx in tax_entries(value)}

    def _name(code: str, rate: float) -> str:
        pct = f"{rate:g}%"
        return code if code.endswith(pct) else f"{code} {pct}".strip()

    old, new = _by_code(change.get("old")), _by_code(change.get("new"))
    parts = (
        [t("activity.added", item=_name(c, r)) for c, r in new.items() if c not in old]
        + [t("activity.changed", item=f"{c} {old[c]:g}% → {r:g}%") for c, r in new.items()
           if c in old and old[c] != r]
        + [t("activity.removed", item=_name(c, r)) for c, r in old.items() if c not in new]
    )
    if not parts:
        return [], frozenset({"doc_taxes"})
    if show_total and "total" in fields_changed:
        o, n = _change_old_new(fields_changed["total"])
        if o is not None and n is not None and o != n:
            parts.append(t("activity.total_change",
                           old=fmt_price(o, 'total', currency), new=fmt_price(n, 'total', currency)))
    return parts, frozenset({"doc_taxes", "tax", "total"})


def _fields_changed_summary(fields_changed: dict, currency: str | None = None,
                            category_names: dict | None = None, *, show_totals: bool = False,
                            docs_on: bool = False) -> str:
    """Compact summary of field changes from a ledger data dict.

    Scalar changes: "field: old → new", each value formatted by its field type.
    Complex changes (list/dict): "Lines edited", "Contact updated", etc.
    Unknown complex: "field updated".
    show_totals: the change is to the totals themselves, so they are not suppressed as derived.
    docs_on: as in detail_from_entry.
    """
    if not fields_changed or not isinstance(fields_changed, dict):
        return ""

    # A header (whole-document) discount change gets a semantic summary - "Discount Applied: $X"
    # plus just the net effect on Total - instead of dumping every recomputed total (subtotal,
    # tax, total) and a misleading "Lines edited". The consumed keys are then hidden below so
    # they don't double-render.
    discount_summary, consumed = _discount_change_summary(fields_changed, currency)

    # Per-item tax-rate changes render explicitly (which item, the % and the amount); doing so
    # consumes the document-level `tax` scalar so the same change isn't also dumped item-less.
    tax_parts, tax_consumed = _line_tax_change_summary(fields_changed, currency, docs_on)
    # Document-level taxes name the tax added, removed or re-rated, never the internal key.
    doc_tax_parts, doc_tax_consumed = _doc_tax_change_summary(
        fields_changed, currency, show_total="total" not in consumed)
    tax_parts = doc_tax_parts + tax_parts
    consumed = consumed | tax_consumed | doc_tax_consumed

    user_fields = {k: v for k, v in fields_changed.items()
                   if k not in _SYSTEM_FIELDS and (show_totals or k not in _DERIVED_DOC_FIELDS)
                   and k not in consumed
                   and k not in {"attachments", "preview_image_id"}}
    if not user_fields and not discount_summary and not tax_parts:
        return ""

    # Suppress raw-ID fields when the companion human-readable field is also present.
    for id_field, companion in _ID_FIELD_COMPANIONS.items():
        if id_field in user_fields and companion in user_fields:
            del user_fields[id_field]

    # Complex-change label i18n keys, resolved at render time below; values are the
    # ``activity.change.<field>`` keys.
    _COMPLEX_LABELS: dict[str, str] = {k: f"activity.change.{k}" for k in
                                       ("line_items", "received_items", "fulfilled_items",
                                        "taxes", "addresses", "payments", "tc_items", "attributes")}

    scalar_parts: list[str] = []
    complex_labels: list[str] = []

    for k, change in user_fields.items():
        if k in _FIELD_DESCRIBERS:
            if isinstance(change, dict) and "old" in change and change.get("old") == change.get("new") \
                    and not change.get("drop"):
                continue
            if text := _FIELD_DESCRIBERS[k](change if isinstance(change, dict) else {"new": change}):
                scalar_parts.append(text)
            continue
        if isinstance(change, dict):
            old = change.get("old")
            new = change.get("new")
        else:
            old, new = None, change

        # If either value is a list or dict, treat as complex
        if isinstance(old, (list, dict)) or isinstance(new, (list, dict)):
            if k == "line_items" and isinstance(new, list):
                def _li_label(li):
                    name = li.get("name") or li.get("sku") or ""
                    qty = li.get("quantity")
                    return f"{name} ×{fmt_qty(qty)}" if qty is not None else name
                def _li_changed_label(c: LineChange, skip) -> str:
                    name = c.new.get("name") or c.new.get("sku") or ""
                    fields = [f for f in c.fields if f not in skip]
                    if not fields:
                        return ""
                    f = next((f for f in ("quantity", "unit_price", "price") if f in fields), fields[0])
                    if f == "quantity":
                        return f"{name} ×{fmt_qty(c.old.get(f))}→{fmt_qty(c.new.get(f))}"
                    if f in ("unit_price", "price"):
                        return (f"{name} {fmt_price(c.old.get(f), 'unit_price', currency)}"
                                f"→{fmt_price(c.new.get(f), 'unit_price', currency)}")
                    if f in _LINE_NAMED_FIELDS:
                        return f"{name} {line_field_label(f)}"
                    return (f"{name} {line_field_label(f)} {_line_field_value(f, c.old.get(f), currency)}"
                            f"→{_line_field_value(f, c.new.get(f), currency)}")
                def _li_added_label(li):
                    # Audit-facing: name the item TYPE, qty, and unit price at the moment it
                    # was added so an auditor sees e.g. "Stock: Widget ×3 @ $10.00".
                    name = li.get("name") or li.get("sku") or ""
                    detail = f"{_line_item_type(li)}: {name}" if name else _line_item_type(li)
                    qty = li.get("quantity")
                    if qty is not None:
                        detail += f" ×{fmt_qty(qty)}"
                    price = li.get("unit_price")
                    if price is None:
                        price = li.get("price")
                    if price is not None:
                        detail += f" @ {fmt_price(price, 'unit_price', currency)}"
                    return detail

                if isinstance(old, list):
                    # True diff: old and new both present
                    diff = line_diff(old, new)
                    added = [c.new for c in diff.changes if c.kind == "added"]
                    removed = [_li_label(c.old) for c in diff.changes if c.kind == "removed"]
                    # A line tax change already reads in tax_parts, with the tax it charges.
                    changed = [text for c in diff.changes if c.kind == "changed"
                               if (text := _li_changed_label(c, _LINE_TAX_FIELDS if tax_parts else ()))]
                    complex_labels += ([t("activity.lines_reordered")] if diff.reordered else []) \
                        + ([t(_COMPLEX_LABELS[k])] if diff.unreadable else [])
                    parts = (
                        [t("activity.added", item=_li_added_label(li)) for li in added[:2]]
                        + [t("activity.changed", item=x) for x in changed[:2]]
                        + [t("activity.removed", item=x) for x in removed[:2]]
                    )
                    overflow = (len(added) + len(changed) + len(removed)) - len(parts)
                else:
                    # No old state - read every line as a fresh add (type, qty, price).
                    parts = []
                    for li in new:
                        if not isinstance(li, dict):
                            continue
                        if not (li.get("name") or li.get("sku")):
                            continue
                        parts.append(t("activity.added", item=_li_added_label(li)))
                    overflow = max(0, len(parts) - 3)
                if parts:
                    summary = "; ".join(parts[:3])
                    if overflow > 0:
                        summary += " " + t("activity.more", n=overflow)
                    complex_labels.append(summary)
                # line_items diffed explicitly above: a real change produced `parts`. An empty
                # diff means the lines were re-sent unchanged (e.g. a header-discount save), so
                # emit nothing - never fall back to a misleading bare "Lines edited".
                continue
            label_key = _COMPLEX_LABELS.get(k)
            label = t(label_key) if label_key else t("activity.generic_updated", field=_field_name(k))
            if label not in complex_labels:
                complex_labels.append(label)
            continue

        # Treat None / "" / whitespace-only as semantically empty; skip no-op changes.
        def _empty(v) -> bool:
            return v is None or (isinstance(v, str) and not v.strip())

        if _empty(old) and _empty(new):
            continue
        if old == new:
            continue

        label = _field_name(k)
        if not _empty(new):
            if line := change_text(label, None if _empty(old) else _fmt_field_value(k, old, currency, category_names),
                                   _fmt_field_value(k, new, currency, category_names)):
                scalar_parts.append(line)
        else:
            scalar_parts.append(label)

    all_parts = ([discount_summary] if discount_summary else []) + tax_parts + scalar_parts + complex_labels
    if not all_parts:
        return ""
    suffix = "…" if len(all_parts) > 4 else ""
    return ", ".join(all_parts[:4]) + suffix


def format_timestamp(ts: str) -> str:
    """Format an ISO timestamp as 'YYYY-MM-DD HH:MM' for activity tables."""
    if not ts:
        return ""
    # Handle various ISO formats: '2026-03-25T07:30:01+00:00', '2026-03-25 07:30:01'
    clean = ts.replace("T", " ").replace("Z", "")
    # Strip timezone offset if present (e.g. '+00:00')
    if "+" in clean and clean.index("+") > 10:
        clean = clean[:clean.index("+")]
    elif clean.count("-") >= 3:
        # Handle negative UTC offset
        parts = clean.rsplit("-", 1)
        if len(parts) == 2 and ":" in parts[1] and len(parts[1]) <= 6:
            clean = parts[0]
    # Return date + time (minute precision)
    return clean[:16].strip()


def _is_vendor_doc(entry: dict) -> bool:
    """True when the entry's document is one the company pays (a bill, PO, ...)."""
    return str(entry.get("entity_doc_type") or "") in SUPPLIER_DOC_TYPES


def _event_name(entry: dict) -> str:
    """What happened, without the record it happened to."""
    if entry.get("event_type") == "doc.payment.received" and _is_vendor_doc(entry):
        return t("event.doc.payment.made")
    return event_label(str(entry.get("event_type") or ""), entry.get("metadata"))


def _event_display(entry: dict) -> tuple[str, str]:
    """Return (display_text, url) for the Event column.

    Produces linked entity references like 'Contact "Noah Severs" updated'.
    Works with both ledger entries (entity_name) and dashboard activities (name).
    """
    label = _event_name(entry)
    entity_id = str(entry.get("entity_id") or "")
    entity_name = str(entry.get("entity_name") or entry.get("name") or "")
    url = entity_url(entity_id)

    if entity_name:
        return f'{label}: "{entity_name}"', url
    return label, url


def _is_uuid(s: str) -> bool:
    """Return True if string looks like a raw UUID (should not be shown to users)."""
    import re
    return bool(re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", s, re.I))


def actor_label(e: dict) -> str:
    """Who made a change, for display: "Automatically" for work nobody started by hand, a name,
    a name carried in from a company backup marked as such, or "--" when there is none to show."""
    if e.get("actor_automatic"):
        return t("activity.actor_automatic")
    actor = str(e.get("actor_name") or e.get("actor") or e.get("actor_id") or "")
    if not actor or _is_uuid(actor):
        return "--"
    return t("activity.actor_historical", name=actor) if e.get("actor_historical") else actor


def _item_link(entity_id, label: str, anchor=None) -> FT:
    """A linked SKU chip pointing at an item detail page, optionally anchored to a history row."""
    url = entity_url(str(entity_id or ""))
    if url and anchor is not None:
        url = f"{url}#evt-{anchor}"
    return A(label, href=safe_url(url), cls="table-link") if url else Span(label)


def _qpw_delta(d: dict, currency: str | None = None) -> str:
    """'Qty: a → b, Pcs: c → d, Wt: e → f, Cost: g → h' from before/after fields; only
    measures that are present are shown. Cost is currency-formatted (and absent for
    under-manager viewers, since it is redacted server-side)."""
    if not isinstance(d, dict):
        return ""
    parts: list[str] = []
    if d.get("qty_before") is not None or d.get("qty_after") is not None:
        parts.append(f"{t('activity.m_qty')}: {fmt_qty(d.get('qty_before'))} → {fmt_qty(d.get('qty_after'))}")
    if d.get("pieces_before") is not None or d.get("pieces_after") is not None:
        parts.append(f"{t('activity.m_pcs')}: {fmt_qty(d.get('pieces_before'))} → {fmt_qty(d.get('pieces_after'))}")
    if d.get("weight_before") is not None or d.get("weight_after") is not None:
        parts.append(f"{t('activity.m_wt')}: {fmt_qty(d.get('weight_before'))} → {fmt_qty(d.get('weight_after'))}")
    if d.get("cost_before") is not None or d.get("cost_after") is not None:
        parts.append(f"{t('activity.m_cost')}: {fmt_money(d.get('cost_before'), currency)} → {fmt_money(d.get('cost_after'), currency)}")
    return ", ".join(parts)


def _delta_detail(data: dict) -> FT | None:
    """Mother-level 'Delta: {value} {unit}' line for split/transform history.
    Rendered only when a delta was recorded and rounds to non-zero (nothing to explain
    otherwise); a negative delta carries the standard negative-value style, and the
    tooltip explains what an abnormal value means. Returns None when there is no line."""
    if not isinstance(data, dict):
        return None
    delta = data.get("delta")
    if delta is None:
        return None
    try:
        weight_delta = float(delta)
    except (TypeError, ValueError):
        return None
    if round(weight_delta, 6) == 0:
        return None
    unit = str(data.get("weight_unit") or "").strip()
    text = f"{t('inv.split_delta')}: {fmt_qty(weight_delta)}{(' ' + unit) if unit else ''}"
    attrs = {"title": t("inv.split_delta_tooltip")}
    if weight_delta < 0:
        attrs["cls"] = "cell--negative"
    return Span(text, **attrs)


def _origin_detail(data: dict, with_category: bool = False, category_names: dict | None = None) -> str:
    """Child origin detail: '0 → received' for each measure the child actually got."""
    parts = [f"{t('activity.m_qty')}: 0 → {fmt_qty(data.get('qty'))}"]
    if data.get("pieces") is not None:
        parts.append(f"{t('activity.m_pcs')}: 0 → {fmt_qty(data.get('pieces'))}")
    if data.get("weight") is not None:
        parts.append(f"{t('activity.m_wt')}: 0 → {fmt_qty(data.get('weight'))}")
    if with_category and data.get("category"):
        parts.append(f"{t('activity.m_cat')}: {_category(data['category'], category_names)}")
    return ", ".join(parts)


def _doc_link(doc_id, doc_number=None) -> FT:
    """A linked doc-number chip from an item event's source_doc_id (+ optional doc_number).
    Falls back to the entity_id suffix as the label when no explicit doc_number was stored."""
    did = str(doc_id or "")
    label = str(doc_number or "") or (did[4:] if did.startswith("doc:") else did)
    url = entity_url(did)  # "doc:..." -> /docs/{id}
    return A(label, href=safe_url(url), cls="table-link") if (url and label) else Span(label or did)


# Verbs for doc-tied item events, keyed by doc_type (memo = consignment).
def _fulfil_verb(doc_type: str, reversed_: bool) -> str:
    memo = (doc_type or "") == "memo"
    if reversed_:
        return t("activity.consignment_returned") if memo else t("event.item.fulfillment_reversed")
    return t("activity.consigned") if memo else t("event.item.fulfilled")


def _lifecycle_rows_spec(e: dict, currency: str | None = None,
                         category_names: dict | None = None,
                         deleted: dict[str, dict] | None = None) -> list[tuple[FT, str, str]] | None:
    """For split/transform/merge events and doc-tied item events, return
    [(event_content, detail, anchor_suffix), ...] with linked SKUs/doc-numbers in the
    requested style. Returns None for non-lifecycle events (or legacy rows lacking the
    enriched payload) so the caller falls back to generic rendering. A parent in
    *deleted* is named "<SKU> [Deleted]"."""
    etype = str(e.get("event_type") or "")
    data = e.get("data") or {}
    if not isinstance(data, dict):
        return None

    def _parent_link() -> FT:
        pid, psku = data.get("parent_id"), str(data.get("parent_sku") or "")
        if pid in (deleted or {}):
            psku = deleted_label(deleted[pid].get("sku") or psku)
        return _item_link(pid, psku)

    # Doc-tied item events: show a linkable doc number (sold/consigned/fulfilled/reversed).
    if etype in ("item.fulfilled", "item.fulfillment_reversed"):
        doc_id = data.get("source_doc_id")
        if not doc_id:
            return None
        reversed_ = etype == "item.fulfillment_reversed"
        content = Span(f"{_fulfil_verb(data.get('doc_type'), reversed_)} ",
                       _doc_link(doc_id, data.get("doc_number")))
        qty = data.get("quantity_restored") if reversed_ else data.get("quantity_fulfilled")
        detail = t("activity.qty_val", qty=fmt_qty(qty)) if qty is not None else ""
        return [(content, detail, "")]
    if etype == "item.status.set" and data.get("source_doc_id"):
        status = str(data.get("new_status") or "")
        verb = {"sold": t("event.item.fulfilled"), "memo_out": t("activity.consigned")}.get(
            status, display_enum(status, "item_status") or t("field.status"))
        content = Span(f"{verb} ", _doc_link(data.get("source_doc_id"), data.get("doc_number")))
        return [(content, "", "")]

    if etype == "item.split":
        children = data.get("children_detail") or []
        if not children:
            return None  # legacy row → generic fallback
        psku = str(data.get("parent_sku") or "")
        specs: list[tuple[FT, str, str]] = []
        for i, c in enumerate(children):
            content = Span(
                f"{t('activity.item_split')} - {psku} → ",
                _item_link(c.get("child_id"), str(c.get("child_sku") or ""), c.get("origin_event_id")),
            )
            detail = [_qpw_delta(c, currency), str(data.get("reason") or "")[:80]]
            specs.append((content, " - ".join(filter(None, detail)), f"-{i}"))
        delta_line = _delta_detail(data)
        if delta_line is not None:
            specs.append((Span(f"{t('activity.item_split')} - {psku}"), delta_line, "-delta"))
        return specs

    if etype == "item.split_from":
        content = Span(f"{t('event.item.split_from')} ", _parent_link())
        return [(content, _origin_detail(data), "")]

    if etype == "item.transform":
        if "parent_sku" not in data:
            return None  # legacy row (pre-enrichment) → generic fallback
        psku = str(data.get("parent_sku") or "")
        content = Span(
            f"{t('activity.item_transform')} - {psku} → ",
            _item_link(data.get("child_id"), str(data.get("child_sku") or ""), data.get("child_origin_event_id")),
        )
        detail_txt = _qpw_delta(data, currency)
        delta_line = _delta_detail(data)
        if delta_line is not None:
            detail: FT | str = Span(detail_txt, Br(), delta_line) if detail_txt else delta_line
        else:
            detail = detail_txt
        return [(content, detail, "")]

    if etype == "item.transformed_from":
        content = Span(f"{t('event.item.transformed_from')} ", _parent_link())
        return [(content, _origin_detail(data, with_category=True, category_names=category_names), "")]

    if etype == "item.merged":
        srcs = data.get("source_entity_ids") or []
        skus = data.get("source_skus") or {}
        links: list = []
        for j, eid in enumerate(srcs):
            if j:
                links.append(", ")
            links.append(_item_link(eid, str(skus.get(eid, eid))))
        content = Span(f"{t('activity.merged_from')} ", *links) if links else Span(t("event.item.merged"))
        rq = data.get("resulting_qty")
        detail = t("activity.qty_val", qty=fmt_qty(rq)) if rq is not None else ""
        return [(content, detail, "")]

    if etype == "item.source_deactivated":
        tgt = data.get("merged_into") or ""
        tsku = str(data.get("merged_into_sku") or tgt)
        content = Span(f"{t('activity.merged_into')} ", _item_link(tgt, tsku))
        oq = data.get("original_qty")
        detail = t("activity.qty_was", qty=fmt_qty(oq)) if oq is not None else ""
        return [(content, detail, "")]

    return None


def _shown_data(e: dict) -> dict:
    """An entry's data as people read it: locations by name (``location_names``;
    the id of a location that no longer exists stays), and the status a status change replaced
    (``old_status``), both given by the ledger read beside the entry."""
    data = e.get("data")
    if not isinstance(data, dict):
        return {}
    data = map_location_ids(data, lambda i: e["location_names"].get(i, i)) if e.get("location_names") else data
    return {**data, "old_status": e["old_status"]} if e.get("old_status") else data


def _entry_specs(e: dict, currency: str | None, category_names: dict | None,
                 deleted: dict[str, dict] | None, docs_on: bool) -> list[tuple]:
    """[(event content, detail, row id suffix), ...] for one ledger entry: at least one, as the
    ledger read already left out what is not shown (shown_in_history)."""
    raw_type = str(e.get("event_type") or "")
    # Rich lifecycle rendering (split/transform/merge): linked SKUs + qty/pcs/wt deltas.
    spec = _lifecycle_rows_spec(e, currency, category_names, deleted)
    if spec is not None:
        return spec
    content = _event_content(e)
    data = _shown_data(e)
    # File events (any entity): filename linked to the file (name only once deleted).
    if _is_file_event(raw_type):
        return [(content, _file_event_detail(e, data, raw_type), "")]
    detail = detail_from_entry(data, raw_type, currency, category_names, docs_on=docs_on)
    return [(content, detail, "")]


def _event_content(e: dict) -> FT | str:
    display_text, url = _event_display(e)
    return A(display_text, href=safe_url(url), cls="table-link") if url else display_text


def activity_table(ledger: list[dict], *, title: str | None = None,
                   section_cls: str = "section", icon: str = "",
                   empty_msg: str | None = None,
                   max_display: int | None = None,
                   history_url: str | None = None,
                   currency: str | None = None,
                   category_names: dict | None = None,
                   deleted: dict[str, dict] | None = None,
                   docs_on: bool = False) -> FT:
    """Unified DRY activity table used by all detail pages and dashboard.

    Columns: Event (linked to entity) | When (timestamp) | User | Details

    currency: ISO code used to format money amounts in the Details column.
    category_names: ``category_labels`` of the company's category names (see detail_from_entry).
    deleted: deleted items by id; a split or transform parent among them is marked "[Deleted]".
    docs_on: as in detail_from_entry.

    title/empty_msg default to None so their text resolves in the request language
    at render time; a caller may still pass an explicit string to override.
    """
    if title is None:
        title = t("activity.recent_activity")
    if empty_msg is None:
        empty_msg = t("activity.empty")

    if not ledger:
        header_parts: list = []
        if icon:
            header_parts.append(Span(icon, cls="section-icon"))
        header_parts.append(H3(title, cls="section-title"))
        return Div(
            Div(*header_parts, cls="section-header") if icon else H3(title, cls="section-title"),
            P(empty_msg, cls="empty-state-msg"),
            cls=section_cls,
        )

    def _assemble(e: dict, content, detail: str, suffix: str) -> FT:
        when_cell = Td(format_timestamp(str(e.get("ts") or "")) or EMPTY)
        user_cell = Td(actor_label(e))
        detail_cell = Td(detail or EMPTY, cls="activity-detail-cell")
        rid = e.get("id")
        attrs = {"id": f"evt-{rid}{suffix}"} if rid is not None else {}
        return Tr(Td(content), when_cell, user_cell, detail_cell, **attrs)

    def _rows(e: dict) -> list[FT]:
        return [_assemble(e, content, detail, suffix) for content, detail, suffix in
                _entry_specs(e, currency, category_names, deleted, docs_on)]

    # Filter first, then slice — so max_display counts meaningful rows only
    all_rows: list[FT] = []
    for e in ledger:
        all_rows.extend(_rows(e))
    display_rows = all_rows[:max_display] if max_display else all_rows
    threshold = max_display or len(all_rows)

    header_parts = []
    if icon:
        header_parts.append(Span(icon, cls="section-icon"))
    header_parts.append(H3(title, cls="section-title"))

    footer_text = t("activity.showing_last", n=len(display_rows))
    if len(all_rows) < threshold:
        footer = ""
    elif history_url:
        footer = P(
            footer_text + " - ", A(t("activity.see_all"), href=safe_url(history_url), cls="table-link"),
            cls="table-footer-note",
        )
    else:
        footer = P(footer_text, cls="table-footer-note")

    table = Table(
        Thead(Tr(
            Th(t("th.event"), cls="col-event"),
            Th(t("th.when"), cls="col-when"),
            Th(t("th.user"), cls="col-user"),
            Th(t("th.details"), cls="col-details"),
        )),
        Tbody(*display_rows),
        cls="data-table activity-table",
    )

    return Div(
        Div(*header_parts, cls="section-header") if icon else H3(title, cls="section-title"),
        Div(table, cls="table-scroll-wrap"),
        footer,
        cls=section_cls,
    )


# ── History: one row per field change ──────────────────────────────────────

# Query parameters the History filters keep in the URL.
HISTORY_FILTERS = ("hist_event", "hist_field", "hist_who")


def _blank(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip()) or v == [] or v == {}


def _history_value(key: str, value, currency: str | None, category_names: dict | None) -> str:
    """A changed value as stored, formatted by its field type; an empty one reads "--". A list
    of plain values reads as the values; any other list or object, as what it holds."""
    if _blank(value):
        return EMPTY
    if isinstance(value, list) and not any(isinstance(v, (list, dict)) for v in value):
        return ", ".join(str(v) for v in value)
    if isinstance(value, (list, dict)):
        label_key = f"activity.change.{key}"
        return t(label_key) if label_key in _COMPLEX_CHANGE_KEYS else t("activity.generic_updated", field=_field_name(key))
    return _fmt_field_value(key, value, currency, category_names)


_COMPLEX_CHANGE_KEYS = frozenset(f"activity.change.{k}" for k in (
    "line_items", "received_items", "fulfilled_items", "taxes", "addresses", "payments", "tc_items", "attributes"))


def line_identities(lines) -> list[tuple[str, int, dict]]:
    """(identity, position, line) for each line of a stored ``line_items`` value: its line id,
    or for a line without one (or repeating another's) its position, so two lines never share
    an identity. Entries that are not lines are left out."""
    out, seen = [], set()
    for pos, li in enumerate(lines if isinstance(lines, list) else []):
        if not isinstance(li, dict):
            continue
        lid = str(li.get("line_id") or "")
        key = f"id:{lid}" if lid and f"id:{lid}" not in seen else f"pos:{pos}"
        seen.add(key)
        out.append((key, pos, li))
    return out


# Line fields read under the line table's own column headers; any other reads by _field_name.
_LINE_FIELD_LABELS = {"quantity": "th.qty", "unit_price": "th.unit_price", "price": "th.price",
                      "discount_pct": "th.disc", "tax_rate": "th.tax", "taxes": "th.tax",
                      "line_total": "th.total", "account": "th.account", "description": "th.description",
                      "name": "th.name", "sku": "th.sku", "unit": "th.unit", "weight": "th.weight"}
_LINE_PERCENT_FIELDS = frozenset({"discount_pct", "tax_rate"})
_LINE_TAX_FIELDS = frozenset({"tax_rate", "taxes"})
# A line's item id fields, left out when the line's name or SKU changed with them.
_LINE_ID_FIELDS = frozenset({"entity_id", "item_id"})
# Line fields that hold a record's id: a change is named, never shown by the raw id.
_LINE_NAMED_FIELDS = {"fund_id": "th.fund", "entity_id": "field.label.lot", "item_id": "field.label.lot"}


def _line_field_value(key: str, value, currency: str | None) -> str:
    if _blank(value):
        return EMPTY
    if key in _LINE_PERCENT_FIELDS and not isinstance(value, (list, dict, bool)):
        return f"{fmt_qty(value)}%"
    if key == "taxes" and isinstance(value, list) and all(isinstance(x, dict) for x in value):
        return ", ".join(f"{tax_text(x)} {fmt_qty(x.get('rate') or 0)}%" for x in value)
    if key in QTY_FIELD_KEYS and not isinstance(value, (list, dict)):
        return fmt_qty(value)
    return _history_value(key, value, currency, None)


def _line_value(li: dict, currency: str | None) -> str:
    """A whole line, added or removed, as the History shows it: quantity, unit price and tax rate."""
    parts = []
    if li.get("quantity") is not None:
        unit = str(li.get("unit") or li.get("sell_by") or "").strip()
        parts.append(f"{fmt_qty(li.get('quantity'))}{' ' + unit if unit and unit != 'piece' else ''}")
    price = li.get("unit_price") if li.get("unit_price") is not None else li.get("price")
    if price is not None:
        parts.append(f"@ {fmt_price(price, 'unit_price', currency)}")
    if li.get("tax_rate") not in (None, ""):
        parts.append(f"({fmt_qty(li.get('tax_rate'))}%)")
    return " ".join(parts) or EMPTY


class LineChange(NamedTuple):
    """One line's change: ``kind`` is added, removed or changed; ``pos`` its position (in the new
    lines, or the old for a removed one); ``fields`` the stored fields a changed line changed."""
    kind: str
    pos: int
    old: dict | None
    new: dict | None
    fields: tuple[str, ...] = ()


class LineDiff(NamedTuple):
    """What an edit did to a ``line_items`` value: each line's change, whether the kept lines
    moved, and whether either side holds something that is not a line (shown only as a whole)."""
    changes: list[LineChange]
    reordered: bool
    unreadable: bool


def line_diff(old, new) -> LineDiff:
    """Compare two stored ``line_items`` values line by line (by line_identities), every stored
    field of a kept line, its line id and the id of the lot a transfer moved aside. A line's item id is left out when its name, SKU
    or barcode changed with it, as that says it, and only one of its two item ids is ever named."""
    old, new = (v if isinstance(v, list) else [] for v in (old, new))
    if any(not isinstance(li, dict) for li in [*old, *new]):
        return LineDiff([], False, old != new)
    old_by = {key: (pos, li) for key, pos, li in line_identities(old)}
    new_by = {key: (pos, li) for key, pos, li in line_identities(new)}
    changes = []
    for key, (pos, n) in new_by.items():
        if key not in old_by:
            changes.append(LineChange("added", pos, None, n))
            continue
        o = old_by[key][1]
        renamed = any(o.get(f) != n.get(f) for f in LINE_NAME_FIELDS)
        fields = tuple(f for f in dict.fromkeys([*o, *n])
                       if f not in ("line_id", "moved_entity_id") and not (renamed and f in _LINE_ID_FIELDS)
                       and not (f == "item_id" and o.get("entity_id") != n.get("entity_id"))
                       and o.get(f) != n.get(f) and not (_blank(o.get(f)) and _blank(n.get(f))))
        if fields:
            changes.append(LineChange("changed", pos, o, n, fields))
    changes += [LineChange("removed", pos, o, None) for key, (pos, o) in old_by.items() if key not in new_by]
    reordered = [k for k in old_by if k in new_by] != [k for k in new_by if k in old_by]
    return LineDiff(changes, reordered, False)


def line_field_label(field: str) -> str:
    """A line field's name, under the line table's own column header where it has one."""
    key = _LINE_FIELD_LABELS.get(field) or _LINE_NAMED_FIELDS.get(field)
    return t(key) if key else _field_name(field)


def _line_changes(old, new, currency: str | None) -> list[tuple[str, str, str, str]]:
    """(key, field, old, new) for each line added or removed and each field of a kept line that
    changed; one summary row when the kept lines moved, and one when the value holds something
    that is not a line."""
    diff = line_diff(old, new)
    out = []
    for c in diff.changes:
        li = c.new or c.old
        label = f"{t('th.item')} {c.pos + 1}: {li.get('name') or li.get('sku') or EMPTY}"
        if c.kind == "added":
            out.append(("line_items", label, EMPTY, _line_value(c.new, currency)))
        elif c.kind == "removed":
            out.append(("line_items", label, _line_value(c.old, currency), EMPTY))
        else:
            out += [("line_items", f"{label} · {line_field_label(f)}", EMPTY, EMPTY) if f in _LINE_NAMED_FIELDS else
                    ("line_items", f"{label} · {line_field_label(f)}", _line_field_value(f, c.old.get(f), currency),
                     _line_field_value(f, c.new.get(f), currency)) for f in c.fields]
    if diff.reordered:
        out.append(("line_items", t("activity.lines_reordered"), EMPTY, EMPTY))
    if diff.unreadable:
        out.append(("line_items", t("activity.change.line_items"), EMPTY, EMPTY))
    return out


def field_changes(data: dict, event_type: str, currency: str | None = None,
                  category_names: dict | None = None) -> list[tuple[str, str, str, str]]:
    """(field key, field label, old value, new value) for every field an event changed, in the order stored.
    System fields, totals recomputed from the lines and raw ids beside their names are left out,
    as in the one-line summary; cost amounts the reader may not see never arrive (the API strips
    them). Empty when the event changed no field."""
    changed = data.get("fields_changed") if isinstance(data, dict) else None
    if not isinstance(changed, dict):
        change = _event_change(data, event_type, currency) if isinstance(data, dict) else None
        return [(*change[:2], change[2] or EMPTY, change[3])] if change and change[3] else []
    show_totals = event_type in _TOTAL_EVENT_TYPES
    fields = {k: v for k, v in changed.items()
              if k not in _SYSTEM_FIELDS and (show_totals or k not in _DERIVED_DOC_FIELDS)
              and k not in {"attachments", "preview_image_id"}}
    for id_field, companion in _ID_FIELD_COMPANIONS.items():
        if id_field in fields and companion in fields:
            del fields[id_field]
    rows: list[tuple[str, str, str, str]] = []
    for key, change in fields.items():
        if key in _FIELD_DESCRIBERS:
            # A module's own field reads as that module names it (register_fields).
            if isinstance(change, dict) and "old" in change and change.get("old") == change.get("new") \
                    and not change.get("drop"):
                continue
            if text := _FIELD_DESCRIBERS[key](change if isinstance(change, dict) else {"new": change}):
                label, sep, rest = text.partition(": ")
                before, arrow, after = rest.partition(" → ")
                rows.append((key, label, before, after) if sep and arrow else (key, text, EMPTY, EMPTY))
            continue
        old, new = _change_old_new(change)
        if key == "line_items" and (isinstance(new, list) or isinstance(old, list)):
            rows.extend(_line_changes(old if isinstance(old, list) else [], new if isinstance(new, list) else [], currency))
            continue
        if (_blank(old) and _blank(new)) or old == new:
            continue
        if key == "status":
            domain = "item_status" if event_type.startswith("item.") else "doc_status"
            rows.append((key, _field_name(key), *(display_enum(v, domain) or EMPTY for v in (old, new))))
            continue
        rows.append((key, _field_name(key), _history_value(key, old, currency, category_names),
                     _history_value(key, new, currency, category_names)))
    return rows


def history_rows(ledger: list[dict], *, currency: str | None = None,
                 category_names: dict | None = None, deleted: dict[str, dict] | None = None,
                 docs_on: bool = False) -> list[dict]:
    """The History's rows: one per field an event changed, or one for an event that changed no
    field (created, finalized, voided ...), whose detail, if any, reads as its new value."""
    out: list[dict] = []
    for e in ledger:
        specs = _entry_specs(e, currency, category_names, deleted, docs_on)
        base = {"id": e.get("id"), "when": format_timestamp(str(e.get("ts") or "")) or EMPTY,
                "who": actor_label(e), "event": event_label(str(e.get("event_type") or ""), e.get("metadata"))}
        event_type = str(e.get("event_type") or "")
        lifecycle = _lifecycle_rows_spec(e, currency, category_names, deleted) is not None
        if not lifecycle:
            # The page is this record's own, so an event does not name it again.
            specs = [(_event_name(e), *rest) for _, *rest in specs]
        # A status a document set names the document as its event, and the change as its field.
        changes = (field_changes(_shown_data(e), event_type, currency, category_names)
                   if not lifecycle or event_type == "item.status.set" else [])
        if changes:
            content = specs[0][0]
            if event_type in _QUANTITY_EVENTS and (reason := _reason(_shown_data(e))):
                # The New column holds the quantity alone, so the reason follows the event.
                content = " - ".join([content, *reason])
            for n, (key, field, old, new) in enumerate(changes):
                out.append({**base, "content": content, "field_key": key, "field": field, "old": old, "new": new,
                            "suffix": f"-f{n}" if n else "", "first": n == 0})
            continue
        for content, detail, suffix in specs:
            out.append({**base, "content": content, "field_key": "", "field": EMPTY, "old": EMPTY,
                        "new": detail or EMPTY, "suffix": suffix, "first": True})
    return out


def history_query(filters: dict | None) -> dict:
    """The ledger filters a History's URL filters ask for. An Event or Field choice may stand for
    several keys that read the same (joined by commas); a Who choice is one maker."""
    filters = filters or {}
    query = {param: [k for k in filters[name].split(",") if k]
             for name, param in (("hist_event", "event_type"), ("hist_field", "field")) if filters.get(name)}
    return {**query, **({"who": [filters["hist_who"]]} if filters.get("hist_who") else {})}


def history_cursor(params) -> dict:
    """The page a History URL asks for: ``{"before": id}``, ``{"after": id}``, or ``{}`` for the
    newest (a value that is not a whole number reads as the newest)."""
    for name in ("before", "after"):
        value = str(params.get(name) or "")
        if value.isdigit():
            return {name: int(value)}
    return {}


def filter_history(rows: list[dict], filters: dict | None) -> list[dict]:
    """A page's rows narrowed to the fields the Field filter names: the ledger already chose
    the events by every filter, and an event may have changed other fields beside it."""
    fields = set(history_query(filters).get("field") or ())
    if not fields:
        return rows
    matched = {r["id"] for r in rows if r["field_key"] in fields}
    # An event whose change to the field reads as nothing keeps its first row, so the page
    # shows every event the ledger counted.
    return [r for r in rows if r["field_key"] in fields or (r["first"] and r["id"] not in matched)]


_NEVER_SHOWN_FIELDS = _SYSTEM_FIELDS | {"attachments", "preview_image_id"}


def history_choices(facets: dict) -> dict[str, list[tuple[str, str]]]:
    """The Event, Field and Who choices over a record's whole history (the ledger's facets), each
    (value, label). Keys that read the same share one choice; an id field reads as its name."""
    def grouped(keys, label) -> list[tuple[str, str]]:
        groups: dict[str, list[str]] = {}
        for k in keys:
            groups.setdefault(label(k), []).append(k)
        return sorted(((",".join(ks), lbl) for lbl, ks in groups.items()), key=lambda c: c[1].lower())

    fields = [k for k in facets.get("fields") or () if k not in _NEVER_SHOWN_FIELDS
              and (k not in _MODULE_FIELD_LABELS or _MODULE_FIELD_LABELS[k])]
    who = [(m["actor_key"], actor_label(m)) for m in facets.get("actors") or ()]
    return {
        "hist_event": grouped(facets.get("event_types") or (), event_label),
        "hist_field": grouped(fields, lambda k: _field_name(_ID_FIELD_COMPANIONS.get(k, k))),
        "hist_who": sorted(((k, lbl) for k, lbl in who if k and lbl != EMPTY), key=lambda c: c[1].lower()),
    }


def _history_filters(choices: dict, filters: dict, filter_url: str, target: str | None) -> FT:
    """Event, Field and Who boxes, searchable since a record's history can name any number of
    each; picking one reloads the History with the choice in the URL. Only a pick (the box's
    hidden value) reloads, never the typed search text."""
    def select(name: str, label_key: str) -> FT:
        return Label(
            Span(t(label_key), cls="form-label"),
            searchable_select(name, [("", t("activity.filter_any")), *choices.get(name, ())],
                              value=filters.get(name) or "", aria_label=t(label_key),
                              cls_extra="form-input--sm"),
            cls="history-filter")
    htmx = {"hx_get": filter_url, "hx_target": target, "hx_swap": "outerHTML",
            "hx_trigger": "change[target.type === 'hidden']"} if target else {}
    return Form(
        select("hist_event", "th.event"),
        select("hist_field", "activity.th_field"),
        select("hist_who", "documents.th_who"),
        method="get", action=safe_url(filter_url), cls="history-filters",
        **({"onchange": "event.target.type === 'hidden' && this.submit()"} if not target else {}), **htmx)


def history_table(ledger: list[dict], *, title: str | None = None, section_cls: str = "doc-section",
                  rows: list[dict] | None = None, choices: dict | None = None,
                  filters: dict | None = None,
                  filter_url: str | None = None, filter_target: str | None = None,
                  max_display: int | None = None, history_url: str | None = None,
                  footer: FT | str = "", empty_msg: str | None = None, section_id: str | None = None,
                  currency: str | None = None,
                  category_names: dict | None = None, deleted: dict[str, dict] | None = None,
                  docs_on: bool = False, show_header: bool = True) -> FT:
    """The History card every record shows: Date, Who, Event, Field, Old value, New value.

    ``rows`` (from ``history_rows``, one page already filtered) may be passed instead of
    ``ledger``. With ``filter_url`` and ``choices`` (from ``history_choices``) the card offers Event,
    Field and Who filters kept in the URL (``filter_target`` set: the card reloads in place; else
    the page reloads)."""
    filters = {k: v for k, v in (filters or {}).items() if k in HISTORY_FILTERS and v}
    shown = rows if rows is not None else history_rows(
        ledger, currency=currency,
        category_names=category_names, deleted=deleted, docs_on=docs_on)
    visible = shown[:max_display] if max_display else shown
    header = section_header(title or t("documents.history"), icon_name="history") if show_header else ""
    controls = _history_filters(choices, filters, filter_url, filter_target) \
        if filter_url and choices is not None and (any(choices.values()) or filters) else ""

    def tr(r: dict) -> FT:
        attrs = {"id": f"evt-{r['id']}{r['suffix']}"} if r.get("id") is not None else {}
        return Tr(Td(r["when"], cls="col-when"), Td(r["who"], cls="col-user"), Td(r["content"], cls="col-event"),
                  Td(r["field"], cls="col-field"), Td(r["old"], cls="col-old"), Td(r["new"], cls="col-new"),
                  cls="" if r.get("first", True) else "history-row--cont", **attrs)

    if visible:
        body = Div(Table(
            Thead(Tr(Th(t("th.date")), Th(t("documents.th_who")), Th(t("th.event")),
                     Th(t("activity.th_field")), Th(t("activity.th_old_value")), Th(t("activity.th_new_value")))),
            Tbody(*[tr(r) for r in visible]),
            cls="data-table history-table"), cls="table-scroll-wrap")
    else:
        body = P(t("activity.history_no_match") if filters else (empty_msg or t("documents.no_activity_recorded")),
                 cls="empty-state-msg")
    note = ""
    if max_display and len(shown) > max_display:
        text = t("activity.showing_last", n=len(visible))
        note = P(text + " - ", A(t("activity.see_all"), href=safe_url(history_url), cls="table-link"), cls="table-footer-note") \
            if history_url else P(text, cls="table-footer-note")
    return Div(header, controls, body, note, footer, cls=section_cls, **({"id": section_id} if section_id else {}))


def _icon(name: str):
    from ui.components.icons import icon
    return icon(name)
