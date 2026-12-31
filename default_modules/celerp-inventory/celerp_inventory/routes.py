# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import json
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from typing import Any

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.agent_markers import agent_excluded
from celerp.db import among, get_session
from celerp.events.engine import HeldLotCarve, emit_event, find_event_by_idempotency
from celerp.events.schemas import reject_comma_sku
from celerp.importers.tabular import HEADER_SEARCH_LINES, MAX_CELLS, MAX_ROWS
from celerp.inventory_codes import (
    PHYSICAL_CODE_RESOLVE_EXCLUDED_STATUSES,
    normalize_rfid_epc,
    validate_barcode,
    validate_gtin,
    validate_rfid_epc,
)
from celerp.models.projections import Projection
from .services import (
    LEFT_THE_BOOKS,
    RESTORE_ONLY,
    HIDDEN_STATUSES,
    exported_cost_text,
    shown_cost,
    goods_cost_empty,
    goods_cost_known,
    IDENTIFIER_TIERS,
    VALID_INVENTORY_TYPES,
    inventory_type_refused,
    BatchImportRequest,
    BatchImportResult,
    adjust_item_quantity,
    receiving_document,
    ImportPlan,
    ImportRejected,
    allocate_internal_codes,
    apply_source_semantics,
    build_item_import_spec,
    commit_import_batch,
    company_category_keys,
    import_items,
    import_progress,
    import_stops,
    lot_fields,
    import_preview_hash,
    amounts_to_write,
    check_amount,
    resolve_item_amounts,
    is_item_field_key,
    item_price_mutex_groups,
    normalize_sku,
    build_import_plan,
    replaced_price,
    source_header_semantics,
)
from celerp.accounting_roles import (
    INCOME_ACCOUNT_FIELD, LOT_ACCOUNT_FIELD, ON_BOOKS_FIELD, RECOGNIZE_FIELD, Refused, catalog_refusal, refusal)
from celerp.services.journal_accounts import require_income_account
from celerp.services.company_lock import end_before_waiting, lock_company, lock_projections
from celerp.services.item_erasure import depended_on, erase_items, holding_files, referrers, release_from_imports
from celerp.services.lot_origin import (
    DELETED, RECORDED, RETIRED, book_resulting_value, booked_value, ever_became_stock, in_stock, is_authoring_event, is_draft, is_stock_type,
    recorded_value, refuse_draft,
)
from celerp.services.physical_codes import code_in_use, lock_item_code_namespace
from celerp.services.auth import AuthContext, get_auth_context, get_current_company_id, get_current_user, get_current_role, ROLE_LEVELS
from celerp.services.peer_import import peer_batch
from celerp.services.business_time import business_date_at
from celerp.services.cost_visibility import (COST_DERIVED_ITEM_KEYS, COST_ITEM_KEYS, apply_field_visibility,
                                             restricted_field_keys)
from celerp.services.csv_export import csv_stream, resolve_export_cols
from celerp.services.demo import demo_item_ids
from celerp.services.goods_cost import GOODS_COST_KEYS, GOODS_COST_UNKNOWN, lot_label, negative_cost_error
from celerp.services.field_schema import AMOUNT_EDIT_GATED_KEYS, AMOUNT_ITEM_KEYS, DEFAULT_ITEM_SCHEMA, NUMERIC_SCHEMA_TYPES, reject_system_item_fields
from celerp.services.permissions import (
    assert_role_permission,
    get_current_company_settings,
    locked_authority,
    missing_permission,
    reject_price_change,
    require_permission,
    role_has_permission,
)
from celerp.services.pricing import (
    derived_price_keys,
    get_price_config,
    inject_derived_prices,
    is_cost_list_name,
    is_cost_price_type,
    is_derived,
    is_price_item_key,
    price_key,
    price_keys_in,
    stored_price,
)
from ui.components.table import display_unit
from ui.i18n import category_label, field_label, item_status_label, price_list_label, t
from celerp.services.units import validate_quantity, build_unit_map, get_company_units, read_company_units, is_weight_unit, is_pieces_unit, item_net_weight, net_weight_refusal, shown_net_weight, settings_units, LANDED_COST_KINDS
from celerp.services.vertical_presets import category_item_defaults
from celerp.services.line_measures import check_sell_qty_fits_unit, sell_qty_misfit, splitting_allowed, validate_default_sell_qty
from celerp.services.money import money_net, money_text, money_total, round_basis, round_money, round_rate, to_decimal, to_float, to_stored_float
from celerp.schemas.numbers import FiniteFloat, WholeCount
from celerp_inventory.projections import (_is_image_mime, apply_item_event, is_core_item_key, is_item_available,
                                          thumbnail_file_id, writable_off)

router = APIRouter(dependencies=[Depends(get_current_user)])

# What an item read returns depends on more than its route's permission: costs on
# view_inventory_costs (a draft's on edit_inventory too), linked documents on
# view_documents, and each field on the role's field visibility. The agent replays a
# kept read only while all of that still holds (celerp.ai.service).
_ITEM_READ_AGENT = {
    "x-celerp-agent": True,
    "x-celerp-agent-result-permissions": ["edit_inventory", "view_documents", "view_inventory_costs"],
    "x-celerp-agent-field-visibility": True,
}
# An import's preview and commit price, count, cost and file new locations by these.
_IMPORT_PERMISSIONS = ["edit_inventory_amounts", "manage_company_settings", "set_inventory_prices", "view_inventory_costs"]


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

# Company units config lives in celerp.services.units (shared with labels + CSV export).
_get_company_units = get_company_units


def _to_int_pieces(pieces) -> int:
    """A pieces value as an int, tolerating float strings like '25.0'. Text is read by money's one
    reader, so "12_50" or "1e3" is refused naming the field, never read as another count; a count
    that is not whole (2.5) is refused, never rounded or cut to another count."""
    from celerp.schemas.numbers import _as_typed
    try:
        number = to_float(_as_typed(pieces))
        whole = int(number)
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "inventory.err_price_not_number", field=_field_name("pieces"))) from None
    if whole != number:
        raise HTTPException(status_code=422, detail=catalog_refusal("inventory.split_pieces_not_whole"))
    return whole


def _read_pieces(state: dict) -> float | None:
    """Read pieces from item state, checking top-level then attributes (single source of truth)."""
    raw = state.get("pieces")
    if raw is None:
        raw = (state.get("attributes") or {}).get("pieces")
    return to_float(raw) if raw not in (None, "") else None


def _has_attr(state: dict, key: str) -> bool:
    """True if `key` is present as an attribute in EITHER storage location (top-level or attributes).

    Category attributes can live top-level (a field edit / POST /items keeps them there — only
    `pieces`/cost are normalized into `attributes`) or nested under `attributes` (create payload /
    import). Consumers must treat both as the same attribute."""
    return key in state or key in (state.get("attributes") or {})


def _read_attr(state: dict, key: str):
    """Read an attribute from top-level OR attributes (single source of truth for reads).

    Top-level wins when present (that is where a field edit stores it); otherwise fall back to the
    nested `attributes` dict."""
    if key in state:
        return state[key]
    return (state.get("attributes") or {}).get(key)


def _num_pieces(raw) -> Decimal | None:
    """Coerce a stored `pieces` value (int / float / numeric str) to a Decimal.

    Treats None / "" (and anything non-numeric) as *unset* → None. Different write paths
    persist pieces as int, float, or string; coercing here lets the merge compare and sum
    them uniformly (the rest of the system already coerces via float()/int(float())).
    """
    if raw is None or raw == "":
        return None
    try:
        return to_decimal(raw)
    except (InvalidOperation, ValueError, TypeError):
        return None


def _read_float(state: dict, key: str) -> float | None:
    """Safely read a numeric field from item state; treats None and '' as absent."""
    raw = state.get(key)
    return to_float(raw) if raw not in (None, "") else None


def _parent_net_weight(state: dict, unit_map: dict[str, dict]) -> float | None:
    """The net weight a split or transform of ``state`` starts from (the split preview
    too): item_net_weight's, so a lot sold by a weight unit starts from its quantity."""
    return _read_float({"weight": item_net_weight(state, unit_map)[0]}, "weight")


def _parse_uuid(value: str | None) -> uuid.UUID | None:
    """Safely parse a UUID string; returns None on empty or malformed input."""
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError):
        return None


# Companion keys whose visibility follows a schema field they mirror, so field-level
# visibility strips them with their source. qty_each is derived from quantity and
# pieces (a role denied either source cannot recover it from the ratio); location_id
# is a non-schema mirror of location_name (a denied role must not recover the location
# through the id it would resolve via /companies/me/locations); the image ids follow the
# image field (thumbnail), so a role denied the image is not handed a way to fetch it. The rule lives here
# (one place) and is applied by apply_item_visibility at every item read; the
# visibility service itself holds no inventory field names.
DERIVED_FIELD_DEPS: dict[str, tuple[str, ...]] = {
    "qty_each": ("quantity", "pieces"),
    "location_id": ("location_name",),
    "thumbnail_file_id": ("thumbnail",),
    "preview_image_id": ("thumbnail",),
}


def apply_item_visibility(
    items: list[dict], role: str, field_schema: list[dict], can_see_costs: bool,
    can_author_drafts: bool = False,
) -> list[dict]:
    """Strip what the caller may not see from flattened item dicts.

    Field visibility with the companion keys above, plus the image entries of the file
    lists: a role denied the image field gets the item's other files but none of its
    images, so no image id or URL reaches it through ``files`` or ``attachments``.
    """
    out = apply_field_visibility(
        items, role, field_schema, can_see_costs,
        can_author_drafts=can_author_drafts, derived_field_deps=DERIVED_FIELD_DEPS,
    )
    if "thumbnail" not in restricted_field_keys(role, field_schema):
        return out
    return [
        {**item, **{
            key: [f for f in item[key] if not _is_image_file(f)]
            for key in ("files", "attachments") if isinstance(item.get(key), list)
        }}
        for item in out
    ]


def _is_image_file(entry) -> bool:
    return isinstance(entry, dict) and (
        _is_image_mime(str(entry.get("mime") or "")) or entry.get("type") == "image"
    )


def flatten_item(state: dict, entity_id: str, location_id: str | None = None, location_name: str | None = None, created_at: object | None = None, updated_at: object | None = None, price_config: tuple[list[dict], str, str] | None = None, unit_map: dict[str, dict] | None = None) -> dict:
    """Flatten attributes dict to top-level so schema-driven UI sees all fields.

    When ``price_config`` (``(price_lists, base_price_list, currency)`` from
    ``get_price_config``) is given, derived price lists are computed onto the result after
    the cost roll-up, so a Cost base prices from the same unit cost every other consumer sees.
    """
    flat = dict(state)
    flat.pop("_catalog_sku_aliases", None)
    flat["id"] = entity_id
    flat["thumbnail_file_id"] = thumbnail_file_id(state)
    attrs = flat.pop("attributes", None) or {}
    for k, v in attrs.items():
        if k not in flat:
            flat[k] = v
    if location_id:
        flat["location_id"] = location_id
    if location_name:
        flat["location_name"] = location_name
    # created_at is authoritative from Projection column (set on INSERT by engine, never forgeable).
    if created_at is not None:
        flat["created_at"] = created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at)
    if updated_at is not None:
        flat["updated_at"] = updated_at.isoformat() if hasattr(updated_at, "isoformat") else str(updated_at)
    qty = float(flat.get("quantity") or 0)
    # Per-piece measure. For a piece-denominated lot the quantity IS the piece count
    # (celerp syncs pieces to quantity for pieces units), so each piece is 1; the
    # value is 0 for an empty lot (guarded, no divide-by-zero). For a weight/carat lot
    # the per-piece measure is quantity spread over the stones (a 6 ct box of 4 is 1.5
    # ct each); a 1-piece or pieces-missing lot falls back to the full quantity. unit_map
    # is only supplied by the callers that surface qty_each and the net weight to the client.
    if unit_map is not None and is_pieces_unit(flat.get("sell_by"), unit_map):
        flat["qty_each"] = 1 if qty else 0
    else:
        pieces = _read_pieces(flat) or 0
        flat["qty_each"] = round(qty / pieces, 10) if pieces > 1 else qty
    total, unit = shown_cost(flat)
    if total is not None:
        flat["cost_total"] = total
    if unit is None:
        flat.pop("cost_price", None)
    else:
        flat["cost_price"] = unit
    # The net weight every reader shows (units.shown_net_weight): sold by a weight unit, it is the
    # quantity in that unit, whatever an older release left in the stored weight fields, unless
    # the item keeps a weight in another weight unit.
    if unit_map is not None and is_weight_unit(flat.get("sell_by"), unit_map):
        flat["weight"], flat["weight_unit"] = shown_net_weight(flat, unit_map)
    if price_config is not None:
        inject_derived_prices(flat, *price_config)
    return flat


class ItemCreate(BaseModel):
    model_config = {"extra": "allow"}  # Accept dynamic price fields (e.g. vip_price)

    sku: str | None = None
    name: str
    sell_by: str | None = None             # a company unit; omitted only when the category supplies one
    quantity: FiniteFloat = 0
    category: str | None = None
    location_id: uuid.UUID | None = None
    cost_price: FiniteFloat | None = None  # legacy alias; prefer cost_total
    cost_total: FiniteFloat | None = None
    wholesale_price: FiniteFloat | None = None
    retail_price: FiniteFloat | None = None
    description: str | None = None
    unit: str | None = None
    barcode: str | None = None             # digits only if provided
    auto_barcode: bool = False             # duplicate/clone: mint a fresh unique barcode from the shared sequence, never inherit one
    gtin: str | None = None                # product GTIN/UPC/EAN (digits, {8,12,13,14}); identifies a product, not a lot; not unique
    rfid_epc: str | None = None            # RFID/EPC physical-tag code; company-unique, normalized upper-case
    hs_code: str | None = None             # Harmonized System code for trade/customs
    tax_codes: list[str] = Field(default_factory=list)
    purchase_sku: str | None = None        # vendor's SKU / part number
    purchase_name: str | None = None       # vendor's product name
    purchase_unit: str | None = None       # unit vendor sells in (e.g. "case", "box")
    purchase_conversion_factor: FiniteFloat | None = None  # sell units per purchase unit (e.g. 24 pcs/case)
    allow_splitting: bool = True
    # Typed Any so a boolean is refused by validate_default_sell_qty, never coerced.
    default_sell_qty: Any = Field(None, description=(
        "How much one scan adds to a sale: \"full\" for everything left, or a number above 0 "
        "the item's unit allows. Unset uses the unit's default (1 for pieces, otherwise full)."),
        json_schema_extra={"anyOf": [{"type": "string", "enum": ["full"]},
                                     {"type": "number", "exclusiveMinimum": 0}, {"type": "null"}]})
    attributes: dict = Field(default_factory=dict)
    idempotency_key: str | None = None
    # stocked | component | non_stocked | service | freight; omitted means the
    # category's default, else stocked
    inventory_type: str | None = None
    # Landed-cost charge lines (inventory_type=freight): refines reporting/GL routing.
    landed_cost_kind: str | None = None      # freight | insurance | duty | import_vat
    recoverable: bool | None = None          # import_vat only: recoverable VAT does not capitalise


class ItemPatch(BaseModel):
    fields_changed: dict[str, dict] = Field(default_factory=dict)
    idempotency_key: str | None = None
    # The item version (the read's _version) a cost editor opened on; a cost change made from
    # an older version is refused under the item's lock. A guard, never part of the event.
    expected_version: int | None = None

    @model_validator(mode="after")
    def _version_guards_a_cost(self):
        """expected_version is checked on cost changes only; sent with none it is refused (422)."""
        if self.expected_version is not None and not set(self.fields_changed) & COST_ITEM_KEYS:
            raise ValueError("expected_version is checked on cost changes only")
        return self


class TransferBody(BaseModel):
    to_location_id: uuid.UUID
    idempotency_key: str | None = None


class SplitChild(BaseModel):
    sku: str | None = None    # omitted → keeps the parent SKU (resolved in split_item)
    quantity: FiniteFloat
    weight: FiniteFloat | None = None
    pieces: WholeCount | None = None   # complement for weight-unit items (independent of weight)
    barcode: str | None = None  # auto-assigned from shared sequence if omitted
    attributes: dict = Field(default_factory=dict)


class SplitBody(BaseModel):
    children: list[SplitChild]
    mother_qty: FiniteFloat | None = None    # explicit mother qty override (used when user re-weighed mother)
    mother_weight: FiniteFloat | None = None # explicit mother weight override
    idempotency_key: str | None = None


class MergeBody(BaseModel):
    source_entity_ids: list[str]
    target_sku_from: str                       # entity_id of the source whose SKU/barcode to use
    resulting_quantity: FiniteFloat | None = None    # optional override (default = sum)
    resulting_cost_total: FiniteFloat | None = None  # must equal the sources' cost; a merge never revalues
    resulting_name: str | None = None          # optional override (default = target's name)
    resulting_sku: str | None = None           # optional custom SKU (default = target's SKU); issue #190
    resolved_attributes: dict | None = None    # user picks for conflicting string attributes
    idempotency_key: str | None = None
    plan_fingerprint: str | None = None        # required to confirm: from the preview the user confirmed; refused if the items changed since


class TransformBody(BaseModel):
    child_sku: str
    child_category: str
    child_sell_by: str
    child_quantity: FiniteFloat
    child_name: str | None = None
    child_weight: FiniteFloat | None = None
    child_weight_unit: str | None = None
    child_pieces: WholeCount | None = None
    child_cost_total: FiniteFloat | None = None  # final cost override (needs set_inventory_prices); None preserves parent cost
    expected_version: int | None = None  # the parent's version the cost was typed against; refused if it moved
    idempotency_key: str | None = None


class AdjustBody(BaseModel):
    """The quantity on hand after the change, or the quantity sent back to the supplier, which is
    taken off what is on hand when the change is written."""
    new_qty: FiniteFloat | None = None
    returned_qty: FiniteFloat | None = Field(default=None, gt=0)
    reason: str | None = None
    idempotency_key: str | None = None

    @model_validator(mode="after")
    def _one_quantity(self):
        if (self.new_qty is None) == (self.returned_qty is None):
            raise ValueError("Give new_qty or returned_qty, one of the two.")
        return self


class PriceBody(BaseModel):
    price_type: str
    new_price: FiniteFloat
    idempotency_key: str | None = None


def _landed_cost_kind_refused() -> dict:
    """The refusal for a landed cost kind that is not one of LANDED_COST_KINDS."""
    return refusal("inventory.err_landed_cost_kind",
                   "Choose what this landed cost is for: freight, insurance, duty or import VAT.")


def _require_recognize_flag(value) -> None:
    """Refuse (422) a recognize-over-the-service-period flag that is not on, off or cleared."""
    if value is not None and not isinstance(value, bool):
        raise HTTPException(status_code=422, detail=catalog_refusal("recognition.err_flag_invalid"))


def status_value(value) -> str:
    """An item status as it is stored and compared: lower case, whatever case it was typed in."""
    return str(value or "").lower()


class StatusBody(BaseModel):
    new_status: str
    idempotency_key: str | None = None

    @field_validator("new_status")
    @classmethod
    def _stored(cls, value: str) -> str:
        return status_value(value)


class ReserveBody(BaseModel):
    quantity: FiniteFloat
    idempotency_key: str | None = None


# Statuses of an item that is not stock yet or any more: never valued, never low stock,
# and the only ones Delete takes.
_UNCOMMITTED_STATUSES = frozenset({"draft", DELETED})

# "Archived" tab shows all terminal/inactive statuses grouped together.
_ARCHIVED_GROUP = frozenset({"archived", "merged", "expired"})

# Every status an item can legally hold. The status write paths (single, bulk,
# patch) validate against this set; projection replay stays permissive so
# historic events are never rejected.
ITEM_STATUSES: frozenset[str] = frozenset({
    "draft", "available", "active", "reserved", "sold", "archived",
    "merged", "expired", "memo_out", "returned", "disposed", DELETED,
})

# Statuses a generic status edit cannot set: each records an outcome its own action
# books (Expire is administrative but has its own action and permission).
_ACTION_OWNED_STATUSES: dict[str, dict] = {
    "sold": refusal("inventory.err_sold_via_invoice",
                    "An item is sold by fulfilling its invoice, not a direct status edit."),
    "merged": refusal("inventory.err_merged_via_merge",
                      "An item is merged through the Merge action, not a direct status edit."),
    "expired": refusal("inventory.err_expired_via_expire",
                       "Use the Expire action to expire an item, not a direct status edit."),
    "reserved": refusal("inventory.err_reserved_via_document",
                        "An item is reserved by the sales order or invoice that holds it, not a direct status edit."),
    "memo_out": refusal("inventory.err_memo_out_via_memo",
                        "An item goes out on memo by fulfilling its memo, not a direct status edit."),
    DELETED: refusal("inventory.err_deleted_via_delete",
                     "An item is deleted through the Delete action, not a direct status edit."),
}
_GAVE_UP_ITS_STOCK = refusal(
    "inventory.err_gave_up_stock",
    "This item holds no stock on the books: it was sold, or its stock went into other items "
    "(a split, transform or merge), or its receipt or return was undone, so a status edit "
    "cannot bring it back.")
# A sold item can still be archived to tidy the catalog; it stays off the books.
_ARCHIVABLE_AFTER_SALE = frozenset({"sold", "fulfilled"})


def _kept(status: str | None) -> dict:
    """What an Archive or Expire event says: the company keeps the stock on its books."""
    return {ON_BOOKS_FIELD: True} if str(status or "").lower() in RETIRED else {}


async def lock_item(session: AsyncSession, company_id, entity_id: str) -> Projection | None:
    """The item as last committed, held until this transaction ends; None when absent.

    Every write whose legality or authority depends on the item's current status
    decides from this row and writes in the same transaction. A concurrent status
    change (Make Available, Revert to Draft, a status edit, a document reserving the
    item) has either committed and is read here, or waits for this write and is then
    judged against it.
    """
    row = (await lock_projections(session, company_id, [entity_id])).get(entity_id)
    return row if row is not None and row.entity_type == "item" else None


def _status_of(row: Projection | None) -> str:
    return str(((row.state if row else {}) or {}).get("status") or "").lower()


async def assert_status_change_allowed(
    session: AsyncSession, company_id, entity_id: str, new_status: str,
    role: str, settings: dict,
) -> None:
    """Function-level validation shared by every item-status write path (single,
    bulk, and PATCH). Unknown values are rejected with the allowed list. A status
    edit is administrative: it never records an outcome another action books
    (written off, sold, merged, expired, reserved, out on memo), it never takes an item
    out of a status a document holds (only a sold item may still be archived), and
    stock that has left the books (written
    off, sold, merged, or used up by a split or transform) comes back only through the
    action that undoes it, judged on the locked row. A draft item's amounts and costs
    are freely editable, so an item that has circulated must never quietly become one
    again: reverting a committed item to draft requires the revert_items_to_draft
    permission AND a clean history, and every rejection names its reason instead of
    hiding the control.
    """
    ns = str(new_status or "").lower()
    if ns not in ITEM_STATUSES:
        raise HTTPException(status_code=422, detail=refusal(
            "inventory.err_status_unknown",
            f"Unknown status '{new_status}'; allowed: {', '.join(sorted(ITEM_STATUSES))}",
            value=str(new_status), allowed=", ".join(sorted(ITEM_STATUSES))))
    if ns == "disposed":
        # disposed is off the books and is set atomically with a journal entry. It is reachable
        # only through the manager-gated Write off stock terminal, never a generic status edit -
        # otherwise edit_inventory alone could take stock off-books with no ledger effect.
        raise HTTPException(
            status_code=422,
            detail=catalog_refusal("inventory.err_dispose_via_write_off"),
        )
    if ns in _ACTION_OWNED_STATUSES:
        raise HTTPException(status_code=422, detail=_ACTION_OWNED_STATUSES[ns])
    # Document and List writers check their lines for draft and reserved items under the
    # same company lock, so a concurrent create either sees this change or is seen by it
    # (below: "the item is on document ...").
    row = await lock_item(session, company_id, entity_id)
    state = (row.state if row else {}) or {}
    current = _status_of(row)
    if ns != "draft":
        if ns == "archived" and current in _ARCHIVABLE_AFTER_SALE:
            return
        if current not in ("", "draft", ns) and not in_stock(state):
            raise HTTPException(status_code=422, detail=LEFT_THE_BOOKS.get(current, _GAVE_UP_ITS_STOCK))
        if ns == "available" and await _orphaned_hold(session, company_id, state):
            return
        _reject_document_held(state, ns)
        return
    if current in ("", "draft"):
        return  # creating as draft / already draft: harmless no-op
    if not role_has_permission(settings, role, "revert_items_to_draft"):
        raise missing_permission("revert_items_to_draft")
    if current != "available":
        raise HTTPException(
            status_code=409,
            detail=catalog_refusal("inventory.err_revert_not_available", status=current),
        )
    if state.get("status_doc_id"):
        holder = state.get("status_doc_number") or state.get("status_doc_id")
        raise HTTPException(
            status_code=409,
            detail=catalog_refusal("inventory.err_revert_on_document", ref=holder),
        )
    from celerp.models.ledger import LedgerEntry
    event_types = set((await session.execute(
        select(LedgerEntry.event_type).distinct().where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.entity_id == entity_id,
        )
    )).scalars().all())
    circulated = sorted(e for e in event_types if not is_authoring_event(e))
    if circulated:
        from ui.components.activity import event_label
        raise HTTPException(
            status_code=409,
            detail=catalog_refusal("inventory.err_revert_used", uses=", ".join(event_label(e) for e in circulated)),
        )
    from celerp.services.document_lines import listing_record
    doc_ref = await listing_record(session, company_id, entity_id)
    if doc_ref:
        ref_state = (doc_ref.state or {})
        ref = ref_state.get("ref_id") or ref_state.get("doc_number") or doc_ref.entity_id
        raise HTTPException(
            status_code=409,
            detail=catalog_refusal("inventory.err_revert_on_document", ref=ref),
        )


# Statuses only a document sets and only that document releases.
_DOCUMENT_HELD_STATUSES = frozenset({"reserved", "memo_out"})


async def _orphaned_hold(session: AsyncSession, company_id, state: dict) -> bool:
    """True for a reservation nothing can release any more: the record holding it is gone
    or void, or the line it was held for is no longer on that record. Only such a hold
    may be made available by a status edit. Goods out on memo or sold are never orphans:
    they are settled by returning or crediting them on their document."""
    if str(state.get("status") or "").lower() != "reserved" or not state.get("status_doc_id"):
        return False
    owner = await session.get(Projection, {"company_id": company_id, "entity_id": state["status_doc_id"]},
                              populate_existing=True)
    if owner is None or owner.entity_type not in ("doc", "list"):
        return True
    owner_state = owner.state or {}
    if owner_state.get("status") == "void":
        return True
    line_id = state.get("status_line_entity_id")
    return bool(line_id) and line_id not in {
        li.get("line_id") for li in owner_state.get("line_items") or [] if isinstance(li, dict)}


def document_held(state: dict) -> bool:
    """Whether a document holds a lot's goods: reserved or out on memo, or any status a
    document stamped. Only that document settles them (released, returned, converted or
    closed there)."""
    return bool(state.get("status_doc_id")) or str(state.get("status") or "").lower() in _DOCUMENT_HELD_STATUSES


def _reject_document_held(state: dict, status: str) -> None:
    """A status edit, Archive or Expire would take goods a document holds (document_held)
    from it behind its back, so they wait until the document lets go."""
    if not document_held(state):
        return
    holder = state.get("status_doc_number") or state.get("status_doc_id") or "that holds it"
    raise HTTPException(status_code=409, detail=refusal(
        "inventory.err_held_by_document",
        f"This item is held by document {holder}; resolve the document first (release or return the goods, "
        f"or convert the document), then its status can change to {status}.", doc=holder, lot_status=status))


async def reject_draft_status_change_via_generic_path(
    session: AsyncSession, company_id, entity_id: str, new_status: str,
) -> None:
    """Draft's only way out is Make Available, and the only way in is Revert to Draft -
    both dedicated actions, never a generic status write. Blocks every draft-origin
    transition (not just to "available" - a draft going to sold/reserved/archived/expired
    makes no more sense, since it isn't stock yet), independent of permission: a generic
    write must never touch draft in either direction. Every non-draft-origin transition
    (e.g. Restore, archived -> available) is untouched."""
    ns = str(new_status or "").lower()
    if ns == DELETED:
        raise HTTPException(status_code=422, detail=_ACTION_OWNED_STATUSES[DELETED])
    if ns == "draft":
        raise HTTPException(status_code=422, detail=refusal(
            "inventory.err_revert_via_action", "Use the item's 'Revert to Draft' action, not a direct status edit."))
    current = _status_of(await lock_item(session, company_id, entity_id))
    if current == DELETED:
        raise HTTPException(status_code=422, detail=RESTORE_ONLY)
    if current == "draft":
        raise HTTPException(status_code=422, detail=refusal(
            "inventory.err_draft_via_make_available",
            "A draft item can only become available through the 'Make Available' action, not a direct status edit."))


async def assert_make_available_allowed(session: AsyncSession, company_id, entity_id: str) -> None:
    """Already-available is a harmless no-op (mirrors the revert guard's own
    already-draft no-op), so a mixed bulk selection doesn't hard-fail."""
    current = _status_of(await lock_item(session, company_id, entity_id))
    if current in ("draft", "available"):
        return
    if current == DELETED:
        raise HTTPException(status_code=409, detail=RESTORE_ONLY)
    raise HTTPException(
        status_code=409,
        detail=t("inventory.err_make_available_not_draft", status=item_status_label(current)),
    )


async def assert_expirable(session: AsyncSession, company_id, entity_id: str) -> None:
    """Expire retires stock the company still owns, so the lot must hold stock on the
    books when its row lock is taken."""
    await assert_not_draft(session, company_id, entity_id)
    row = await lock_item(session, company_id, entity_id)
    state = (row.state if row else {}) or {}
    _reject_document_held(state, "expired")
    if row is not None and not in_stock(state):
        raise HTTPException(
            status_code=409,
            detail=t("inventory.err_expire_not_on_hand", status=state.get("status") or "unknown"),
        )


async def assert_not_draft(session: AsyncSession, company_id, entity_id: str) -> None:
    """A draft isn't stock yet, so stock-circulation operations (reserve, expire, ...)
    make no sense on it until it is committed via Make Available."""
    row = await lock_item(session, company_id, entity_id)
    refuse_draft((row.state if row else None) or {}, entity_id)


# ── Search grammar ─────────────────────────────────────────────────────────────
# The inventory (and global) search bar accepts: `,` = OR groups, `&` = AND terms,
# `lo-hi` = numeric range over quantity/weight/pieces, a bare number = numeric-exact
# OR text substring, anything else = text substring over the fields below.
# The closed allowlist of user-facing text fields the free-text search covers. It is
# every core field a user reads on an item: identity, descriptions, unit-of-measure
# codes, inventory type, and the status doc number rows are traced by. "Core" here is
# the projection's write-side storage class, NOT a synonym for "internal", so the list
# is chosen by what the user actually sees, not by that classification. Core fields
# left off are genuine bookkeeping (idempotency_key, id/lineage refs like parent_id and
# status_doc_id, internal classifications) and are deliberately unsearchable (#306);
# numeric columns match only through the explicit numeric path.
_SEARCH_FIELDS = ("name", "sku", "barcode", "gtin", "rfid_epc", "description",
                  "category", "short_description", "notes", "hs_code", "batch_no",
                  "purchase_name", "purchase_sku", "location_name",
                  "sell_by", "unit", "weight_unit", "gross_weight_unit",
                  "purchase_unit", "inventory_type", "status_doc_number", "lot")
_NUMERIC_FIELDS = ("quantity", "weight", "pieces")
# The continuous per-item measures that must never become column-filter funnels: a facet
# over quantity would list every distinct amount. A custom numeric category attribute
# (a `number`-typed attribute like `length`) is NOT a measure and keeps its funnel.
_NUMERIC_MEASURE_KEYS = frozenset(_NUMERIC_FIELDS) | {"qty_each"}
# A range is PURE number-dash-number only, so a hyphenated SKU (SHOT274-005) stays literal.
_RANGE_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)-([0-9]+(?:\.[0-9]+)?)$")
# A field-scoped term starts with an identifier and a colon: `stone_type: demantoid`,
# `qty: 1-2`. A digit-led token (12:30) or a hyphenated SKU has no leading identifier,
# so scoping never captures it and the unscoped path stays unchanged.
_SCOPE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$")
# Friendly names for the fields a user is likely to type. Every alias is documented in
# the search help panel; the canonical per-piece field name is qty_each.
_FIELD_ALIASES = {
    "qty": "quantity", "ct": "quantity", "carat": "quantity",
    "pcs": "pieces",
    "ct_each": "qty_each", "per_pc": "qty_each",
}
# The reserved scope that returns a term to matching every field. It wins over any
# field or attribute that happens to be called "all".
_ALL_SCOPE = "all"


def _code_key(value) -> str:
    return str(value or "").strip().casefold()


# How each identifier field compares when matched exactly: its canonical key. Every key
# ignores letter case, like every other search term.
_IDENTIFIER_KEYS = {
    "barcode": _code_key,
    "gtin": _code_key,
    "rfid_epc": lambda v: str(normalize_rfid_epc(v) or ""),
    "sku": normalize_sku,
}


@dataclass(frozen=True)
class QueryTerm:
    """One AND-term of a parsed query: the canonical field it is scoped to (None for
    every field), its lower-cased value, and the value as typed (for messages)."""
    field: str | None
    value: str
    typed: str


def searchable_field_sets(schema: list[dict]) -> tuple[frozenset[str], frozenset[str]]:
    """Derive (numeric, text) scoped-search field sets from an effective field schema.

    numeric = _NUMERIC_FIELDS plus every schema key of a numeric type (number/money/rate/weight)
    plus the synthetic qty_each; text = _SEARCH_FIELDS plus the remaining (non-numeric)
    schema keys. Both exclude cost/price keys so a price column never becomes
    scope-searchable. The two sets are disjoint (a schema key is numeric when its type is
    numeric, else text, and the two folded-in constants share no member), so the coercion
    test is unambiguous.
    """
    numeric = set(_NUMERIC_FIELDS)
    numeric.add("qty_each")
    text = set(_SEARCH_FIELDS)
    for f in schema:
        key = f.get("key")
        if not key or is_price_item_key(key):
            continue
        if f.get("type") in NUMERIC_SCHEMA_TYPES:
            numeric.add(key)
        else:
            text.add(key)
    numeric -= {k for k in numeric if is_price_item_key(k)}
    text -= numeric
    text -= {k for k in text if is_price_item_key(k)}
    return frozenset(numeric), frozenset(text)


# Module-level defaults keep the pure-dict grammar callable with no DB: derived once
# from the default item schema unioned with the two hardcoded constants. list_items
# passes per-category sets that override these; every other caller (and the pure-dict
# grammar tests) uses these base sets.
_DEFAULT_NUMERIC_FIELDS, _DEFAULT_TEXT_FIELDS = searchable_field_sets(DEFAULT_ITEM_SCHEMA)


def _numeric_values(record: dict) -> list[tuple[str, float]]:
    """The item's numeric column (field, value) pairs, skipping missing/unparseable ones."""
    vals: list[tuple[str, float]] = []
    for f in _NUMERIC_FIELDS:
        v = record.get(f)
        if v is None or v == "":
            continue
        try:
            vals.append((f, to_float(v)))
        except (TypeError, ValueError):
            continue
    return vals


def _text_match(record: dict, term: str) -> str | None:
    """The name of the first text field containing term, or None. Named search fields
    first, then every other string field on the flattened record - which is where
    attribute values live, since flatten_item lifts them to the top level."""
    for field in _SEARCH_FIELDS:
        if term in str(record.get(field, "")).lower():
            return field
    # Named fields aside, the only other searchable values are DYNAMIC category
    # attributes, which flatten to the top level. Skipping every core key
    # (projections.is_core_item_key marks the closed core set) is what keeps internal
    # bookkeeping (idempotency_key, id/lineage refs) out of search (#306) while still
    # matching user-defined attribute values; numeric columns match only via the
    # explicit numeric path, never by substring.
    for k, v in record.items():
        if is_core_item_key(k) or k in _NUMERIC_FIELDS:
            continue
        if isinstance(v, str) and term in v.lower():
            return k
    return None


def _scope_resolves(raw: str, numeric_fields, text_fields, records) -> bool:
    """True when a `raw:` prefix names a real user-facing field: a known alias, a
    searchable or numeric field, or a dynamic attribute present on one of ``records``
    that is not a core/bookkeeping key (#306). Anything else is not a scope, so a
    literal `foo:bar` in the text is still found."""
    field = _FIELD_ALIASES.get(raw, raw)
    return (
        raw in _FIELD_ALIASES
        or field in numeric_fields
        or field in text_fields
        or (not is_core_item_key(field) and any(field in r for r in records))
    )


def parse_query(q: str, numeric_fields, text_fields, records) -> list[list[QueryTerm]]:
    """Parse the search grammar once: `,` separates OR groups, `&` separates the AND
    terms of a group, empty terms and groups are dropped, and every value is
    lower-cased.

    The field a group names carries forward: a group whose first term names no field
    inherits the last named field, exactly as if it had been typed again, so
    `barcode: 1042, 1043` is two barcodes and `name: ring, gold` is two name terms. A
    group naming its own field starts a new scope, and the reserved `all:` scope returns
    to every field. A bare `field:` with no value only sets the scope (a scanner run
    typed as `barcode:` then the scans). Only a group's first term inherits; later `&`
    terms keep their own meaning. Prefixes resolve over numeric_fields / text_fields
    and the attributes present on ``records`` (_scope_resolves)."""
    groups: list[list[QueryTerm]] = []
    carried: str | None = None
    for group in q.split(","):
        terms: list[QueryTerm] = []
        for typed in (t.strip() for t in group.split("&")):
            if not typed:
                continue
            field: str | None = None
            named = False
            value = typed
            scope = _SCOPE_RE.match(typed)
            if scope:
                raw = scope.group(1).lower()
                if raw == _ALL_SCOPE or _scope_resolves(raw, numeric_fields, text_fields, records):
                    named = True
                    field = None if raw == _ALL_SCOPE else _FIELD_ALIASES.get(raw, raw)
                    value = scope.group(2).strip()
            if not terms:
                if named:
                    carried = field
                else:
                    field = carried
            if value:
                terms.append(QueryTerm(field, value.lower(), value))
        if terms:
            groups.append(terms)
    return groups


def exact_identifier_field(record: dict, value: str) -> str | None:
    """The identifier field (walked in IDENTIFIER_TIERS order) whose whole value equals
    ``value`` under its canonical key, or None. An item whose status is in
    PHYSICAL_CODE_RESOLVE_EXCLUDED_STATUSES is history, not a current lot, so it is
    never an exact identifier hit, the same rule the code resolver applies."""
    if str(record.get("status") or "").lower() in PHYSICAL_CODE_RESOLVE_EXCLUDED_STATUSES:
        return None
    for tier in IDENTIFIER_TIERS:
        for field in tier:
            stored = record.get(field)
            key = _IDENTIFIER_KEYS[field]
            if stored not in (None, "") and key(stored) == key(value):
                return field
    return None


def identifier_tier(field: str | None) -> int:
    """The rank of an exact identifier hit on ``field`` (0 is best); every other match
    ranks after all identifier tiers."""
    for rank, tier in enumerate(IDENTIFIER_TIERS):
        if field in tier:
            return rank
    return len(IDENTIFIER_TIERS)


def _term_match_reason(
    record: dict, term: QueryTerm,
    numeric_fields: frozenset[str] = _DEFAULT_NUMERIC_FIELDS,
    text_fields: frozenset[str] = _DEFAULT_TEXT_FIELDS,
) -> tuple[str, str] | None:
    """One AND-term: the (field, matched text) behind the hit, or None. The matched
    text is the term itself for substring and identifier hits and the whole number for
    numeric range/exact hits, so the UI can embolden exactly what matched.

    A scoped term matches its one field (parse_query resolved the field). Identifier
    fields (barcode, rfid_epc, gtin, sku) compare whole values under their canonical
    key, so `barcode: 1042` never matches 10420; other text fields match any part; a
    numeric field may take a range or an exact number. An unscoped term is a numeric
    range when it reads as one (lo <= hi), so `5-10` keeps its range meaning and
    `sku: 5-10` names the identifier; otherwise it names an exact identifier hit
    (exact_identifier_field), then a text part, or a numeric value.

    numeric_fields / text_fields are the effective per-category searchable field sets
    (searchable_field_sets); they decide whether a scoped value is coerced to a number.
    They default to the module-level sets so the grammar stays callable with no DB."""
    value = term.value
    field = term.field
    if field is not None:
        stored = record.get(field)
        if field in _IDENTIFIER_KEYS:
            key = _IDENTIFIER_KEYS[field]
            if stored not in (None, "") and key(stored) == key(value):
                return field, value
            return None
        # Textual fields (hs_code, batch_no, lot...) are matched as strings only -
        # never coerced to numbers - so leading zeros and other identity survive.
        # Numeric coercion (range and exact equality) applies to every field that is
        # not a known text field: genuine numeric columns, number-typed category
        # fields, and dynamic attributes with no schema entry (which are in neither set).
        numeric_ok = field not in text_fields
        rng = _RANGE_RE.match(value)
        if numeric_ok and rng:
            lo, hi = to_float(rng.group(1), tolerant=True), to_float(rng.group(2), tolerant=True)
            if lo <= hi:
                try:
                    n = to_float(stored)
                except (TypeError, ValueError):
                    return None
                if lo <= n <= hi:
                    return field, format(n, "g")
                return None
            # lo > hi is not a usable range; fall through to a scoped value match.
        if numeric_ok:
            qnum, snum = to_float(value, tolerant=True), to_float(stored, tolerant=True)
            if qnum is not None and snum is not None:
                # Numeric-coercible on both sides: exact equality, never substring, so
                # `qty: 1` does not match 10 and `grade: 3` does not match 30.
                return (field, value) if qnum == snum else None
        if value in str(stored if stored is not None else "").lower():
            return field, value
        return None
    m = _RANGE_RE.match(value)
    if m:
        lo, hi = to_float(m.group(1), tolerant=True), to_float(m.group(2), tolerant=True)
        if lo <= hi:
            for f, n in _numeric_values(record):
                if lo <= n <= hi:
                    return f, format(n, "g")
            return None
        # lo > hi is not a usable range; fall through and treat the term as literal text.
    exact = exact_identifier_field(record, value)
    if exact is not None:
        return exact, value
    field = _text_match(record, value)
    if field is not None:
        return field, value
    num = to_float(value, tolerant=True)
    if num is None:
        return None
    for f, n in _numeric_values(record):
        if n == num:
            return f, format(n, "g")
    return None


def query_match_reasons(
    record: dict, q: str,
    numeric_fields: frozenset[str] = _DEFAULT_NUMERIC_FIELDS,
    text_fields: frozenset[str] = _DEFAULT_TEXT_FIELDS,
) -> list[tuple[str, str]] | None:
    """Match one flattened item dict against the search grammar (parse_query, with
    attribute prefixes resolved over this record). See parsed_match_reasons."""
    return parsed_match_reasons(
        record, parse_query(q, numeric_fields, text_fields, [record]), numeric_fields, text_fields)


def matched_groups(
    record: dict, groups: list[list[QueryTerm]],
    numeric_fields: frozenset[str] = _DEFAULT_NUMERIC_FIELDS,
    text_fields: frozenset[str] = _DEFAULT_TEXT_FIELDS,
) -> Iterator[list[tuple[QueryTerm, tuple[str, str]]]]:
    """Yield, in query order, every group whose AND-terms all match the record, as
    (term, (field, matched text)) pairs in term order. The groups OR together, so the
    record matches when anything is yielded. This is the one match evaluation: the
    reasons read the first matched group and the exact-hit rank reads every matched
    group. Lazy, so a caller that needs only the first match stops there."""
    for terms in groups:
        reasons = [_term_match_reason(record, term, numeric_fields, text_fields) for term in terms]
        if all(r is not None for r in reasons):
            yield list(zip(terms, reasons))


def match_reasons(pairs: list[tuple[QueryTerm, tuple[str, str]]]) -> list[tuple[str, str]]:
    """The (field, matched text) reasons of a matched group (matched_groups), deduped,
    order preserved."""
    deduped: list[tuple[str, str]] = []
    for _term, r in pairs:
        if r not in deduped:
            deduped.append(r)
    return deduped


def parsed_match_reasons(
    record: dict, groups: list[list[QueryTerm]],
    numeric_fields: frozenset[str] = _DEFAULT_NUMERIC_FIELDS,
    text_fields: frozenset[str] = _DEFAULT_TEXT_FIELDS,
) -> list[tuple[str, str]] | None:
    """Match a flattened item dict against a parsed query: the groups OR together and
    the terms of a group AND together. Returns the first matching group's (field,
    matched text) pairs - one per AND-term, deduped, order preserved - or None when no
    group matches.

    numeric_fields / text_fields are the effective per-category searchable field sets
    threaded to _term_match_reason; they default to the module-level sets."""
    first = next(matched_groups(record, groups, numeric_fields, text_fields), None)
    return match_reasons(first) if first is not None else None


def best_exact_identifier(
    record: dict, matched: list[list[tuple[QueryTerm, tuple[str, str]]]],
) -> str | None:
    """The identifier field of the record's best exact hit (its highest IDENTIFIER_TIERS
    tier) by an unscoped term of any group that matched (matched_groups), or None. Only
    a term whose match was that identifier counts, so a term of a failed group or a term
    read as a numeric range never ranks, and the result does not depend on the order
    the groups were typed in. A scoped term is already a filter on its one field, so it
    does not rank."""
    hits = [
        field for pairs in matched for t, (field, _m) in pairs
        if t.field is None and field in _IDENTIFIER_KEYS
        and exact_identifier_field(record, t.value) == field
    ]
    return min(hits, key=identifier_tier) if hits else None


def unmatched_identifiers(records: list[dict], groups: list[list[QueryTerm]]) -> list[str]:
    """The scoped identifier values (as typed, de-duplicated, in query order) that no
    record holds, so a scanned code that matched nothing is named instead of silently
    missing from the list."""
    held: dict[str, set[str]] = {}
    out: list[str] = []
    seen: set[tuple[str, str]] = set()
    for terms in groups:
        for t in terms:
            if t.field not in _IDENTIFIER_KEYS:
                continue
            key = _IDENTIFIER_KEYS[t.field]
            wanted = (t.field, key(t.value))
            if wanted in seen:
                continue
            seen.add(wanted)
            if t.field not in held:
                held[t.field] = {key(r[t.field]) for r in records if r.get(t.field) not in (None, "")}
            if wanted[1] not in held[t.field]:
                out.append(t.typed)
    return out


def item_matches_query(record: dict, q: str) -> bool:
    """Boolean view of query_match_reasons (the grammar is documented there)."""
    return query_match_reasons(record, q) is not None


@dataclass
class ItemListFilters:
    """The item list's filters, shared by the list and its CSV export so both see one set."""
    q: str | None = None
    sku: str | None = None
    skus: str | None = None  # comma-separated exact SKU list
    tax_codes: str | None = None  # comma-separated tax code ids; an item carrying any of them
    barcode: str | None = None
    gtin: str | None = None
    rfid_epc: str | None = None
    status: str | None = None
    category: str | None = None
    inventory_type: str | None = None
    location_id: str | None = None
    source: str | None = None
    filter: str | None = None
    on_memo_to: str | None = None
    consigned_from: str | None = None
    sort: str | None = None
    dir: str = "desc"


def item_list_filters(
    filters: ItemListFilters = Depends(),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
) -> ItemListFilters:
    """The item list's filters as a request sends them. A memo or consignment contact scope
    lists document membership, so it is refused without the document permission."""
    if filters.on_memo_to or filters.consigned_from:
        assert_role_permission(settings, role, "view_documents")
    return filters


def _attr_filters(request: Request) -> list[tuple[str, set[str]]]:
    """Category-attribute column filters: ?attr.<key>=v1,v2 keeps items whose (flattened)
    attribute value is in the chosen set. Multiple attribute filters AND together."""
    out: list[tuple[str, set[str]]] = []
    for qk, qv in request.query_params.multi_items():
        if not qk.startswith("attr.") or not qv:
            continue
        wanted = {x.strip() for x in qv.split(",") if x.strip()}
        if wanted:
            out.append((qk[len("attr."):], wanted))
    return out


def _list_value(flat: dict, price_list: str, currency: str) -> Decimal | None:
    """A flattened item's value on one price list in the company currency, or None when
    it cannot be valued. Totals sum these, so each row is money before it is added.

    Cost values at the lot total (recipe standard x qty when recipe-backed), else the
    cost list's unit price x quantity; every other list (derived lists included, which
    flatten_item resolves) is its unit price x quantity."""
    lot_cost = to_float(flat.get("cost_total"), tolerant=True)
    if is_cost_list_name(price_list) and lot_cost is not None:
        return round_money(lot_cost, currency)
    unit = stored_price(flat, price_list)
    qty = to_float(flat.get("quantity"), tolerant=True)
    if unit is None or qty is None:
        return None
    return round_money(to_decimal(unit) * to_decimal(qty), currency)


def _unit_total(quantity: Decimal, unit: str, unit_map: dict[str, dict]) -> float:
    """A summed quantity at its unit's configured precision; a unit with no configured
    precision (a legacy name) is reported exactly as summed."""
    decimals = (unit_map.get(unit) or {}).get("decimals")
    if decimals is None:
        return float(quantity)
    return float(quantity.quantize(Decimal(10) ** -int(decimals), rounding=ROUND_HALF_UP))


def result_aggregates(
    result: list[dict], price_lists: list[dict], can_see_costs: bool, currency: str, unit_map: dict[str, dict],
) -> dict:
    """Totals of exactly the rows in ``result`` (the filtered, visibility-stripped set).

    Amounts are grouped by their own unit and never added across units; a row whose
    amount or price the role cannot see is left out of that total, and price totals
    count the rows they leave out (price_missing) instead of reading them as zero.
    Cost lists are omitted entirely for a role without view_inventory_costs. Price totals
    sum each row's value in the company currency, as the store-wide valuation does.
    Quantities and weights sum exactly and report at each unit's precision."""
    quantity_by_unit: dict[str, Decimal] = {}
    weight_by_unit: dict[str, Decimal] = {}
    pieces_total: Decimal | None = None
    names = [pl.get("name", "") for pl in price_lists
             if can_see_costs or not is_cost_list_name(pl.get("name", ""))]
    price_totals = {name: Decimal(0) for name in names}
    price_missing = {name: 0 for name in names}
    for r in result:
        # The tolerant reader reads any stored number as a finite number or None.
        qty = to_float(r.get("quantity"), tolerant=True)
        if qty is not None:
            unit = str(r.get("sell_by") or "")
            quantity_by_unit[unit] = quantity_by_unit.get(unit, Decimal(0)) + to_decimal(qty)
        # The net weight each row shows (units.shown_net_weight, as flatten_item reads it).
        raw_weight, weight_unit = shown_net_weight(r, unit_map)
        weight = to_float(raw_weight, tolerant=True)
        if weight is not None:
            unit = str(weight_unit or "")
            weight_by_unit[unit] = weight_by_unit.get(unit, Decimal(0)) + to_decimal(weight)
        pieces = to_float(r.get("pieces"), tolerant=True)
        if pieces is not None:
            pieces_total = (pieces_total or Decimal(0)) + to_decimal(pieces)
        for name in names:
            value = _list_value(r, name, currency)
            if value is None:
                price_missing[name] += 1
            else:
                price_totals[name] = money_total((price_totals[name], value))
    return {
        "item_count": len(result),
        # By unit name, never by the rows' storage order (which any item edit changes).
        "quantity_by_unit": {k: _unit_total(v, k, unit_map) for k, v in sorted(quantity_by_unit.items())},
        "weight_by_unit": {k: _unit_total(v, k, unit_map) for k, v in sorted(weight_by_unit.items())},
        "pieces_total": None if pieces_total is None else float(pieces_total),
        "price_totals": {k: money_text(v, currency) for k, v in price_totals.items()},
        "price_missing": price_missing,
    }


def _in_categories(result: list[dict], category: str | None) -> list[dict]:
    """The rows in ``category``, a comma-separated set (column-filter multi-select);
    every row when it is empty."""
    cats = {c.strip() for c in (category or "").split(",") if c.strip()}
    return [r for r in result if str(r.get("category") or "") in cats] if cats else result


def _in_status(result: list[dict], status: str | None) -> list[dict]:
    """The rows a ``?status=`` value lists. None leaves out the hidden statuses; "all" lists every
    status but deleted; "archived" takes in merged and expired; a comma-separated value matches any
    (column-filter multi-select)."""
    from .search import without_deleted

    if status == "all":
        return without_deleted(result)
    if not status:
        return [r for r in result if str(r.get("status") or "").lower() not in HIDDEN_STATUSES]
    wanted = _ARCHIVED_GROUP if status == "archived" else {s.strip().lower() for s in status.split(",") if s.strip()}
    return [r for r in result if str(r.get("status") or "").lower() in wanted]


async def query_items(
    session: AsyncSession, company_id, role: str, f: ItemListFilters, attr_filters: list[tuple[str, set[str]]],
    *, every_status: bool = False,
) -> dict:
    """The filtered, ordered item set for ``f`` with its facets and totals, before pagination.
    ``every_status`` leaves the status filter to the caller (_in_status).
    Shared by list_items (which pages ``items``) and the CSV export (which never does)."""
    from celerp.services.reorder import is_below_reorder
    from celerp.services.business_time import company_today
    from celerp.services.expiry import lot_expiry
    from celerp.models.company import Company
    from .search import (
        apply_item_order,
        apply_query_match,
        flatten_item_rows,
        load_item_rows,
        parse_item_query,
        strip_field_visibility,
    )
    # Load + flatten is the shared front of the search pipeline (single-sourced in
    # celerp_inventory.search). The projection set is read once here and reused:
    # the holdings/sold scopes below need the raw rows and their state, and the
    # flatten runs over that same snapshot rather than issuing a second full load.
    company = await session.get(Company, company_id)
    settings = (company.settings if company else {}) or {}
    # Memo/consignment membership and sold prices come from documents, so they follow the
    # document permission: a contact scope is admitted by item_list_filters, and a sold row
    # carries no price.
    can_see_docs = role_has_permission(settings, role, "view_documents")
    base_currency = settings.get("currency") or "USD"
    holding_scoped = bool(f.on_memo_to or f.consigned_from)
    rows = await load_item_rows(session, company_id)
    result = await flatten_item_rows(session, company_id, rows)
    # A lot past its date (lot_expiry) is listed, filtered and counted as Expired exactly when the
    # Expired tab's write-off takes it (writable_off) and no document holds it (document_held).
    # Any other lot stays listed under its own status (archived, or the document's), since that
    # status, not the write-off, settles it.
    today = await company_today(session, company_id)
    states = {r.entity_id: r.state for r in rows}
    for r in result:
        state = states.get(r.get("id"))
        standing = lot_expiry(state, today)
        if standing is not None and standing.expired and writable_off(state) and not document_held(state):
            r["status"] = "expired"

    if not every_status:
        result = _in_status(result, f.status)

    # Contact-scoped holdings: memo out to a customer, or consignment in from a supplier.
    # Membership is derived from that contact's docs (celerp.services.holdings), and is
    # authoritative: it narrows result on its own. The per-item scope value (quoted memo
    # price / consignment cost) is attached after cost-visibility gating, below.
    scope_value: dict[str, str | None] = {}
    if holding_scoped:
        from celerp.services.holdings import consignment_holdings, memo_holdings
        items_state = [(r.entity_id, r.state) for r in rows]
        scope_doc_type = "memo" if f.on_memo_to else "consignment_in"
        scope_contact = f.on_memo_to or f.consigned_from
        scope_docs = (
            await session.execute(
                select(Projection).where(
                    Projection.company_id == company_id,
                    Projection.entity_type == "doc",
                    Projection.state["doc_type"].as_string() == scope_doc_type,
                    Projection.state["contact_id"].as_string() == scope_contact,
                )
            )
        ).scalars().all()
        # Only issued docs contribute; a draft or voided doc must not seed the set.
        issued = [
            (d.entity_id, d.state) for d in scope_docs
            if str((d.state or {}).get("status") or "").lower() not in ("draft", "void")
        ]
        scope_value = (
            memo_holdings(items_state, issued, base_currency) if f.on_memo_to
            else consignment_holdings(items_state, issued, base_currency)
        )
        result = [r for r in result if r.get("id") in scope_value]

    # Sold price: when the sold view is active, price each sold item from the line of
    # the document that sold it (status_doc_id). A realized sale price is not a cost, so
    # (like the memo value below) it is not gated by view_inventory_costs. Computed here
    # over the loaded rows; attached to the result dicts after visibility rebuild.
    sold_view = "sold" in {s.strip().lower() for s in (f.status or "").split(",")}
    sold_states = {r.entity_id: r.state for r in rows
                   if sold_view and str((r.state or {}).get("status") or "").lower() == "sold"}
    sold_scoped = can_see_docs and sold_view
    sold_price: dict[str, float | None] = {}
    if sold_scoped:
        from celerp.services.holdings import sold_prices
        sold_doc_ids = {str(state["status_doc_id"]) for state in sold_states.values() if state.get("status_doc_id")}
        if sold_doc_ids:
            sold_docs = (
                await session.execute(
                    select(Projection).where(
                        Projection.company_id == company_id,
                        Projection.entity_type == "doc",
                        Projection.entity_id.in_(sold_doc_ids),
                    )
                )
            ).scalars().all()
            sold_price = sold_prices(
                sold_states.items(),
                [(d.entity_id, d.state) for d in sold_docs],
                base_currency,
            )

    # Connector source: items linked to a platform this company is connected to; a link
    # left from an earlier connection is history. Powers the connector detail "View N
    # synced products" link. Channel links are never a schema field, so they carry no
    # visible_to_roles floor and are safe to filter here; category/inventory_type/
    # location_id ARE schema fields a role may be denied, so their filters run after
    # apply_field_visibility (below) to avoid a membership oracle.
    from celerp_inventory.services import connected_catalog_platforms
    _connected = await connected_catalog_platforms(session, company_id)
    if f.source:
        from celerp.connectors.product_links import external_link_for_state
        _platform = f.source.strip().lower()
        result = [
            r for r in result
            if _platform in _connected and external_link_for_state(r, _platform)
        ]

    # Apply visible_to_roles filtering from the effective field schema BEFORE any
    # membership-affecting step (category/inventory_type/location filters, facets, attr.*
    # filter, sku/barcode, low_stock, and search matching). Were a hidden field allowed to
    # steer membership, an item's mere
    # presence in the result set would disclose that field's value - searching `qty: 5`
    # and getting the row back reveals the hidden quantity, and a low_stock or attr.*
    # hit is the same oracle. apply_field_visibility drops stripped keys from the dict,
    # so every step below operates only over fields the requesting role may see. The
    # effective schema is resolved PER the item's category, mirroring the detail
    # endpoint, so a category-scoped restriction is honored and a null/unresolved
    # category falls back to the base item schema (identical disclosure to detail).
    can_see_costs = role_has_permission(settings, role, "view_inventory_costs")
    # Per-category strip + searchable field sets are the shared visibility phase
    # (single-sourced in celerp_inventory.search). item_field_sets drives the q-search
    # loop below. The helper resolves the effective schema per the item's category,
    # mirroring the detail endpoint, so a category-scoped restriction is honored and a
    # null/unresolved category falls back to the base item schema.
    result, item_field_sets = await strip_field_visibility(session, company_id, role, result)

    # A sold row stands for the units still sold, in every role's view and before any search
    # reads it: what a customer returned is off its quantity, and its cost is what the sale
    # booked less what the returns booked back. Only a field the role may see is changed.
    sold_ids = sorted(r["id"] for r in result if r["id"] in sold_states)
    if sold_ids:
        from celerp.services.fulfill import returned_from, sale_relieved
        came_back = {lot: back for lot, back in (await returned_from(session, company_id, sold_ids)).items() if back[0]}
        relieved = await sale_relieved(
            session, company_id, {lot: sold_states[lot] for lot in came_back}, base_currency,
        ) if came_back and can_see_costs else {}
        for r in result:
            if r["id"] not in came_back:
                continue
            units, booked = came_back[r["id"]]
            if r.get("quantity") is not None:
                r["quantity"] = to_float(to_decimal(r["quantity"]) - units)
            if r["id"] in relieved and (r.get("cost_total") is not None or r.get("cost_price") is not None):
                r["cost_total"] = to_stored_float(money_net(relieved[r["id"]], booked))

    # category / inventory_type / location_id are schema fields a role may be denied, so
    # they filter over the visibility-stripped dicts: a denied role sees the key absent
    # (None), the value never matches, and membership cannot disclose the hidden value -
    # the same oracle closure applied to q, attr.*, and low_stock above.
    result = _in_categories(result, f.category)
    if f.inventory_type:
        types = {it.strip() for it in f.inventory_type.split(",") if it.strip()}
        result = [r for r in result if "inventory_type" in r and r.get("inventory_type") in types]
    if f.location_id:
        locs = {loc.strip() for loc in f.location_id.split(",") if loc.strip()}
        result = [r for r in result if str(r.get("location_id") or "") in locs]

    # Distinct attribute values for the column-filter funnels, over the status/category/type/location
    # scope and BEFORE attribute filters are applied (so every available value stays selectable).
    # Built from the visibility-stripped dicts: an attribute is a non-core, non-measure key on the
    # flattened item, so a role-hidden attribute (stripped above) never appears in a facet value.
    # A custom numeric attribute (a `number`-typed `length`) IS facetable; only the continuous
    # per-item measures (_NUMERIC_MEASURE_KEYS) are excluded.
    _FACET_MAX = 500
    facet_sets: dict[str, set] = {}
    for r in result:
        for akey, aval in r.items():
            if is_core_item_key(akey) or akey in _NUMERIC_MEASURE_KEYS or aval in (None, ""):
                continue
            s = facet_sets.setdefault(akey, set())
            if len(s) < _FACET_MAX:
                s.add(str(aval))
    attribute_facets = {k: sorted(s) for k, s in facet_sets.items() if s}

    # Category-attribute column filters AND together (see _attr_filters).
    for akey, wanted in attr_filters:
        result = [r for r in result if str(r.get(akey) if r.get(akey) is not None else "") in wanted]

    if f.sku:
        result = [r for r in result if str(r.get("sku", "")) == f.sku]

    if f.skus:
        sku_set = {s.strip() for s in f.skus.split(",") if s.strip()}
        result = [r for r in result if str(r.get("sku", "")) in sku_set]

    if f.tax_codes:
        code_set = {c.strip() for c in f.tax_codes.split(",") if c.strip()}
        result = [r for r in result if code_set & set(r.get("tax_codes") or [])]

    if f.barcode:
        result = [r for r in result if str(r.get("barcode", "")) == f.barcode]

    if f.gtin:
        result = [r for r in result if str(r.get("gtin", "")) == f.gtin]

    if f.rfid_epc:
        # EPC is stored normalized (upper-cased); normalize the filter so a lower-case
        # query matches the stored value.
        _epc = normalize_rfid_epc(f.rfid_epc)
        result = [r for r in result if str(r.get("rfid_epc", "")) == _epc]

    # Semantic "low stock" filter: at or below reorder point (backs the dashboard
    # cards' /inventory?filter=low_stock link and the reorder alert action_url).
    if f.filter == "low_stock":
        # Drafts and deleted items are not stock: they must not raise a reorder alarm.
        # Guarded on a visible quantity: is_below_reorder reads quantity defaulting a
        # missing value to 0, so a stripped (role-hidden) quantity would falsely include
        # the item - excluding it keeps low_stock from being an oracle over the hidden
        # quantity / reorder point.
        result = [r for r in result
                  if "quantity" in r and is_below_reorder(r)
                  and str(r.get("status") or "").lower() not in _UNCOMMITTED_STATUSES]

    # Semantic "demo" filter: setup's samples that are still removable, by their origin
    # (seeded and never edited or used), never by name, so an edited sample or the
    # user's own item named "[DEMO] ..." is not listed for deletion as a sample.
    if f.filter == "demo":
        from celerp.services.demo import untouched_demo_item_ids
        removable = set(await untouched_demo_item_ids(session, company_id))
        result = [r for r in result if r.get("id") in removable]

    # Semantic "cost review" filter: lots whose goods cost is unknown or was carried
    # from before goods costs could be unknown. Membership reads the cost, so a role
    # that cannot see costs gets none (listing them would disclose which lots they are).
    from celerp_inventory.services import COST_REVIEW_FILTER, cost_review_ids

    if f.filter == COST_REVIEW_FILTER:
        review = await cost_review_ids(session, company_id) if can_see_costs else set()
        result = [r for r in result if r.get("id") in review]

    not_found: list[str] = []
    if f.q:
        # Shared q parse + filter + q_match attachment (single-sourced in
        # celerp_inventory.search): comma = OR groups with the named field carried
        # forward, & = AND terms, lo-hi = numeric range, scoped identifier = whole value,
        # bare number = numeric-exact OR text, else text substring. Each item is matched
        # against its own category's numeric/text field sets, so a number-typed category
        # field resolves and a text-typed one is not coerced. Reasons are computed over
        # the visibility-filtered dict, so every cited field is one the role may see; no
        # post-filter is needed. Scoped identifier values no item in the filtered set
        # holds are reported as not_found, so a scan that matched nothing is named.
        groups = parse_item_query(f.q, result, item_field_sets)
        not_found = unmatched_identifiers(result, groups)
        result = apply_query_match(result, groups, item_field_sets)

    # Attach the per-item scope value AFTER visibility (so it survives any dict rebuild).
    # The consignment value is cost, so it is gated by view_inventory_costs exactly like
    # every other cost figure; the memo value is a quoted sale price and is not gated.
    gate_cost = bool(f.consigned_from) and not can_see_costs
    if holding_scoped:
        for r in result:
            r["holding_value"] = None if gate_cost else scope_value.get(r.get("id"))

    # Attach the realized sale price to each sold row (not a cost, so not cost-gated).
    sold_result = [r for r in result if str(r.get("status") or "").lower() == "sold"] if sold_scoped else []
    for r in sold_result:
        r["sold_price"] = sold_price.get(r.get("id"))

    # Totals of the final filtered set, so they describe exactly the rows `total` counts,
    # on every page and for any combination of filters.
    aggregates = result_aggregates(
        result, (await get_price_config(session, company_id))[0], can_see_costs, base_currency,
        build_unit_map(await read_company_units(session, company_id)))

    # Ordering (FEFO / user column sort / default) is single-sourced in
    # celerp_inventory.search so the list and the global-search bar stay in
    # lockstep. Applied AFTER all filtering so pagination is globally correct.
    apply_item_order(
        result,
        inventory_method=(company.settings or {}).get("inventory_method") if company else None,
        sort=f.sort,
        direction=f.dir,
        status=f.status,
    )

    from celerp_inventory.services import build_channel_states
    _channel_states = build_channel_states(rows, connected_platforms=_connected)
    for _item in result:
        _item["_channel_state"] = _channel_states.get(_item.get("id"), {})

    resp: dict = {"items": result, "total": len(result), "attribute_facets": attribute_facets,
                  "aggregates": aggregates, "not_found": not_found}
    if holding_scoped and not gate_cost:
        # Total over the whole scoped set (post-filter, pre-pagination) so the contact
        # card reads it directly and reconciles with the list at the same value basis; items
        # with no resolvable value are counted, never estimated.
        from celerp.services.holdings import value_total
        resp["value_total"], resp["value_total_missing"] = value_total(
            (scope_value.get(r.get("id")) for r in result), base_currency)
    if sold_scoped:
        # Realized value over the WHOLE filtered set (pre-pagination) so the sold view's
        # Total card reads the same figure on every page; rows without a resolvable
        # selling line are counted so the UI can say how many the total leaves out.
        from celerp.services.holdings import sold_value_total
        resp["sold_total"], resp["sold_total_missing"] = sold_value_total(sold_result, sold_price, base_currency)
    return resp


@router.get("", summary="Find inventory items by text, status, category, location or other filters, such as everything sold or archived.", openapi_extra=_ITEM_READ_AGENT)
async def list_items(
    request: Request,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("view_inventory"),
    session: AsyncSession = Depends(get_session),
    role: str = Depends(get_current_role),
    filters: ItemListFilters = Depends(item_list_filters),
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """List items with optional filters.

    status: exact status to show (e.g. "sold", "archived", "available").
            Pass "all" for every status but deleted.
            Default (None): exclude sold + archived from results.
    category: exact category to filter on.
    filter: semantic filter. "low_stock" keeps only items at or below their
            reorder point (see celerp.services.reorder.is_below_reorder).
            "demo" keeps only setup's samples that were never edited or used
            (see celerp.services.demo.untouched_demo_item_ids).
            "cost_review" keeps only lots whose goods cost is worth checking
            (see celerp_inventory.services.cost_review_ids); none without
            view_inventory_costs.
    on_memo_to: customer contact_id. Scope to items currently out on memo to that
            customer, valued (holding_value) at the price they were quoted.
    consigned_from: supplier contact_id. Scope to items currently held on
            consignment from that supplier, valued (holding_value) at cost.
            When a contact scope is active the response also carries value_total,
            the sum of holding_value over the whole scoped set (pre-pagination).
    """
    resp = await query_items(session, company_id, role, filters, _attr_filters(request))
    resp["items"] = resp["items"][offset: offset + limit]
    return resp


@router.get("/valuation", summary="Count items and total their stock value for the item list filters, split by status and category.", openapi_extra=_ITEM_READ_AGENT)
async def get_valuation(
    filters: ItemListFilters = Depends(item_list_filters),
    attr_filters: list[tuple[str, set[str]]] = Depends(_attr_filters),
    company_id=Depends(get_current_company_id),
    _: None = require_permission("view_inventory"),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Aggregate inventory valuation from projections.

    Takes the item list's filters and counts exactly the rows the list returns for them
    (query_items): total_scoped_count and count_by_status over those rows, and
    category_counts (the category tab bar) over the same rows before ?category=.
    card_counts (the status cards) leaves out the status filter itself, so every card keeps
    its count while one is open: per status, the rows ?status= lists for it, and under ""
    the rows listed with no status chosen.
    The value totals and active_item_count cover the owned, stocked, non-draft rows
    among them.
    """
    # Counts come from the list's own query builder, so the tabs and cards always
    # describe the rows the list shows for the same filters. The category tabs leave
    # out the category filter itself, so every tab keeps its count while one is open.
    unscoped = replace(filters, category=None, sort=None, dir="desc")
    every = (await query_items(session, company_id, role, unscoped, attr_filters, every_status=True))["items"]
    listed = _in_status(every, filters.status)
    category_counts: dict[str, int] = {}
    for r in listed:
        row_cat = str(r.get("category") or "")
        if row_cat:
            category_counts[row_cat] = category_counts.get(row_cat, 0) + 1
    shown = _in_categories(listed, filters.category)
    count_by_status: dict[str, int] = {}
    for r in shown:
        row_status = str(r.get("status") or "").lower()
        count_by_status[row_status] = count_by_status.get(row_status, 0) + 1
    in_category = _in_categories(every, filters.category)
    card_counts = {s: len(_in_status(in_category, s)) for s in {"", *(str(r.get("status") or "").lower() for r in in_category)}}

    # Money: of the rows shown, only owned stocked goods past draft carry stock value.
    shown_ids = {r.get("id") for r in shown}
    rows = (
        await session.execute(
            select(Projection).where(Projection.company_id == company_id, Projection.entity_type == "item")
        )
    ).scalars().all()
    holding_scoped = bool(filters.on_memo_to or filters.consigned_from)
    currency = settings.get("currency") or "USD"
    _price_config = await get_price_config(session, company_id)
    _price_lists: list[dict] = _price_config[0]
    price_totals: dict[str, Decimal] = {pl.get("name", ""): Decimal(0) for pl in _price_lists}
    active_item_count = 0
    for row in rows:
        if row.entity_id not in shown_ids:
            continue
        state = row.state
        # Consigned-in goods are borrowed, not owned, so they stay out of stock value,
        # except under a holdings scope, which is about exactly those goods.
        if not holding_scoped and (row.consignment_flag == "in" or state.get("consignment_flag") == "in"):
            continue
        # Only goods the company holds have physical value; services and non-stocked do not.
        if not is_stock_type(state):
            continue
        # Drafts and deleted items are not stock: listed and counted above, valued once available.
        if str(state.get("status") or "").lower() in _UNCOMMITTED_STATUSES:
            continue
        active_item_count += 1
        # Value from the flattened item so cost (recipe standard / lot total) and derived
        # lists price identically to every other consumer of item state.
        flat = flatten_item(state, row.entity_id, price_config=_price_config)
        for pl in _price_lists:
            value = _list_value(flat, pl.get("name", ""), currency)
            if value is not None:
                price_totals[pl.get("name", "")] = money_total((price_totals[pl.get("name", "")], value))

    _cost_pl_names = {pl.get("name", "") for pl in _price_lists if is_cost_list_name(pl.get("name", ""))}
    show_cost = role_has_permission(settings, role, "view_inventory_costs")

    price_totals_out = {
        k: money_text(v, currency) for k, v in price_totals.items()
        if show_cost or k not in _cost_pl_names
    }

    result: dict = {
        "item_count": active_item_count,
        "active_item_count": active_item_count,
        "price_totals": price_totals_out,
        # Backward-compatible keys for existing UI
        "wholesale_total": money_text(price_totals.get("Wholesale", Decimal(0)), currency),
        "retail_total": money_text(price_totals.get("Retail", Decimal(0)), currency),
        "category_counts": dict(sorted(category_counts.items(), key=lambda x: -x[1])),
        # total_scoped_count backs the "All" tab: every row the list shows, valued or
        # not (some items may have no category and won't appear in category_counts)
        "total_scoped_count": len(shown),
        "count_by_status": count_by_status,
        "card_counts": card_counts,
    }
    if show_cost:
        result["cost_total"] = money_text(price_totals.get("Cost", Decimal(0)), currency)
    return result


# Fields eligible for per-tenant distinct-value suggestions.
# Only non-FK categorical fields from flattened item state.
# Must be declared BEFORE /{entity_id} so FastAPI matches it first.
# NOTE: gemstone-specific fields (stone_type, stone_color, stone_shape, etc.)
# are NOT listed here — they live in the gemstones module's category_schema slot.
# Any attribute stored in item.attributes is searchable generically via /search.
_SUGGESTION_FIELDS = frozenset({
    "category", "status", "weight_unit", "dimensions_unit", "unit",
})


async def _visible_flats(session: AsyncSession, company_id, flats: list[dict], role: str, settings: dict) -> list[dict]:
    """Flattened items as this role sees them. Each item's own category schema decides its
    fields, exactly as GET /items/{id} does with a single item: one shared schema would
    leak a field restricted in one category but visible in another."""
    from celerp.services.field_schema import get_effective_field_schema

    can_see_costs = role_has_permission(settings, role, "view_inventory_costs")
    can_author_drafts = role_has_permission(settings, role, "edit_inventory")
    by_category: dict = {}
    for flat in flats:
        by_category.setdefault(flat.get("category"), []).append(flat)
    visible: list[dict] = []
    for category, group in by_category.items():
        field_schema = await get_effective_field_schema(session, company_id, category=category)
        visible += apply_item_visibility(group, role, field_schema, can_see_costs, can_author_drafts=can_author_drafts)
    return visible


@router.get("/field-values", dependencies=[require_permission("view_inventory")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["edit_inventory", "view_inventory_costs"], "x-celerp-agent-field-visibility": True}, summary="List the distinct values used in one item field, such as every brand or color in stock.")
async def get_field_values(
    field: str,
    company_id=Depends(get_current_company_id),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Return sorted distinct non-empty values for a categorical item field, read from the
    items as this role sees them: a field the role cannot see has no values.

    Allowed fields:
    - Fields in _SUGGESTION_FIELDS (core categorical fields)
    - Any attribute field (any field stored under item.attributes) — these are
      module-defined and can include gemstone fields, restaurant fields, etc.

    Blocked fields: FK references, free-text blobs, internal identifiers.
    Returns {"values": [...]} so the caller can safely extend without breakage.
    """
    # Explicit blocklist: FK fields, blobs, internal IDs that are never categorical
    _BLOCKED_FIELDS = frozenset({
        "id", "entity_id", "company_id", "location_id", "user_id",
        "name", "description", "notes", "short_description",
        "barcode", "sku",
    })
    import re as _re
    if field in _BLOCKED_FIELDS or not _re.match(r'^[a-zA-Z][a-zA-Z0-9_]*$', field):
        raise HTTPException(status_code=400, detail=t("inventory.err_field_field_not_available_suggestions", field=field))
    demo_eids = set(await demo_item_ids(session, company_id))
    stmt = select(Projection).where(Projection.company_id == company_id, Projection.entity_type == "item")
    rows = (await session.execute(stmt)).scalars().all()
    seen: set[str] = set()
    found_in_known_fields = field in _SUGGESTION_FIELDS
    _price_config = await get_price_config(session, company_id)
    flats = [flatten_item(row.state, row.entity_id, price_config=_price_config)
             for row in rows if row.entity_id not in demo_eids]
    for flat in await _visible_flats(session, company_id, flats, role, settings):
        val = flat.get(field)
        if val and str(val).strip():
            seen.add(str(val).strip())
            found_in_known_fields = True
    # If the field was never found AND is not in the known suggestion fields,
    # it might be a typo or unknown — but we still return empty list rather
    # than 400, because attribute fields are dynamic and may not appear yet.
    if not found_in_known_fields and not seen:
        # Only raise 400 for explicitly blocked fields (handled above)
        # For unknown fields, return empty list gracefully
        pass
    return {"values": sorted(seen)}


@router.get("/categories", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": "the category names item and purchase forms pick from, as the company category schemas are"}, summary="List the item categories in use.")
async def list_item_categories(
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> list[str]:
    """Return distinct non-empty category values: union of category_schemas keys and item projections."""
    from celerp.models.company import Company as _Company
    import uuid as _uuid

    co = await session.get(
        _Company,
        _uuid.UUID(str(company_id)) if isinstance(company_id, str) else company_id,
    )
    return sorted(await company_category_keys(session, company_id, (co.settings or {}) if co else {}))


# Upper bound on a single bulk-metadata request. A detail list can carry a few
# thousand lines; 5000 covers the largest real lists with margin while keeping one
# request bounded (mirrors the bounded-list precedent on ImportRecord).
MAX_ITEMS_METADATA = 5000


class ItemsMetadataBody(BaseModel):
    entity_ids: list[str] = Field(..., min_length=1, max_length=MAX_ITEMS_METADATA)


@router.post("/metadata", dependencies=[require_permission("view_inventory")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory", "x-celerp-agent-result-permissions": ["edit_inventory", "view_inventory_costs"], "x-celerp-agent-field-visibility": True}, summary="Read the name, SKU and status of several items at once by their ids.")
async def items_metadata(payload: ItemsMetadataBody, company_id=Depends(get_current_company_id), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), session: AsyncSession = Depends(get_session)) -> dict:
    """Bulk item-metadata read: one entry per requested id, keyed by entity_id.

    Returns the same visibility-filtered flat dict GET /items/{entity_id} returns
    per item, minus the sold_price enrichment (list/doc/audit renderers never read
    it). This is a read gated by view_inventory, as GET /items/{entity_id} is; company_id is
    derived server-side from the JWT, never from the body, and the query is scoped
    to that company so it cannot read another company's items. Field/cost
    visibility is applied per the item's OWN category, exactly as the per-item
    route does, so restricted fields never leak. Unknown ids are simply absent from
    the result (no error, no fabricated entry).
    """
    from celerp.models.company import Location

    # pydantic rejects an empty or over-max list with 422 before this runs; dedup
    # so a repeated id resolves once.
    ids = list(dict.fromkeys(payload.entity_ids))

    rows = (await session.execute(
        select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type == "item",
            Projection.entity_id.in_(ids),
        )
    )).scalars().all()
    if not rows:
        return {"items": {}}

    loc_ids = {r.location_id for r in rows if r.location_id}
    loc_names: dict = {}
    if loc_ids:
        locs = (await session.execute(
            select(Location).where(Location.id.in_(loc_ids))
        )).scalars().all()
        loc_names = {loc.id: loc.name for loc in locs}

    price_config = await get_price_config(session, company_id)
    # Units are company-wide, so build the map once for the whole batch. It feeds
    # flatten_item's qty_each derivation, exactly as GET /items/{id} does per item.
    units = await read_company_units(session, company_id)
    unit_map = {u["name"]: u for u in units}
    flats = [
        flatten_item(
            row.state, row.entity_id,
            location_id=str(row.location_id) if row.location_id else None,
            location_name=loc_names.get(row.location_id) if row.location_id else None,
            created_at=row.created_at,
            updated_at=row.updated_at,
            price_config=price_config,
            unit_map=unit_map,
        )
        for row in rows
    ]
    versions = {row.entity_id: row.version for row in rows}
    visible = await _visible_flats(session, company_id, flats, role, settings)
    return {"items": {flat["id"]: {**flat, "_version": versions[flat["id"]]} for flat in visible}}


# ── Import routes ─────────────────────────────────────────────────────────────
# Declared before GET /{entity_id} so "import" is never captured as an entity id.
# One writer (services.write_import_batch), three transports: the browser
# importer (/import/rows) and the agent commit (/import/commit) through
# services.import_items, and the raw event batch (/import/batch) through
# services.commit_import_batch.


def _bounded_rows(rows: list[dict]) -> list[dict]:
    """Hold mapped rows to the same cell budget as a parsed upload."""
    if sum(len(r) for r in rows) > MAX_CELLS:
        raise ValueError(f"Too many cells: the limit is {MAX_CELLS}")
    return rows


def _rows_preview_hash(rows: list[dict], upsert: bool, plan: ImportPlan) -> str:
    """Binds the rows, the update-existing choice, the row decisions, and what the
    rows meant when previewed. Never the operation key: a preview and its import each
    carry their own."""
    return import_preview_hash({
        "rows": rows, "upsert": upsert,
        "decisions": plan.decisions, "semantic_fingerprint": plan.semantic_fingerprint,
    })


def _validation_failed(errors: list[dict]) -> HTTPException:
    """Row errors: the keyed count reads as the refusal, the rows are for the importer."""
    return HTTPException(status_code=422, detail={
        "code": "validation_failed", "errors": errors,
        **refusal("inventory.err_import_rows_invalid",
                  f"{len(errors)} problems in the rows need changes before they can be imported.",
                  count=len(errors))})


def _preview_stale() -> HTTPException:
    return HTTPException(status_code=409, detail={"code": "preview_stale", **refusal(
        "inventory.err_import_preview_stale",
        "The file, its mapping or its rows changed since the preview. Preview it again, then import.")})


async def _import_authority(session, company_id, user_id) -> tuple[str, dict]:
    """The importer's role and the company settings, read and held under the
    company lock before an import commit plans anything; a permission lost since
    the request was authorized is refused here."""
    return await locked_authority(session, company_id, user_id, ("import_export_data", "edit_inventory"))


async def _write_import(session, company_id, user_id, role: str, settings: dict, rows: list[dict], **kwargs) -> BatchImportResult:
    """Run import_items, answering its row rejections as 422 validation_failed."""
    try:
        return await import_items(session, company_id, user_id, role, settings, rows, **kwargs)
    except ImportRejected as exc:
        raise _validation_failed(exc.errors)


class ImportDecisions(BaseModel):
    """The user's row decisions: 1-based rows to leave out, rows that read as a
    total to import as items anyway, SKUs whose rows are separate lots, the unit for
    each unit the rows leave blank ("") or the company has not set up, and whether new
    items with a blank quantity start at zero."""
    exclude: list[int] = Field(default_factory=list, max_length=MAX_ROWS)
    import_summary: list[int] = Field(default_factory=list, max_length=MAX_ROWS)
    separate_lots: list[str] = Field(default_factory=list, max_length=MAX_ROWS)
    sell_by: dict[str, str] = Field(default_factory=dict, max_length=MAX_ROWS)
    zero_quantity: bool = False


class InventoryImportRows(BaseModel):
    # The writer commits in batches of 500 internally; the envelope carries the
    # whole import so it is previewed and committed as one operation.
    rows: list[dict] = Field(..., max_length=MAX_ROWS)
    upsert: bool = False
    filename: str | None = None
    idempotency_key: str | None = None
    decisions: ImportDecisions = Field(default_factory=lambda: ImportDecisions())
    preview_hash: str | None = Field(None, min_length=64, max_length=64)

    @field_validator("rows")
    @classmethod
    def _check_rows(cls, rows: list[dict]) -> list[dict]:
        return _bounded_rows(rows)


class InventoryImportRowsPreviewRequest(BaseModel):
    rows: list[dict] = Field(..., max_length=MAX_ROWS)
    upsert: bool = False
    idempotency_key: str | None = None
    decisions: ImportDecisions = Field(default_factory=lambda: ImportDecisions())

    @field_validator("rows")
    @classmethod
    def _check_rows(cls, rows: list[dict]) -> list[dict]:
        return _bounded_rows(rows)


class InventoryImportRowsPreview(BaseModel):
    errors: list[dict]
    locations_to_create: list[str]
    counts: dict[str, int]
    summary_rows: list[int]
    duplicate_groups: list[dict]
    cost_changes: list[dict]
    unit_choices: list[dict]
    blank_quantity_rows: list[int]
    notes: list[dict]
    decisions: dict
    preview_hash: str


def _rows_body(model: type[BaseModel]):
    """The request body of an item rows import as *model*, read only after the route's permission
    checks: it may pass the one body limit (celerp.middleware.body_limit), and FastAPI reads a
    body parameter before any dependency runs."""
    async def read(request: Request, session: AsyncSession = Depends(get_session)):
        await end_before_waiting(session, "the rows of an import are read")
        try:
            return model.model_validate_json(await request.body())
        except ValidationError as exc:
            raise RequestValidationError(
                [{**e, "loc": ("body", *e["loc"])} for e in exc.errors(include_url=False)]) from None
    return Depends(read)


def _rows_body_doc(model: type[BaseModel]) -> dict:
    """The OpenAPI request body of a route that reads *model* with _rows_body."""
    schema = model.model_json_schema()
    schema["properties"]["decisions"] = schema.pop("$defs")["ImportDecisions"]
    return {"requestBody": {"required": True, "content": {"application/json": {"schema": schema}}}}


async def _rows_plan(session, company_id, role: str, settings: dict, body) -> ImportPlan:
    return await build_import_plan(
        session, company_id, role, settings, body.rows, upsert=body.upsert,
        decisions=body.decisions.model_dump(), idempotency_key=body.idempotency_key,
    )


@router.post(
    "/import/rows/preview", response_model=InventoryImportRowsPreview,
    dependencies=[require_permission("import_export_data")],
    openapi_extra={**_rows_body_doc(InventoryImportRowsPreviewRequest), "x-celerp-agent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-confirm": False, "x-celerp-agent-result-permissions": ["edit_inventory_amounts", "manage_company_settings", "set_inventory_prices", "view_inventory_costs"]},
    summary="Check mapped item import rows before anything is saved, showing which are new, which update items and which have errors.",
)
async def import_rows_preview(
    body: InventoryImportRowsPreviewRequest = _rows_body(InventoryImportRowsPreviewRequest),
    company_id=Depends(get_current_company_id),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> InventoryImportRowsPreview:
    """Semantic preview of mapped browser rows; nothing is written.

    The returned hash binds the rows, the update-existing choice and what the
    rows mean now, and /import/rows refuses a commit whose hash no longer matches.
    """
    plan = await _rows_plan(session, company_id, role, settings, body)
    return InventoryImportRowsPreview(
        errors=plan.errors,
        locations_to_create=plan.locations_to_create,
        counts=plan.counts, summary_rows=plan.summary_rows, duplicate_groups=plan.duplicate_groups,
        cost_changes=plan.cost_changes, unit_choices=plan.unit_choices,
        blank_quantity_rows=plan.blank_quantity_rows, notes=plan.notes, decisions=plan.decisions,
        preview_hash=_rows_preview_hash(body.rows, body.upsert, plan),
    )


@router.get(
    "/import/rows/progress", dependencies=[require_permission("import_export_data")],
    openapi_extra=agent_excluded("internal"),
    summary="Show how far a running item import is; its rows are saved together at its end.",
)
async def import_rows_progress(idempotency_key: str, company_id=Depends(get_current_company_id)) -> dict[str, str | int]:
    """Empty while the rows are being checked and once the import has ended."""
    at = import_progress.get((str(company_id), idempotency_key))
    return dict(zip(("phase", "done", "total"), at)) if at else {}


@router.post(
    "/import/rows/stop", openapi_extra=agent_excluded("internal"),
    dependencies=[require_permission("import_export_data"), require_permission("edit_inventory")],
    summary="Stop a running item import before its rows are saved.",
)
async def stop_import_rows(idempotency_key: str, company_id=Depends(get_current_company_id)) -> dict[str, bool]:
    """False while the rows are being checked and once the import has ended."""
    key = (str(company_id), idempotency_key)
    if key in import_progress:
        import_stops.add(key)
    return {"stopping": key in import_stops}


@router.post(
    "/import/rows", response_model=BatchImportResult,
    dependencies=[require_permission("import_export_data"), require_permission("edit_inventory")],
    openapi_extra={**_rows_body_doc(InventoryImportRows), "x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-result-permissions": ["edit_inventory_amounts", "manage_company_settings", "set_inventory_prices", "view_inventory_costs"]},
    summary="Import mapped item rows that were already checked.",
)
async def import_rows(
    body: InventoryImportRows = _rows_body(InventoryImportRows),
    company_id=Depends(get_current_company_id),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> BatchImportResult:
    """Commit already-mapped import rows (the browser importer's transport).

    Rows arrive mapped and fixed by the UI. The shared committer owns location
    resolution and creation, unit and quantity derivation, monetary conversion,
    idempotency, and the category-schema follow-up.

    Every commit runs the semantic preflight once, and any row error is refused
    with 422 before anything is written. With ``preview_hash`` the commit is also
    bound to /import/rows/preview: the preview is recomputed, a changed hash,
    including rows that now mean something else, is refused with 409, and the
    rows are written from that recomputed plan. The company lock is taken before
    that preview and held through the write.
    """
    role, settings = await _import_authority(session, company_id, user.id)
    plan = None
    if body.preview_hash is not None:
        plan = await _rows_plan(session, company_id, role, settings, body)
        if _rows_preview_hash(body.rows, body.upsert, plan) != body.preview_hash:
            raise _preview_stale()
        if plan.errors:
            raise _validation_failed(plan.errors)
    return await _write_import(
        session, company_id, user.id, role, settings, body.rows,
        upsert=body.upsert, filename=body.filename, idempotency_key=body.idempotency_key,
        decisions=body.decisions.model_dump(), plan=plan,
    )


# Agent import: preview then commit. The agent uploads a CSV/xlsx, previews the
# suggested mapping and any row errors, then commits by echoing the preview hash
# so a file that changed between the two calls is refused rather than silently
# imported under a stale mapping.

_AI_FILE_ID_RE = re.compile(r"^ai_up_[0-9a-f]{32}$")


class InventoryImportPreview(BaseModel):
    file_id: str
    sheet: str | None
    header_row: int
    upsert: bool
    columns: list[str]
    mapping: dict[str, str]
    unmapped_required: list[str]
    row_count: int
    sample: list[dict]
    errors: list[dict]
    locations_to_create: list[str] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)
    decisions: dict = Field(default_factory=dict)
    unit_choices: list[dict] = Field(default_factory=list)
    blank_quantity_rows: list[int] = Field(default_factory=list)
    notes: list[dict] = Field(default_factory=list)
    preview_hash: str


class InventoryImportPreviewRequest(BaseModel):
    file_id: str = Field(..., min_length=1, max_length=64)
    sheet: str | None = Field(None, max_length=64)
    header_row: int | None = Field(None, ge=0, le=HEADER_SEARCH_LINES - 1)
    upsert: bool = False
    mapping: dict[str, str] | None = None
    decisions: ImportDecisions = Field(default_factory=lambda: ImportDecisions())


async def _build_item_preview(
    session, company_id, user_id, role: str, settings: dict, *,
    file_id: str, sheet: str | None, upsert: bool, mapping: dict[str, str] | None = None,
    decisions: dict | None = None, idempotency_key: str | None = None, header_row: int | None = None,
) -> dict:
    """Load an uploaded file, map and validate it, and run the import preflight.

    Returns the preview payload plus the mapped rows, the flat error list, the
    original filename, the preview hash, and the semantic fingerprint.
    Recomputed identically by preview and commit so the hash pins the exact
    bytes, sheet, header row, mapping, row count, row decisions, and what the rows would write.
    ``idempotency_key`` is the commit's operation key (None when previewing).

    Raises 404 when the file id is malformed, missing, or owned by another
    company; 422 when the bytes cannot be read as a table, or with code
    ``header_row_required`` and the file's leading lines when no line is clearly
    its header (the caller then sends ``header_row``).
    """

    from celerp.ai.files import load_file
    from celerp.importers.tabular import (
        TabularError,
        known_headers,
        normalize_and_validate_mapping,
        read_table_at_header,
        remap_rows,
        suggest_mapping,
    )
    from celerp.services.field_schema import all_category_schemas, union_category_attr_keys

    if not _AI_FILE_ID_RE.match(file_id):
        raise HTTPException(status_code=404, detail=catalog_refusal("inventory.err_file_not_found"))
    try:
        data, meta = load_file(file_id, company_id, user_id)
    except (FileNotFoundError, PermissionError):
        raise HTTPException(status_code=404, detail=catalog_refusal("inventory.err_file_not_found"))

    filename = meta.get("filename") or file_id
    price_lists, _default_list, _currency = await get_price_config(session, company_id)
    spec = build_item_import_spec(price_lists)
    try:
        cols, rows, header_row = await asyncio.to_thread(
            read_table_at_header, data, filename, sheet=sheet, header_row=header_row, known=known_headers(spec.cols),
        )
    except TabularError as exc:
        detail: dict = {"code": "unreadable_file", **exc.detail}
        if exc.sheets:
            detail["sheets"] = exc.sheets
        if exc.header_lines:
            detail.update(code="header_row_required", lines=exc.header_lines)
        raise HTTPException(status_code=422, detail=detail)
    # The same suggestion the browser mapper renders; the caller's mapping
    # overrides it column by column.
    category_attrs = union_category_attr_keys(all_category_schemas(settings))
    resolved = normalize_and_validate_mapping(
        cols, suggest_mapping(cols, spec.cols, category_attrs, skip_cols=spec.skip_cols), mapping,
        allowed_targets=spec.cols,
        required_targets=spec.required,
        allowed_category_attrs=category_attrs,
        is_reserved_field=is_item_field_key,
        mutex_groups=item_price_mutex_groups(price_lists),
    )
    mapping = resolved.mapping
    semantics = source_header_semantics(mapping, settings.get("currency") or "USD")
    # Rows are only previewed under a mapping that can be applied.
    mapped_rows: list[dict] = []
    plan = None
    errors = resolved.errors + semantics.errors
    if resolved.applicable:
        _new_cols, mapped_rows = remap_rows(cols, rows, mapping)
        mapped_rows = apply_source_semantics(mapped_rows, semantics)
        plan = await build_import_plan(
            session, company_id, role, settings, mapped_rows,
            upsert=upsert, decisions=decisions, idempotency_key=idempotency_key,
        )
        errors += plan.errors
    errors = errors[:50]

    unmapped_required = sorted(r for r in spec.required if r not in set(mapping.values()))
    row_count = len(rows)
    preview_hash = import_preview_hash({
        "file_id": file_id,
        "sheet": sheet,
        "header_row": header_row,
        "upsert": upsert,
        "mapping": mapping,
        "row_count": row_count,
        "decisions": plan.decisions if plan else None,
        "file_sha256": hashlib.sha256(data).hexdigest(),
        "semantic_fingerprint": plan.semantic_fingerprint if plan else None,
    })

    return {
        "payload": InventoryImportPreview(
            file_id=file_id, sheet=sheet, header_row=header_row, upsert=upsert, columns=cols,
            mapping=mapping, unmapped_required=unmapped_required, row_count=row_count,
            sample=mapped_rows[:5], errors=errors,
            locations_to_create=plan.locations_to_create if plan else [],
            counts=plan.counts if plan else {}, decisions=plan.decisions if plan else {},
            unit_choices=plan.unit_choices if plan else [],
            blank_quantity_rows=plan.blank_quantity_rows if plan else [], notes=plan.notes if plan else [],
            preview_hash=preview_hash,
        ),
        "errors": errors,
        "mapped_rows": mapped_rows,
        "filename": filename,
        "preview_hash": preview_hash,
        "plan": plan,
    }


@router.get(
    "/import/preview", response_model=InventoryImportPreview,
    dependencies=[require_permission("import_export_data")],
    openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["edit_inventory_amounts", "manage_company_settings", "set_inventory_prices", "view_inventory_costs"]},
    summary="Read the check of an uploaded item import file.",
)
async def import_preview(
    file_id: str = Query(..., min_length=1, max_length=64),
    sheet: str | None = Query(None, max_length=64),
    header_row: int | None = Query(None, ge=0, le=HEADER_SEARCH_LINES - 1),
    upsert: bool = Query(False),
    company_id=Depends(get_current_company_id),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> InventoryImportPreview:
    """Preview an uploaded item import for the browser UI."""
    result = await _build_item_preview(
        session, company_id, user.id, role, settings,
        file_id=file_id, sheet=sheet, upsert=upsert, header_row=header_row,
    )
    return result["payload"]


@router.post(
    "/import/preview", summary="Check an item import file before anything is saved, showing how its columns map and which rows have errors.", response_model=InventoryImportPreview,
    openapi_extra={"x-celerp-agent": True, "x-celerp-agent-confirm": False, "x-celerp-agent-result-permissions": _IMPORT_PERMISSIONS},
    dependencies=[require_permission("import_export_data")],
)
async def import_preview_agent(
    body: InventoryImportPreviewRequest,
    company_id=Depends(get_current_company_id),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> InventoryImportPreview:
    """Preview an uploaded catalog with an optional caller-corrected mapping."""
    result = await _build_item_preview(
        session, company_id, user.id, role, settings, file_id=body.file_id,
        sheet=body.sheet, header_row=body.header_row, upsert=body.upsert, mapping=body.mapping,
        decisions=body.decisions.model_dump(),
    )
    return result["payload"]


class InventoryImportCommit(BaseModel):
    file_id: str = Field(..., min_length=1, max_length=64)
    sheet: str | None = Field(None, max_length=64)
    header_row: int | None = Field(None, ge=0, le=HEADER_SEARCH_LINES - 1)
    upsert: bool = False
    mapping: dict[str, str] | None = None
    decisions: ImportDecisions = Field(default_factory=lambda: ImportDecisions())
    preview_hash: str = Field(..., min_length=64, max_length=64)


@router.post(
    "/import/commit", summary="Import the items from a file already checked with the item import preview.", response_model=BatchImportResult,
    openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-result-permissions": _IMPORT_PERMISSIONS},
    dependencies=[require_permission("import_export_data"), require_permission("edit_inventory")],
)
async def import_commit(
    body: InventoryImportCommit,
    company_id=Depends(get_current_company_id),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> BatchImportResult:
    """Commit an item import previewed via /import/preview.

    Recomputes the preview from the stored bytes; a hash mismatch means the file,
    its mapping, or what its rows would write changed since the preview, refused
    with 409 rather than imported under stale assumptions. Any row validation
    error is refused with 422 and the error list; otherwise the shared committer
    writes the rows from that recomputed plan. The company lock is taken before
    that preview and held through the write.
    """
    role, settings = await _import_authority(session, company_id, user.id)
    operation_key = f"preview:{body.preview_hash}"
    result = await _build_item_preview(
        session, company_id, user.id, role, settings, file_id=body.file_id,
        sheet=body.sheet, header_row=body.header_row, upsert=body.upsert, mapping=body.mapping,
        decisions=body.decisions.model_dump(),
        idempotency_key=operation_key,
    )
    if result["preview_hash"] != body.preview_hash:
        raise _preview_stale()
    if result["errors"]:
        raise _validation_failed(result["errors"])
    return await _write_import(
        session, company_id, user.id, role, settings, result["mapped_rows"],
        upsert=body.upsert, filename=result["filename"], idempotency_key=operation_key,
        plan=result["plan"],
    )


@router.get("/{entity_id}", summary="Read one inventory item in full, with its fields, quantity, location, prices, status and linked documents.", dependencies=[require_permission("view_inventory")], openapi_extra=_ITEM_READ_AGENT)
async def get_item(entity_id: str, company_id=Depends(get_current_company_id), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), session: AsyncSession = Depends(get_session)) -> dict:
    from celerp.models.company import Location
    from celerp.services.field_schema import get_effective_field_schema
    row = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
    if row is None or row.entity_type != "item":
        raise HTTPException(status_code=404, detail=catalog_refusal("inventory.err_item_not_found"))
    loc_name: str | None = None
    if row.location_id:
        loc = (await session.execute(
            select(Location).where(
                Location.id == row.location_id, Location.company_id == company_id,
            )
        )).scalar_one_or_none()
        loc_name = loc.name if loc else None
    units = await read_company_units(session, company_id)
    unit_map = {u["name"]: u for u in units}
    flat = flatten_item(row.state, row.entity_id,
                         location_id=str(row.location_id) if row.location_id else None,
                         location_name=loc_name,
                         created_at=row.created_at,
                         updated_at=row.updated_at,
                         price_config=await get_price_config(session, company_id),
                         unit_map=unit_map)
    field_schema = await get_effective_field_schema(session, company_id, category=flat.get("category"))
    can_see_costs = role_has_permission(settings, role, "view_inventory_costs")
    filtered = apply_item_visibility(
        [flat], role, field_schema, can_see_costs,
        can_author_drafts=role_has_permission(settings, role, "edit_inventory"),
    )
    result = filtered[0]
    if source_doc := await receiving_document(session, company_id, entity_id):
        result["source_doc"] = source_doc
    result["_version"] = row.version  # sent back by a cost editor as the version it opened on
    if (str(row.state.get("status") or "").lower() == "sold" and row.state.get("status_doc_id")
            and role_has_permission(settings, role, "view_documents")):
        from celerp.services.holdings import sold_prices
        sold_doc = await session.get(Projection, {"company_id": company_id, "entity_id": str(row.state["status_doc_id"])})
        if sold_doc is not None:
            result["sold_price"] = sold_prices(
                [(row.entity_id, row.state)], [(sold_doc.entity_id, sold_doc.state)],
                settings.get("currency") or "USD",
            ).get(row.entity_id)
    from celerp_inventory.search import load_item_rows
    from celerp_inventory.services import build_channel_states, connected_catalog_platforms
    connected = await connected_catalog_platforms(session, company_id)
    result["_channel_state"] = build_channel_states(
        await load_item_rows(session, company_id), connected_platforms=connected,
    ).get(entity_id, {}) if connected else {}
    return result


@router.get("/{entity_id}/reorder-suggestion", summary="Suggest a reorder point and reorder quantity for an item from how fast it sold recently.", dependencies=[require_permission("view_inventory")], openapi_extra={"x-celerp-agent": True})
async def get_reorder_suggestion(entity_id: str, company_id=Depends(get_current_company_id), session: AsyncSession = Depends(get_session)) -> dict:
    """Suggested reorder_point / reorder_qty from trailing outbound velocity.

    Read-only assist for the item detail / bulk dialog - the stored fields stay the
    single source of truth. Returns nulls when there is no outbound history (never
    a fabricated number). See celerp.services.reorder.suggest_reorder.
    """
    from celerp.services.reorder import suggest_reorder
    row = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
    if row is None or row.entity_type != "item":
        raise HTTPException(status_code=404, detail=catalog_refusal("inventory.err_item_not_found"))
    return await suggest_reorder(session, company_id, entity_id)


_DEFAULT_FIELDS = {f["key"]: f for f in DEFAULT_ITEM_SCHEMA}


def _field_name(key: str, price_lists: list[dict] = ()) -> str:
    """An item field as the user sees it, for messages: a built-in field's label, a
    price list's name, otherwise the key as stored."""
    if key in _DEFAULT_FIELDS:
        return field_label(_DEFAULT_FIELDS[key])
    for pl in price_lists:
        name = pl.get("name", "")
        if key in (name, price_key(name)):
            return price_list_label(name)
    return key


def _validate_sku(sku: str | None) -> None:
    """Friendly-422 wrapper over the canonical event-boundary rule (celerp.events.schemas), so an
    interactive route surfaces a clear message instead of the raw write-time rejection."""
    try:
        reject_comma_sku(sku)
    except Refused as e:
        raise HTTPException(status_code=422, detail=e.detail)


def _validate_gtin(gtin) -> None:
    """Friendly-422 wrapper over validate_gtin: an interactive route surfaces the format
    message instead of the raw ValueError falling through to a 500."""
    try:
        validate_gtin(gtin)
    except Refused as e:
        raise HTTPException(status_code=422, detail=e.detail)


def _validate_rfid_epc(rfid_epc) -> None:
    """Friendly-422 wrapper over validate_rfid_epc (same reason as _validate_gtin)."""
    try:
        validate_rfid_epc(rfid_epc)
    except Refused as e:
        raise HTTPException(status_code=422, detail=e.detail)


async def get_item_projection(session: AsyncSession, company_id, entity_id: str, *, lock: bool = False) -> Projection:
    """The item, or 404. ``lock`` takes it with lock_item, for a write that decides by its status."""
    if lock:
        row = await lock_item(session, company_id, entity_id)
    else:
        row = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
    if row is None or row.entity_type != "item":
        raise HTTPException(status_code=404, detail=catalog_refusal("inventory.err_item_not_found"))
    return row


async def _lock_items_for_physical_mutation(session: AsyncSession, company_id, entity_ids: list[str]) -> dict[str, Projection]:
    """Lock the physical-code namespace, then freshly lock the source item rows.

    Physical restructures mint or validate codes and derive quantities/costs from
    existing item state. All such operations use Company -> Projection ordering so
    they cannot deadlock with code edits, and every calculation is based on state
    committed before this transaction acquired the row locks.
    """
    await lock_item_code_namespace(session, company_id)
    rows = await lock_projections(session, company_id, entity_ids)
    return {entity_id: row for entity_id, row in rows.items() if row.entity_type == "item"}


async def _require_company_location(session: AsyncSession, company_id, location_id) -> None:
    from celerp.services.locations import require_company_location

    await require_company_location(session, company_id, location_id)


@router.post("", summary="Add a new inventory item with its name, SKU, quantity, location and prices.", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key",
                                 "x-celerp-agent-result-permissions": ["set_inventory_prices"]})
async def post_item(payload: ItemCreate, company_id=Depends(get_current_company_id), _: None = require_permission("edit_inventory"), user=Depends(get_current_user), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), session: AsyncSession = Depends(get_session)) -> dict:
    idem_key = payload.idempotency_key or str(uuid.uuid4())
    if payload.idempotency_key:
        replay = await find_event_by_idempotency(session, company_id, idem_key)
        if replay is not None:
            if replay.event_type != "item.created":
                raise HTTPException(status_code=409, detail=catalog_refusal("contacts.err_resubmitted"))
            return {"event_id": replay.id, "id": replay.entity_id}

    # Guard: setting a price on creation requires set_inventory_prices, except that a
    # draft's creator authors cost with edit_inventory alone (the gate re-arms at commit) -
    # the same draft_cost_carveout the pricing surfaces use, so the three stay in lockstep.
    # A new item starts as a draft. One created available is made available in the same
    # request, so its stock is booked as it enters (Make Available); any other status is
    # reached only through the action that leads to it.
    reject_system_item_fields(payload.model_dump(exclude_none=True))
    _requested_status = str((payload.model_extra or {}).get("status") or "draft").lower()
    if _requested_status not in ("draft", "available"):
        raise HTTPException(status_code=422, detail=refusal(
            "inventory.err_create_status", f"An item is created as draft or available, not {_requested_status}.",
            lot_status=_requested_status))
    _create_draft = _requested_status == "draft"
    _price_lists = (await get_price_config(session, company_id))[0]
    _gated = price_keys_in(payload.model_dump(exclude_none=True), _price_lists)
    if draft_cost_carveout(_create_draft, role, settings):
        _gated -= COST_ITEM_KEYS
    reject_price_change(_gated, role, settings)

    # The category's defaults fill what the payload leaves out; an explicit value wins.
    category_defaults = category_item_defaults(payload.category)
    payload = payload.model_copy(update={
        "sell_by": payload.sell_by or category_defaults.get("sell_by"),
        "inventory_type": (
            payload.inventory_type if payload.inventory_type is not None
            else category_defaults.get("inventory_type", "stocked")
        ),
    })
    if payload.inventory_type not in VALID_INVENTORY_TYPES:
        raise HTTPException(status_code=422, detail=inventory_type_refused())
    if not payload.sell_by:
        raise HTTPException(status_code=422, detail=catalog_refusal("inventory.err_sell_by_required"))
    _income_account = (payload.model_extra or {}).get(INCOME_ACCOUNT_FIELD)
    if _income_account not in (None, ""):
        await require_income_account(session, company_id, str(_income_account))
    _require_recognize_flag((payload.model_extra or {}).get(RECOGNIZE_FIELD))

    if payload.landed_cost_kind is not None and payload.landed_cost_kind not in LANDED_COST_KINDS:
        raise HTTPException(status_code=422, detail=_landed_cost_kind_refused())

    # Validate sell_by against company units
    units = await _get_company_units(session, company_id)
    unit_map = {u["name"]: u for u in units}
    if payload.sell_by not in unit_map:
        raise HTTPException(status_code=422, detail=catalog_refusal("inventory.err_unit_unknown", unit=payload.sell_by))

    # The quantity is held to the unit's precision, and an item sold by weight takes its
    # weight and weight unit from the quantity and the sell unit (resolve_item_amounts).
    _sent = payload.model_dump(exclude_none=True)
    # The model's default quantity is not a sent one: the resolver gives a new item its quantity.
    if "quantity" not in payload.model_fields_set:
        _sent.pop("quantity")
    amounts = resolve_item_amounts(
        {}, {k: _sent[k] for k in ("quantity", "sell_by", "weight", "weight_unit", "pieces") if k in _sent}, unit_map, _field_name)

    # Validate barcode format (digits only)
    if payload.barcode is not None and not payload.barcode.isdigit():
        raise HTTPException(status_code=422, detail=catalog_refusal("inventory.err_barcode_digits"))

    _validate_sku(payload.sku)
    _validate_gtin(payload.gtin)
    _validate_rfid_epc(payload.rfid_epc)
    await _require_company_location(session, company_id, payload.location_id)

    # Serialize SKU/barcode allocation for this company: two concurrent creates must
    # not mint the same code. The lock is held until this request commits.
    await lock_item_code_namespace(session, company_id)
    replay = await find_event_by_idempotency(session, company_id, idem_key)
    if replay is not None:
        if replay.event_type != "item.created":
            raise HTTPException(status_code=409, detail=catalog_refusal("contacts.err_resubmitted"))
        return {"event_id": replay.id, "id": replay.entity_id}

    # Auto-assign sequential SKU if not provided
    if not payload.sku:
        payload = payload.model_copy(update={"sku": (await allocate_internal_codes(session, company_id))[0]})

    # Duplicate/clone: mint a fresh unique barcode and discard any inherited one.
    # Mirrors the split child - a new entity needs a new unique barcode (barcode is
    # globally unique, so a copy must never carry the source's). The physical RFID/EPC
    # tag is bound to one physical unit, so a clone must never inherit it either; the
    # product GTIN is kept (a clone is the same product).
    if payload.auto_barcode:
        payload = payload.model_copy(update={
            "barcode": (await allocate_internal_codes(session, company_id))[0],
            "rfid_epc": None,
        })
    # Auto-copy SKU to barcode when barcode omitted and SKU is purely numeric.
    # SKU is a (possibly repeated) product-type, so gate the copy on the shared
    # Barcode/EPC physical namespace: if that value is already in use as another
    # item's barcode OR rfid_epc, assign a fresh sequential barcode instead so the
    # create does not 409 on the final physical check (a second item sharing a
    # numeric SKU, or a value held as another item's EPC, must not block it). A SKU
    # is a product identifier and never inherits physical-code uniqueness.
    # Single-SKU behaviour is unchanged (the first/only item still gets barcode == sku).
    elif payload.barcode is None and payload.sku.isdigit():
        if await code_in_use(session, company_id, payload.sku):
            new_barcode = (await allocate_internal_codes(session, company_id))[0]
        else:
            new_barcode = payload.sku
        payload = payload.model_copy(update={"barcode": new_barcode})

    # SKU uniqueness is intentionally NOT enforced: `sku` is a product-type that may
    # repeat across physical lots. Physical-lot uniqueness is carried by `barcode`
    # (checked at the event boundary, 409 on conflict) and the immutable `entity_id`.

    entity_id = f"item:{uuid.uuid4()}"
    data = {**payload.model_dump(exclude_none=True), **amounts}
    data.pop("auto_barcode", None)  # request-only signal; never persisted onto the item
    if payload.location_id is not None:
        data["location_id"] = str(payload.location_id)

    # Amount fields must be non-negative on create. ItemCreate is extra="allow", so
    # weight/pieces/gross_weight are otherwise unvalidated. Creation is not gated by
    # edit_inventory_amounts (a create defines the item, not a hand-edit); value only.
    for _amt in AMOUNT_ITEM_KEYS & set(data):
        check_amount(_amt, data.get(_amt), _field_name)
    weight_refusal = net_weight_refusal(data, data, unit_map, _field_name)
    if weight_refusal:
        raise HTTPException(status_code=422, detail=weight_refusal)
    cost_refusal = negative_cost_error(lot_label(data, entity_id), *(data.get(k) for k in GOODS_COST_KEYS))
    if cost_refusal:
        raise HTTPException(status_code=422, detail=cost_refusal)
    if (sell_qty := validate_default_sell_qty(data.pop("default_sell_qty", None), payload.sell_by, unit_map)) is not None:
        data["default_sell_qty"] = sell_qty

    # A category's default weight unit is for items it does not sell by weight: a weight-sold
    # item's weight unit is its sell unit (given by the event writer).
    for field in ("purchase_unit", "weight_unit"):
        if data.get(field) is None and field in category_defaults \
                and not (field == "weight_unit" and is_weight_unit(data.get("sell_by"), unit_map)):
            data[field] = category_defaults[field]

    # Created as a draft: authorable (amounts and costs editable by anyone with
    # edit_inventory) until Make Available commits it into stock.
    data["status"] = "draft"

    # Strip price fields from create event data - they go via pricing events.
    # Any key ending in _price is treated as a pricing field. cost_total is also a pricing field.
    price_fields = {k: data.pop(k) for k in list(data) if k.endswith("_price") and data[k] is not None}
    # Derived lists are computed at read time; a derived column riding along in an imported
    # or exported payload is dropped rather than stored.
    _derived_keys = derived_price_keys((await get_price_config(session, company_id))[0])
    price_fields = {k: v for k, v in price_fields.items() if k not in _derived_keys}
    if "cost_total" in data and data["cost_total"] is not None:
        # cost_total takes precedence over cost_price if both supplied
        price_fields["cost_total"] = data.pop("cost_total")
        price_fields.pop("cost_price", None)  # discard cost_price if cost_total provided
    elif "cost_total" in data:
        data.pop("cost_total")
    # A price sent here is a new figure: judged by the one storage check (a list of the company's
    # own rides in untyped), as merge judges the prices it gives its item.
    price_fields = {k: to_stored_float(v, what="field.new_price") for k, v in price_fields.items()}

    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="item",
        event_type="item.created",
        data=data,
        actor_id=user.id,
        location_id=payload.location_id,
        source="api",
        idempotency_key=idem_key,
        metadata_={},
    )

    if getattr(entry, "was_deduped", False):
        return {"event_id": entry.id, "id": entry.entity_id}

    # Emit pricing events for any prices supplied inline. Derive their replay identity
    # from the primary command, so retries cannot create a second price change.
    for price_type, price_val in price_fields.items():
        await emit_event(
            session,
            company_id=company_id,
            entity_id=entity_id,
            entity_type="item",
            event_type="item.pricing.set",
            data={"price_type": price_type, "new_price": price_val},
            actor_id=user.id,
            location_id=None,
            source="api",
            idempotency_key=f"{idem_key}:price:{price_type}",
            metadata_={},
        )

    if not _create_draft:
        await emit_event(
            session,
            company_id=company_id,
            entity_id=entity_id,
            entity_type="item",
            event_type="item.status.set",
            data={"new_status": "available", "ts": datetime.now(timezone.utc).isoformat()},
            actor_id=user.id,
            location_id=None,
            source="api",
            idempotency_key=f"{idem_key}:make-available",
            metadata_={},
        )

    await session.commit()
    return {"event_id": entry.id, "id": entry.entity_id}


def _changed_attribute_keys(state: dict | None, fields_changed: dict) -> set[str]:
    """Keys a patch changes inside ``attributes``: the read model lifts them to the
    top level, so a price there is gated like a top-level price."""
    change = fields_changed.get("attributes")
    new = change.get("new") if isinstance(change, dict) else None
    if not isinstance(new, dict):
        return set()
    old = (state or {}).get("attributes") or {}
    return {k for k in set(new) | set(old) if new.get(k) != old.get(k)}


def draft_cost_carveout(is_draft: bool, role: str, settings: dict) -> bool:
    """While an item is draft, its creator authors cost with edit_inventory alone;
    the set_inventory_prices gate re-arms at commit. Shared by the three cost surfaces
    (post_item at creation, patch_item, set_item_price) so they cannot drift out of sync."""
    return is_draft and role_has_permission(settings, role, "edit_inventory")


@router.patch("/{entity_id}", summary="Change an existing inventory item's fields, such as its name, quantity, prices, category or location.", openapi_extra={
    "x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key",
    "x-celerp-agent-result-permissions": ["edit_inventory_amounts", "revert_items_to_draft", "set_inventory_prices"]})
async def patch_item(entity_id: str, payload: ItemPatch, company_id=Depends(get_current_company_id), _: None = require_permission("edit_inventory"), user=Depends(get_current_user), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), session: AsyncSession = Depends(get_session)) -> dict:
    """Change item fields (``fields_changed``: ``{field: {"old": ..., "new": ...}}``). A
    ``cost_total`` here is the item's goods cost, without the landed cost (freight, duty)
    it carries; the list's Cost Total column and the CSV export show goods plus landed
    cost. A new value of null clears the goods cost. The same change sent again answers as
    the first time, field messages included."""
    if payload.idempotency_key:
        replay = await find_event_by_idempotency(session, company_id, payload.idempotency_key)
        if replay is not None:
            if replay.event_type != "item.updated" or replay.entity_id != entity_id:
                raise HTTPException(status_code=409, detail=catalog_refusal("contacts.err_resubmitted"))
            messages = {"field_messages": _item_field_messages(payload.fields_changed, settings)}
            if set(payload.fields_changed) & COST_ITEM_KEYS:
                from celerp_inventory.services import cost_correction_notice
                return {"event_id": replay.id, **messages,
                        "cost_correction": await cost_correction_notice(session, company_id, replay)}
            return {"event_id": replay.id, **messages}

    # Guard: restricted fields require a role at the schema-configured floor.
    from celerp.services.field_schema import get_effective_field_schema
    field_schema = await get_effective_field_schema(session, company_id)
    restricted = {f["key"] for f in field_schema if f.get("visible_to_roles") and ROLE_LEVELS.get(role, 0) < min(ROLE_LEVELS.get(r, 0) for r in f["visible_to_roles"])}
    # Draft carve-out: the circulating-stock gates (cost + amount permissions)
    # attach when the item is committed to available, not at creation. While the
    # CURRENT status is draft, anyone with edit_inventory finishes authoring the
    # item freely; the status is read under the item lock on every patch, so an edit
    # landing after another user commits the item is gated like any available item.
    _proj = await get_item_projection(session, company_id, entity_id, lock=True)
    _is_draft = _status_of(_proj) == "draft"
    # Cost fields are gated by set_inventory_prices, not by the schema role floor:
    # a granted operator edits cost, an ungranted manager still cannot.
    restricted -= COST_ITEM_KEYS
    changed_keys = set(payload.fields_changed.keys())
    reject_system_item_fields(dict.fromkeys(
        (changed_keys - {"attributes"}) | _changed_attribute_keys(_proj.state, payload.fields_changed)))
    _price_lists, _base_name, _ = await get_price_config(session, company_id)
    _price_changes = {k for k in changed_keys | _changed_attribute_keys(_proj.state, payload.fields_changed) if is_price_item_key(k, _price_lists)}
    if draft_cost_carveout(_is_draft, role, settings):
        _price_changes -= COST_ITEM_KEYS
    reject_price_change(_price_changes, role, settings)
    # Amount fields (quantity/weight/pieces/gross_weight) and the sell unit are
    # gated by edit_inventory_amounts, mirroring the cost gate above. sell_by is
    # included because changing it rewrites quantity, so it carries the same
    # authority; the gate fires only on a real change (blocked = changed & restricted).
    restricted -= AMOUNT_EDIT_GATED_KEYS
    if not _is_draft and not role_has_permission(settings, role, "edit_inventory_amounts"):
        restricted |= AMOUNT_EDIT_GATED_KEYS
    if "status" in changed_keys:
        _new_status = status_value((payload.fields_changed["status"] or {}).get("new"))
        payload.fields_changed["status"] = {**(payload.fields_changed["status"] or {}), "new": _new_status}
        await reject_draft_status_change_via_generic_path(session, company_id, entity_id, _new_status)
        await assert_status_change_allowed(session, company_id, entity_id, _new_status, role, settings)
    blocked = changed_keys & restricted
    if blocked:
        raise HTTPException(status_code=403, detail=catalog_refusal(
            "inventory.err_fields_restricted",
            fields=", ".join(_field_name(k, _price_lists) for k in sorted(blocked))))

    # Derived price lists are computed from the base price list; their keys are never stored.
    # Both the conventional key ("trade_price") and the raw list name ("Trade") are blocked:
    # resolve_price honors a direct-name key first, so storing one would shadow the formula.
    _derived = derived_price_keys(_price_lists)
    derived_blocked = {k for k in changed_keys if k in _derived or price_key(k) in _derived}
    if derived_blocked:
        raise HTTPException(
            status_code=422,
            detail=catalog_refusal("inventory.err_price_derived",
                     lists=", ".join(_field_name(k, _price_lists) for k in sorted(derived_blocked)),
                     base=price_list_label(_base_name)),
        )

    # Normalize "clear" gestures: an empty-string new value means "unset the field" -> None (issue #202).
    # Without this, an optional field can't be returned to None — barcode rejects "" (digit check), cost
    # crashes on float(""), and prices/category/text store "" instead of clearing. Required fields keep
    # their own handling. The projection handler then removes the key when new is None.
    _CLEAR_PROTECTED = {"name", "sell_by", "quantity"}
    for _f, _fc in payload.fields_changed.items():
        if _f not in _CLEAR_PROTECTED and isinstance(_fc, dict) and _fc.get("new") == "":
            _fc["new"] = None

    # Prices, amounts and numeric fields must be numbers: a non-numeric value stored on a base
    # list would make every derived read treat that item as unpriced, and NaN/Infinity break the
    # Decimal arithmetic downstream. A number sent as text is read by money's one reader (so
    # "12_50" or "1e3" is refused, never read as another figure) and kept as the float it states.
    from celerp.schemas.numbers import _as_typed
    _numeric_fields = AMOUNT_ITEM_KEYS | {f["key"] for f in field_schema if f.get("type") in NUMERIC_SCHEMA_TYPES}
    for _f, _fc in payload.fields_changed.items():
        if (_f in _numeric_fields or is_price_item_key(_f, _price_lists)) and isinstance(_fc, dict):
            _new = _fc.get("new")
            if isinstance(_new, str):
                try:
                    _new = _fc["new"] = _as_typed(_new)
                except ValueError:
                    _new = ""
            if _new is not None and to_float(_new, tolerant=True) is None:
                raise HTTPException(status_code=422, detail=catalog_refusal("inventory.err_price_not_number",
                                                              field=_field_name(_f, _price_lists)))
    # Each price the edit sets, top level or inside attributes, is held to money's storage check
    # by the one gate every item writer passes (price_keys_in).
    _new_attrs = (payload.fields_changed.get("attributes") or {}).get("new")
    price_keys_in({**{_f: (_fc or {}).get("new") for _f, _fc in payload.fields_changed.items() if _f != "attributes"},
                   "attributes": {k: _new_attrs.get(k) for k in _changed_attribute_keys(_proj.state, payload.fields_changed)}},
                  _price_lists)

    if INCOME_ACCOUNT_FIELD in changed_keys:
        _income_account = (payload.fields_changed[INCOME_ACCOUNT_FIELD] or {}).get("new")
        if _income_account is not None:
            await require_income_account(session, company_id, str(_income_account))
    if RECOGNIZE_FIELD in changed_keys:
        _require_recognize_flag((payload.fields_changed[RECOGNIZE_FIELD] or {}).get("new"))

    # A renamed SKU is held to the same rule as a created one: no comma (the OR operator).
    if "sku" in changed_keys:
        _validate_sku((payload.fields_changed["sku"] or {}).get("new"))

    if "location_id" in changed_keys:
        await _require_company_location(
            session, company_id, (payload.fields_changed["location_id"] or {}).get("new")
        )

    # Validate sell_by change
    if "sell_by" in changed_keys:
        new_sell_by = (payload.fields_changed["sell_by"] or {}).get("new")
        if new_sell_by:
            units = await _get_company_units(session, company_id)
            unit_map = {u["name"]: u for u in units}
            if new_sell_by not in unit_map:
                raise HTTPException(status_code=422, detail=catalog_refusal("inventory.err_unit_unknown", unit=new_sell_by))

    # Default Sell Qty is held to the item's unit: a new value when it is set, and a stored
    # number when the unit changes (refused, never rounded to fit).
    if changed_keys & {"default_sell_qty", "sell_by"}:
        row = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
        current = (row.state if row else None) or {}
        sell_by = (payload.fields_changed["sell_by"] or {}).get("new") if "sell_by" in changed_keys else current.get("sell_by")
        unit_map = {u["name"]: u for u in await _get_company_units(session, company_id)}
        if "default_sell_qty" in changed_keys:
            change = payload.fields_changed["default_sell_qty"] or {}
            payload.fields_changed["default_sell_qty"] = {
                **change, "new": validate_default_sell_qty(change.get("new"), sell_by, unit_map)}
        else:
            check_sell_qty_fits_unit(current.get("default_sell_qty"), sell_by, unit_map)

    # Amount fields are numbers of zero or more; a quantity is never cleared.
    for _amt in sorted(AMOUNT_ITEM_KEYS & changed_keys):
        check_amount(_amt, (payload.fields_changed[_amt] or {}).get("new"), _field_name, required=_amt == "quantity")

    # SKU uniqueness is intentionally NOT enforced on patch: `sku` is a product-type
    # that may repeat across physical lots (barcode/entity_id carry lot identity).

    # Validate barcode format if changing. Uniqueness is checked at the event boundary
    # under the company code-namespace lock (409 on conflict).
    if "barcode" in changed_keys:
        new_barcode = (payload.fields_changed["barcode"] or {}).get("new")
        if new_barcode is not None:
            try:
                validate_barcode(new_barcode)
            except Refused as exc:
                raise HTTPException(status_code=422, detail=exc.detail)

    # Validate gtin format if changing (a product identifier: format only, not unique).
    if "gtin" in changed_keys:
        _validate_gtin((payload.fields_changed["gtin"] or {}).get("new"))

    # Validate rfid_epc format if changing. It shares the physical-code namespace with
    # barcode; uniqueness is checked at the event boundary on the canonicalized value.
    if "rfid_epc" in changed_keys:
        new_epc = (payload.fields_changed["rfid_epc"] or {}).get("new")
        if new_epc is not None:
            _validate_rfid_epc(new_epc)

    # Validate inventory_type if changing
    if "inventory_type" in changed_keys:
        new_inv_type = (payload.fields_changed["inventory_type"] or {}).get("new")
        if new_inv_type not in VALID_INVENTORY_TYPES:
            raise HTTPException(status_code=422, detail=inventory_type_refused())

    # Validate landed_cost_kind if changing
    if "landed_cost_kind" in changed_keys:
        new_kind = (payload.fields_changed["landed_cost_kind"] or {}).get("new")
        if new_kind is not None and new_kind not in LANDED_COST_KINDS:
            raise HTTPException(status_code=422, detail=_landed_cost_kind_refused())

    # The sell unit and quantity this edit leaves the item with, resolved once from the stored
    # item and the fields sent; weight, weight_unit and pieces follow from them.
    _stored = _proj.state or {}
    _unit_map = {u["name"]: u for u in await _get_company_units(session, company_id)}
    _sent = {k: (fc or {}).get("new") for k, fc in payload.fields_changed.items()}
    for _f, _new in amounts_to_write(_stored, _sent, resolve_item_amounts(_stored, _sent, _unit_map, _field_name)).items():
        _old = (_stored.get("attributes") or {}).get("pieces") if _f == "pieces" else _stored.get(_f)
        payload.fields_changed[_f] = {"old": _old, "new": _new}

    if "sku" in changed_keys:
        from celerp_inventory.services import stamp_catalog_family_members
        await stamp_catalog_family_members(
            session, company_id, entity_id, actor_id=user.id, source="api"
        )

    event = dict(
        entity_id=entity_id,
        event_type="item.updated",
        data={**payload.model_dump(exclude_none=True, exclude={"expected_version"}),
              **(_kept((payload.fields_changed.get("status") or {}).get("new")) if "status" in changed_keys else {})},
        actor_id=user.id,
        source="api",
        idempotency_key=payload.idempotency_key or str(uuid.uuid4()),
    )
    messages = {"field_messages": _item_field_messages(payload.fields_changed, settings)}
    if changed_keys & COST_ITEM_KEYS:
        return {**await _restate_cost_or_409(session, company_id, expected_version=payload.expected_version, **event),
                **messages}
    entry = await emit_event(session, company_id=company_id, entity_type="item", location_id=None, metadata_={}, **event)
    await session.commit()
    return {"event_id": entry.id, **messages}


def _item_field_messages(fields_changed: dict, settings: dict) -> dict[str, str]:
    """The country pack's message per changed item field that breaks its rule (the commodity
    code digit count, a pack item field's type, pattern or module check); the value saves."""
    from celerp.localization.pack_fields import hs_code_message, pack_field_messages

    values = {k: (fc or {}).get("new") for k, fc in fields_changed.items() if k != "attributes"}
    values |= (fields_changed.get("attributes") or {}).get("new") or {}
    out = pack_field_messages("item", values, settings)
    if "hs_code" in fields_changed and (message := hs_code_message(values.get("hs_code"), settings)):
        out["hs_code"] = message
    return out


async def _restate_cost_or_409(session: AsyncSession, company_id, **event) -> dict:
    """Apply and commit a goods-cost change with its merge and COGS consequences (see
    restate_item_cost); returns the event id and what the change posted."""
    from celerp_inventory.services import CostRefused, CostRestatementConflict, cost_correction_notice, restate_item_cost
    try:
        entry = await restate_item_cost(session, company_id, **event)
    except (CostRestatementConflict, CostRefused) as exc:
        raise HTTPException(status_code=409, detail=exc.detail)
    notice = await cost_correction_notice(session, company_id, entry)
    await session.commit()
    return {"event_id": entry.id, "cost_correction": notice}


class BulkStatusBody(BaseModel):
    entity_ids: list[str]
    status: str

    @field_validator("status")
    @classmethod
    def _stored(cls, value: str) -> str:
        return status_value(value)


class BulkTransferBody(BaseModel):
    entity_ids: list[str]
    to_location_id: uuid.UUID


class BulkDeleteBody(BaseModel):
    entity_ids: list[str]
    # Sent by the demo list's Delete: delete only the ids that are still untouched
    # samples now, so a sample edited or used since the list was shown is kept.
    untouched_samples_only: bool = False


@router.post("/bulk/status", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory", "x-celerp-agent-selection": "entity_ids", "x-celerp-agent-bulk-of": "POST /items/{entity_id}/status", "x-celerp-agent-result-permissions": ["revert_items_to_draft"]}, summary="Set the status of several inventory items at once.")
async def bulk_set_status(payload: BulkStatusBody, company_id=Depends(get_current_company_id), _: None = require_permission("adjust_inventory"), user=Depends(get_current_user), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), session: AsyncSession = Depends(get_session)) -> dict:
    if not payload.entity_ids:
        raise HTTPException(status_code=422, detail=t("inventory.err_none_selected"))
    # Locked, then validated per item BEFORE any event is emitted: one blocked item
    # rejects the whole bulk with the reason, nothing is half-applied (the session
    # never commits).
    await _lock_selected_items(session, company_id, payload.entity_ids)
    for entity_id in payload.entity_ids:
        await reject_draft_status_change_via_generic_path(session, company_id, entity_id, payload.status)
        await assert_status_change_allowed(session, company_id, entity_id, payload.status, role, settings)
    event_ids = []
    for entity_id in payload.entity_ids:
        entry = await emit_event(
            session,
            company_id=company_id,
            entity_id=entity_id,
            entity_type="item",
            event_type="item.status.set",
            data={"new_status": payload.status, **_kept(payload.status)},
            actor_id=user.id,
            location_id=None,
            source="api",
            idempotency_key=str(uuid.uuid4()),
            metadata_={},
        )
        event_ids.append(entry.id)
    await session.commit()
    return {"updated": len(event_ids), "event_ids": event_ids}


class MakeAvailableBody(BaseModel):
    entity_ids: list[str]


class RevertToDraftBody(BaseModel):
    entity_ids: list[str]
    reason: str | None = None


@router.post("/bulk/make-available", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory", "x-celerp-agent-selection": "entity_ids"}, summary="Put several draft items into stock as available at once.")
async def bulk_make_available(payload: MakeAvailableBody, company_id=Depends(get_current_company_id), _: None = require_permission("edit_inventory"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    """Commit one or more drafts into stock. Same authority as authoring the draft (edit_inventory) - no extra permission.

    Every selected lot is locked before any is checked, so a second request for the same
    lots waits for this one and then finds them available: already available is a no-op,
    and only the drafts actually moved are returned."""
    if not payload.entity_ids:
        raise HTTPException(status_code=422, detail=t("inventory.err_none_selected"))
    rows = await _lock_selected_items(session, company_id, payload.entity_ids)
    for entity_id in payload.entity_ids:
        await assert_make_available_allowed(session, company_id, entity_id)
    at = datetime.now(timezone.utc).isoformat()  # one business day for the whole move
    event_ids = []
    for entity_id in payload.entity_ids:
        if not _row_is_draft(rows[entity_id]):
            continue
        entry = await emit_event(
            session,
            company_id=company_id,
            entity_id=entity_id,
            entity_type="item",
            event_type="item.status.set",
            data={"new_status": "available", "ts": at},
            actor_id=user.id,
            location_id=None,
            source="api",
            idempotency_key=str(uuid.uuid4()),
            metadata_={},
        )
        event_ids.append(entry.id)
    await session.commit()
    return {"updated": len(event_ids), "event_ids": event_ids}


@router.post("/bulk/revert-to-draft", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory", "x-celerp-agent-selection": "entity_ids", "x-celerp-agent-result-permissions": ["revert_items_to_draft"]}, summary="Put several available items back to draft at once.")
async def bulk_revert_to_draft(payload: RevertToDraftBody, company_id=Depends(get_current_company_id), _: None = require_permission("edit_inventory"), user=Depends(get_current_user), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), session: AsyncSession = Depends(get_session)) -> dict:
    """assert_status_change_allowed does the real gating (revert_items_to_draft + clean history),
    on lots locked before any is checked: a fulfilment or reservation that reached a lot
    first is seen, and a second request for the same lots finds them drafts already, a
    no-op. Only the lots actually returned to draft are returned."""
    if not payload.entity_ids:
        raise HTTPException(status_code=422, detail=t("inventory.err_none_selected"))
    rows = await _lock_selected_items(session, company_id, payload.entity_ids)
    for entity_id in payload.entity_ids:
        await assert_status_change_allowed(session, company_id, entity_id, "draft", role, settings)
    at = datetime.now(timezone.utc).isoformat()  # one business day for the whole move
    event_ids = []
    for entity_id in payload.entity_ids:
        if _row_is_draft(rows[entity_id]):
            continue
        entry = await emit_event(
            session,
            company_id=company_id,
            entity_id=entity_id,
            entity_type="item",
            event_type="item.status.set",
            data={"new_status": "draft", "reason": payload.reason, "ts": at},
            actor_id=user.id,
            location_id=None,
            source="api",
            idempotency_key=str(uuid.uuid4()),
            metadata_={},
        )
        event_ids.append(entry.id)
    await session.commit()
    return {"updated": len(event_ids), "event_ids": event_ids}


async def _lock_selected_items(session: AsyncSession, company_id, entity_ids: list[str]) -> dict[str, Projection]:
    """Lock every selected item before any is checked; an id that is not an item is 404."""
    rows = await lock_projections(session, company_id, entity_ids)
    missing = sorted({e for e in entity_ids if e not in rows or rows[e].entity_type != "item"})
    if missing:
        raise HTTPException(status_code=404, detail=t("inventory.err_items_not_found"))
    return rows


def _row_is_draft(row: Projection) -> bool:
    return is_draft(row.state or {})


async def _build_transfer_data(session, company_id, entity_id: str, to_location_id, loc_map: dict | None = None) -> dict:
    """item.transferred payload with from/to ids + resolved names for 'from -> to' history.

    The source location is the item's current ``location_id`` (read before the event lands).
    ``loc_map`` (id -> name) can be passed to avoid re-querying in a bulk loop.
    """
    from celerp.models.company import Location
    if loc_map is None:
        loc_rows = (await session.execute(select(Location).where(Location.company_id == company_id))).scalars().all()
        loc_map = {str(r.id): r.name for r in loc_rows}
    proj = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
    raw_from = proj.state.get("location_id") if proj else None
    from_id = str(raw_from) if raw_from else None
    to_id = str(to_location_id)
    return {
        "to_location_id": to_id,
        "to_location_name": loc_map.get(to_id),
        "from_location_id": from_id,
        "from_location_name": loc_map.get(from_id) if from_id else None,
    }


@router.post("/bulk/transfer", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory", "x-celerp-agent-selection": "entity_ids", "x-celerp-agent-bulk-of": "POST /items/{entity_id}/transfer"}, summary="Move several inventory items to another location at once.")
async def bulk_transfer(payload: BulkTransferBody, company_id=Depends(get_current_company_id), _: None = require_permission("edit_inventory"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    if not payload.entity_ids:
        raise HTTPException(status_code=422, detail=t("inventory.err_none_selected"))
    await _lock_selected_items(session, company_id, payload.entity_ids)
    from celerp.models.company import Location
    loc_rows = (await session.execute(select(Location).where(Location.company_id == company_id))).scalars().all()
    loc_map = {str(r.id): r.name for r in loc_rows}
    event_ids, refused = [], []
    for entity_id in payload.entity_ids:
        data = await _build_transfer_data(session, company_id, entity_id, payload.to_location_id, loc_map)
        try:
            entry = await emit_event(
                session,
                company_id=company_id,
                entity_id=entity_id,
                entity_type="item",
                event_type="item.transferred",
                data=data,
                actor_id=user.id,
                location_id=payload.to_location_id,
                source="api",
                idempotency_key=str(uuid.uuid4()),
                metadata_={},
            )
        except HTTPException as exc:
            # A lot whose own state refuses the move (409: one held by a memo) is that row's
            # answer, with nothing of it stored, and the other lots move. A request the server
            # cannot carry out at all (a location of another company) refuses the whole move.
            if exc.status_code != 409:
                raise
            refused.append({"entity_id": entity_id, "detail": exc.detail})
            continue
        event_ids.append(entry.id)
    await session.commit()
    return {"updated": len(event_ids), "event_ids": event_ids, "refused": refused}


@router.post("/bulk/delete", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory", "x-celerp-agent-selection": "entity_ids"}, summary="Delete several draft items at once.")
async def bulk_delete(payload: BulkDeleteBody, company_id=Depends(get_current_company_id), _: None = require_permission("adjust_inventory"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    """Delete drafts that were a mistake. Every selected item must be a draft (or already
    deleted) that never became stock; otherwise nothing is deleted and the answer names the
    items and the actions that fit them instead. A draft nothing else mentions and holding
    no file is erased without a trace; any other moves to Deleted, so the records naming it
    still read, and Restore brings it back. Either way it leaves every import that listed
    it. The answer says what happened to each item. With ``untouched_samples_only`` the
    selection is sample items instead: those still untouched are removed with their sample
    stock, and the rest are kept."""
    if not payload.entity_ids:
        raise HTTPException(status_code=422, detail=t("inventory.err_none_selected"))
    rows = await _lock_selected_items(session, company_id, payload.entity_ids)
    if payload.untouched_samples_only:
        # Checked under the item locks taken above, so an edit either committed first
        # (the item is kept) or waits and finds the item gone.
        from celerp.services.demo import delete_demo_items, untouched_demo_item_ids
        untouched = set(await untouched_demo_item_ids(session, company_id))
        removable = [eid for eid in rows if eid in untouched]
        await delete_demo_items(session, company_id, removable)
        await session.commit()
        return {"deleted": len(removable), "kept": len(rows) - len(removable)}
    blocked = await _not_deletable(session, company_id, rows)
    if blocked:
        skus = ", ".join(sorted(str((rows[e].state or {}).get("sku") or e) for e in blocked))
        raise HTTPException(status_code=409, detail=(
            t("inventory.err_nothing_was_deleted_only_draft_never", skus=skus)))
    files = await holding_files(session, company_id, rows)
    # An item kept as Deleted still names what it names (a sub-assembly's recipe names
    # its parts), so whatever it names in the selection is kept with it.
    named: dict[str, list[str]] = {}
    while True:
        found = await referrers(session, company_id, [e for e in rows if e not in named and e not in files])
        if not found:
            break
        named.update(found)
    await release_from_imports(session, company_id, rows)
    at = datetime.now(timezone.utc).isoformat()
    for eid in sorted(set(named) | files):
        if (rows[eid].state or {}).get("status") != DELETED:
            await emit_event(session, company_id=company_id, entity_id=eid, entity_type="item",
                             event_type="item.status.set", data={"new_status": DELETED, "ts": at},
                             actor_id=user.id, location_id=None, source="api",
                             idempotency_key=str(uuid.uuid4()), metadata_={})
    erased = [e for e in rows if e not in named and e not in files]
    await erase_items(session, company_id, erased)
    await session.commit()
    return {"deleted": len(erased), "moved_to_deleted": len(rows) - len(erased), "items": [
        {"entity_id": e, "sku": (rows[e].state or {}).get("sku") or "",
         "outcome": "deleted" if e in erased else "moved_to_deleted",
         "referenced_by": named.get(e, []), "has_files": e in files} for e in rows]}


async def _not_deletable(session: AsyncSession, company_id, rows: dict[str, Projection]) -> set[str]:
    """The selected items that are not a draft mistake: anything not a draft (or already
    deleted) now, one with an inventory account, and one that was ever stock or circulated
    (lot_origin.ever_became_stock)."""
    from celerp.models.ledger import LedgerEntry

    blocked = {e for e, row in rows.items()
               if _status_of(row) not in _UNCOMMITTED_STATUSES or (row.state or {}).get(LOT_ACCOUNT_FIELD)}
    history: dict[str, list] = {e: [] for e in rows}
    for eid, event_type, data in (await session.execute(
            select(LedgerEntry.entity_id, LedgerEntry.event_type, LedgerEntry.data).where(
                LedgerEntry.company_id == company_id, LedgerEntry.entity_id.in_(list(rows))))).all():
        history[eid].append((event_type, data))
    return blocked | {e for e, events in history.items() if ever_became_stock(events)}


class RestoreDeletedBody(BaseModel):
    entity_ids: list[str]


@router.post("/bulk/restore-deleted", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory", "x-celerp-agent-selection": "entity_ids"}, summary="Bring several deleted items back as drafts at once.")
async def bulk_restore_deleted(payload: RestoreDeletedBody, company_id=Depends(get_current_company_id), _: None = require_permission("adjust_inventory"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    """Undo a Delete that moved items to Deleted: each comes back as the draft it was.
    Every selected item must be deleted; otherwise nothing is restored and the answer names
    the items that are not."""
    if not payload.entity_ids:
        raise HTTPException(status_code=422, detail=t("inventory.err_none_selected"))
    rows = await _lock_selected_items(session, company_id, payload.entity_ids)
    live = sorted(str((row.state or {}).get("sku") or e) for e, row in rows.items() if _status_of(row) != DELETED)
    if live:
        raise HTTPException(status_code=409, detail=refusal(
            "inventory.restore_nothing_to_restore",
            f"Nothing was restored. These items are not deleted: {', '.join(live)}.",
            items=", ".join(live)))
    at = datetime.now(timezone.utc).isoformat()
    for eid in rows:
        await emit_event(session, company_id=company_id, entity_id=eid, entity_type="item",
                         event_type="item.status.set", data={"new_status": "draft", "ts": at},
                         actor_id=user.id, location_id=None, source="api",
                         idempotency_key=str(uuid.uuid4()), metadata_={})
    await session.commit()
    return {"restored": len(rows)}


class BulkExpireBody(BaseModel):
    entity_ids: list[str]


@router.post("/bulk/expire", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory", "x-celerp-agent-selection": "entity_ids", "x-celerp-agent-bulk-of": "POST /items/{entity_id}/expire"}, summary="Mark several inventory items as expired at once.")
async def bulk_expire(payload: BulkExpireBody, company_id=Depends(get_current_company_id), _: None = require_permission("adjust_inventory"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    if not payload.entity_ids:
        raise HTTPException(status_code=422, detail=t("inventory.err_none_selected"))
    await _lock_selected_items(session, company_id, payload.entity_ids)
    for eid in payload.entity_ids:
        await assert_expirable(session, company_id, eid)
    for eid in payload.entity_ids:
        await emit_event(
            session,
            company_id=company_id,
            entity_id=eid,
            entity_type="item",
            event_type="item.expired",
            data=_kept("expired"),
            actor_id=user.id,
            location_id=None,
            source="api",
            idempotency_key=str(uuid.uuid4()),
            metadata_={},
        )
    await session.commit()
    return {"expired": len(payload.entity_ids)}



@router.post("/{entity_id}/transfer", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory", "x-celerp-agent-key": "idempotency_key"}, summary="Move an inventory item to another location.")
async def transfer_item(entity_id: str, payload: TransferBody, company_id=Depends(get_current_company_id), _: None = require_permission("edit_inventory"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="item",
        event_type="item.transferred",
        data=await _build_transfer_data(session, company_id, entity_id, payload.to_location_id),
        actor_id=user.id,
        location_id=payload.to_location_id,
        source="api",
        idempotency_key=payload.idempotency_key or str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id}


@router.get("/{entity_id}/split-preview", dependencies=[require_permission("view_inventory")], openapi_extra={"x-celerp-agent": True}, summary="Show what splitting an inventory item into smaller lots would produce, before anything is changed.")
async def split_preview(
    entity_id: str,
    child_sku: str | None = None,
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    parent = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
    if parent is None or not is_item_available(parent.state):
        raise HTTPException(status_code=404, detail=t("inventory.err_split_not_in_stock"))

    parent_qty = float(parent.state.get("quantity") or 0)
    if parent_qty <= 0:
        raise HTTPException(status_code=422, detail=t("inventory.err_split_nothing_left"))

    parent_sku = parent.state.get("sku", "")
    parent_sell_by = parent.state.get("sell_by") or "piece"
    parent_pieces = _read_pieces(parent.state)

    units = await read_company_units(session, company_id)
    unit_map = {u["name"]: u for u in units}
    unit_cfg = unit_map.get(parent_sell_by) or {}
    decimals = unit_cfg.get("decimals", 0)
    sell_by_label = unit_cfg.get("label", parent_sell_by)
    parent_weight = _parent_net_weight(parent.state, unit_map)

    # Sold by a weight unit, the weight unit IS the sell_by (a stored one can be stale).
    parent_weight_unit = item_net_weight(parent.state, unit_map)[1] or "gram"
    weight_unit_cfg = unit_map.get(parent_weight_unit) or {}
    weight_decimals = weight_unit_cfg.get("decimals", 2)

    if not child_sku:
        # Child keeps the parent SKU (same product; distinct lot by barcode/entity_id).
        child_sku = parent_sku

    weight_unit_names = [u["name"] for u in units if u.get("unit_type") == "weight"]

    result: dict = {
        "parent_sku": parent_sku,
        "parent_name": parent.state.get("name", parent_sku),
        "parent_qty": parent_qty,
        "child_sku": child_sku,
        "sell_by": parent_sell_by,
        "sell_by_label": sell_by_label,
        "sell_by_type": "weight" if is_weight_unit(parent_sell_by, unit_map) else ("pieces" if is_pieces_unit(parent_sell_by, unit_map) else "other"),
        "weight_unit": parent_weight_unit,
        "weight_unit_label": weight_unit_cfg.get("label", parent_weight_unit),
        "unit_decimals": decimals,
        "weight_decimals": weight_decimals,
        "has_weight": parent_weight is not None,
        "has_pieces": parent_pieces is not None,
        "cannot_split": not splitting_allowed(parent.state) or (decimals == 0 and parent_qty <= 1),
        "weight_unit_names": weight_unit_names,
    }

    if not splitting_allowed(parent.state):
        result["reason"] = t("inventory.err_allow_splitting_set_no_item_change")
    if parent_weight is not None:
        result["parent_weight"] = parent_weight
    if parent_pieces is not None:
        result["parent_pieces"] = int(parent_pieces)

    return result


_SPLIT_ID_NAMESPACE = uuid.UUID("3b8e2f61-4c7d-4a9e-b1f5-7d2c9e6a0b84")


def _split_request_digest(entity_id: str, payload: SplitBody) -> str:
    """What a split asks for. A retry under the same request key must ask for exactly this."""
    canonical = {"entity": entity_id, "children": [c.model_dump() for c in payload.children],
                 "mother_qty": payload.mother_qty, "mother_weight": payload.mother_weight}
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, default=str).encode()).hexdigest()


def _split_key_reused() -> dict:
    return refusal("items.split_key_reused",
                   "This request key was already used for a different action. Send the split again "
                   "without a key, or with a new one.")


@router.post("/{entity_id}/split", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-result-permissions": ["edit_inventory_amounts", "set_inventory_prices"]}, summary="Split an inventory item into smaller lots, each with its own quantity.")
async def split_item(entity_id: str, payload: SplitBody, company_id=Depends(get_current_company_id), _: None = require_permission("edit_inventory"), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    _price_lists = (await get_price_config(session, company_id))[0]
    for _child in payload.children:
        _validate_sku(_child.sku)
        reject_system_item_fields({"attributes": _child.attributes})
        reject_price_change(price_keys_in({"attributes": _child.attributes}, _price_lists), role, settings)
    request_digest = _split_request_digest(entity_id, payload)
    parent = (await _lock_items_for_physical_mutation(session, company_id, [entity_id])).get(entity_id)
    if payload.idempotency_key:
        # A repeat delivery of a split that already happened gets its result again. Read
        # under the item lock, so a delivery still in flight finishes first.
        replay = await find_event_by_idempotency(session, company_id, payload.idempotency_key)
        if replay is not None:
            if (replay.event_type != "item.split" or replay.entity_id != entity_id
                    or (replay.metadata_ or {}).get("split_request") != request_digest):
                raise HTTPException(status_code=409, detail=_split_key_reused())
            return {"event_id": replay.id, "children": [
                {"id": eid, "sku": sku} for eid, sku in zip(replay.data["child_ids"], replay.data["child_skus"])],
                "notices": (replay.metadata_ or {}).get("notices") or []}
    # Every record the split writes is keyed from the request key, so the key covers the whole split.
    split_key = payload.idempotency_key or str(uuid.uuid4())
    if parent is None or not is_item_available(parent.state):
        raise HTTPException(status_code=404, detail=t("inventory.err_item_unavailable"))

    # Block splitting only when explicitly disabled. A missing/None value
    # (e.g. older imports that never set the field) is treated as splittable.
    if not splitting_allowed(parent.state):
        raise HTTPException(
            status_code=422,
            detail=t("inventory.err_allow_splitting_set_no_item_change"),
        )

    parent_qty = float(parent.state.get("quantity") or 0)
    parent_sell_by = parent.state.get("sell_by") or "piece"
    parent_location_id = parent.state.get("location_id")
    parent_attrs = dict(parent.state.get("attributes") or {})

    # Price fields to preserve on children via pricing events (cost is carved below)
    parent_prices = {k: parent.state[k] for k in parent.state if k.endswith("_price") and parent.state[k] is not None and k != "cost_price"}

    units = await _get_company_units(session, company_id)
    unit_map = {u["name"]: u for u in units}
    unit_cfg = unit_map.get(parent_sell_by)
    decimals = unit_cfg["decimals"] if unit_cfg else 0

    # Pieces are PARTITIONED across a split, never copied wholesale (issue #223):
    # a child gets pieces only from an explicit per-child count, or, for a
    # piece-unit item, its own quantity. Never inherited from the mother.
    parent_is_pieces_unit = is_pieces_unit(parent_sell_by, unit_map)
    parent_attrs_wo_pieces = {k: v for k, v in parent_attrs.items() if k != "pieces"}

    parent_weight = _parent_net_weight(parent.state, unit_map)
    parent_is_weight_unit = is_weight_unit(parent_sell_by, unit_map)
    # Sold by a weight unit, the mother's weight IS her quantity: a measured mother weight
    # is the mother quantity (a count when it differs from what the split leaves), and a
    # different mother quantity sent with it is refused naming the weight.
    mother_qty = payload.mother_qty
    if parent_is_weight_unit and payload.mother_weight is not None:
        if mother_qty is not None:
            weight_refusal = net_weight_refusal({"weight": payload.mother_weight},
                                                {**parent.state, "quantity": mother_qty}, unit_map, _field_name)
            if weight_refusal:
                raise HTTPException(status_code=422, detail=weight_refusal)
        mother_qty = payload.mother_weight
    parent_weight_unit = item_net_weight(parent.state, unit_map)[1] or "gram"
    weight_unit_cfg = unit_map.get(parent_weight_unit) or {}
    weight_decimals = weight_unit_cfg.get("decimals", 2)

    def _child_weight(c) -> float | None:
        return c.weight if c.weight is not None else c.quantity if parent_is_weight_unit else None

    children = payload.children
    if len(children) < 1:
        raise HTTPException(status_code=422, detail=t("inventory.err_split_no_children"))

    # Validate each child quantity and weight
    for child in children:
        if child.quantity <= 0:
            raise HTTPException(status_code=422, detail=t("inv.split_quantity_must_be_greater_than_0"))
        validate_quantity(child.quantity, decimals)
        if child.weight is not None and child.weight < 0:
            raise HTTPException(status_code=422, detail=t("inventory.err_split_weight_negative"))
        # A weight-sold child stores its quantity as its weight: a different typed weight
        # is refused naming it (units.net_weight_refusal), never dropped.
        weight_refusal = net_weight_refusal({"weight": child.weight}, {**parent.state, "quantity": child.quantity},
                                            unit_map, _field_name)
        if weight_refusal:
            raise HTTPException(status_code=422, detail=weight_refusal)
        # Goods weigh something: the split form's untouched 0 says the child was not weighed.
        if child.weight == 0:
            child.weight = None

    # Validate total <= parent qty (100% consumption allowed - parent will be archived)
    total_child_qty = sum(c.quantity for c in children)
    if round(total_child_qty, 10) > round(parent_qty, 10):
        raise HTTPException(
            status_code=422,
            detail=t("inventory.err_split_qty_over", total=f"{total_child_qty:g}", available=f"{parent_qty:g}"),
        )
    total_child_weight = sum(w for c in children if (w := _child_weight(c)) is not None)
    if parent_weight is not None and round(total_child_weight, 10) > round(parent_weight, 10):
        raise HTTPException(
            status_code=422,
            detail=t("inventory.err_split_weight_over", total=f"{total_child_weight:g}",
                     available=f"{parent_weight:g}", unit=parent_weight_unit),
        )
    # What the mother weighs once every child is weighed. With one unweighed it is unknown until
    # she is weighed, and a mother weight that leaves that child none is a sum, not a
    # measurement.
    derived_mother_weight: float | None = None
    mother_weight = payload.mother_weight
    if parent_weight is not None:
        rest = round(parent_weight - total_child_weight, weight_decimals)
        if all(_child_weight(c) is not None for c in children):
            derived_mother_weight = rest
        elif mother_weight is not None and round(mother_weight, weight_decimals) == rest:
            mother_weight = None
    # Normalise: top-level pieces field → attributes so all downstream reads are uniform
    # A child's count is stored as the whole count conservation reads (_to_int_pieces).
    for child in children:
        if child.pieces is not None:
            child.attributes = {**child.attributes, "pieces": child.pieces}
        if child.attributes.get("pieces") is not None:
            child.attributes = {**child.attributes, "pieces": _to_int_pieces(child.attributes["pieces"])}
            if child.attributes["pieces"] < 0:
                raise HTTPException(status_code=422, detail=catalog_refusal("inventory.split_pieces_not_whole"))

    # Pieces conservation: if parent has pieces, validate and compute mother
    _pieces_float = _read_pieces(parent.state)
    parent_pieces: int | None = _to_int_pieces(_pieces_float) if _pieces_float is not None else None
    if parent_pieces is not None:
        total_child_pieces = sum(_to_int_pieces(c.attributes.get("pieces", 0)) for c in children)
        if total_child_pieces > parent_pieces:
            raise HTTPException(
                status_code=422,
                detail=t("inventory.err_split_pieces_over", total=total_child_pieces, available=parent_pieces),
            )

    # A split child is the SAME product as its parent, so it keeps the parent SKU unless
    # the caller explicitly names a different one — this is the single source of truth for
    # that rule (split_preview only *suggests* it; the UI sends no SKU). Lots are told apart
    # by their own unique barcode / entity_id; SKUs repeat across lots, so children may
    # share the parent's SKU and each other's — no uniqueness or parent-difference guard.
    parent_sku = parent.state.get("sku")
    child_skus = [c.sku or parent_sku for c in children]
    from celerp_inventory.services import normalize_sku, resolve_catalog_anchor_for_item
    catalog_anchor_id: str | None = None
    try:
        catalog_anchor_id = (
            await resolve_catalog_anchor_for_item(session, company_id, entity_id)
        ).entity_id
    except ValueError:
        pass

    # Create child items
    child_eids: list[str] = []
    child_qty_list: list[float] = []
    # Mint one fresh free barcode per child that did not supply its own. The hardened
    # allocator takes the code-namespace lock (held to commit) and skips any value already
    # held as a barcode OR rfid_epc, so a minted child barcode can never collide with an
    # existing physical tag. A caller-supplied child barcode is checked against the same
    # shared namespace at the event boundary (409 on conflict).
    _minted_barcodes = iter(
        await allocate_internal_codes(
            session, company_id, sum(1 for c in children if c.barcode is None)
        )
    )

    # Each child is carved off what the mother holds after the children before it
    # (carve_cost, the one division split_off_child uses): its goods and landed pools by
    # quantity, the mother keeping the difference, so the parts add back to the lot.
    from celerp.services.auto_je import company_currency
    from celerp_inventory.services import carve_cost, goods_basis
    currency = await company_currency(session, company_id)
    unknown = {GOODS_COST_UNKNOWN: True} if parent.state.get(GOODS_COST_UNKNOWN) else {}
    remaining = {"quantity": parent_qty, "cost_base": goods_basis(parent.state),
                 "landed_costs": dict(parent.state.get("landed_costs") or {}), **unknown}
    carves = []
    for c in children:
        carve = carve_cost(remaining, c.quantity, currency)
        carves.append(carve)
        remaining = {"quantity": round(parent_qty - sum(x.quantity for x in children[:len(carves)]), 10),
                     "cost_base": carve.rest_goods, "landed_costs": carve.rest_landed, **unknown}

    def _child_pieces(c) -> int | None:
        counted = c.quantity if parent_is_pieces_unit else c.attributes.get("pieces")
        return None if counted is None else _to_int_pieces(counted)

    def _less(quantity, taken, places: int = 10):
        """What is left of a measure: unknown once a part's is."""
        return None if quantity is None or taken is None else round(quantity - taken, places)

    # Per-child history descriptors with sequential mother deltas (one row per child).
    children_detail: list[dict] = []
    running_qty = parent_qty
    running_pieces = parent_pieces
    running_weight = parent_weight

    for i, child in enumerate(children):
        child_eid = f"item:{uuid.uuid5(_SPLIT_ID_NAMESPACE, f'{company_id}:{split_key}:{i}')}"
        child_eids.append(child_eid)
        child_qty_list.append(child.quantity)
        # Copy-all-then-override: inherit every parent field; reset only identity/qty/cost/status.
        child_data: dict = lot_fields(parent.state)
        if carves[i].part_landed:
            child_data["landed_costs"] = carves[i].part_landed
        # Pieces are never inherited from the mother: an explicit per-child count
        # (already merged into child.attributes) or, for a piece-unit item, the
        # child's own quantity. Otherwise the child carries no pieces.
        _child_attrs = {**parent_attrs_wo_pieces, **child.attributes}
        if parent_is_pieces_unit:
            _child_attrs["pieces"] = _to_int_pieces(child.quantity)
        child_data.update({
            "sku": child_skus[i],
            "name": parent.state.get("name", child_skus[i]),
            "quantity": child.quantity,
            "status": "available",
            "attributes": _child_attrs,
            "barcode": child.barcode if child.barcode is not None else next(_minted_barcodes),
        })
        if (
            catalog_anchor_id
            and normalize_sku(child_skus[i]) == normalize_sku(parent_sku)
        ):
            child_data["catalog_item_id"] = catalog_anchor_id
        else:
            child_data.pop("catalog_item_id", None)
        if child.weight is not None:
            child_data["weight"] = child.weight
        await emit_event(
            session,
            company_id=company_id,
            entity_id=child_eid,
            entity_type="item",
            event_type="item.created",
            data=child_data,
            actor_id=user.id,
            location_id=_parse_uuid(parent_location_id),
            source="api",
            idempotency_key=f"{split_key}:{i}:created",
            metadata_={"parent_id": entity_id},
        )

        # Origin marker on the child: "Split from <mother>" — the child's first history entry.
        ch_pieces = _child_pieces(child) if parent_pieces is not None else None
        ch_weight = _child_weight(child) if parent_weight is not None else None
        origin = await emit_event(
            session,
            company_id=company_id,
            entity_id=child_eid,
            entity_type="item",
            event_type="item.split_from",
            data={
                "parent_id": entity_id,
                "parent_sku": parent_sku or "",
                "qty": child.quantity,
                "pieces": ch_pieces,
                "weight": ch_weight,
            },
            actor_id=user.id,
            location_id=_parse_uuid(parent_location_id),
            source="api",
            idempotency_key=f"{split_key}:{i}:split_from",
            metadata_={"reason": "from_split"},
        )

        # Accumulate the mother's sequential delta for this child (one history row per child).
        detail: dict = {
            "child_id": child_eid,
            "child_sku": child.sku,
            "origin_event_id": origin.id,
            "qty_before": running_qty,
            "qty_after": round(running_qty - child.quantity, 10),
        }
        running_qty = detail["qty_after"]
        if parent_pieces is not None:
            detail["pieces_before"] = running_pieces
            running_pieces = _less(running_pieces, ch_pieces)
            detail["pieces_after"] = running_pieces
        if parent_weight is not None:
            detail["weight_before"] = running_weight
            running_weight = _less(running_weight, ch_weight, weight_decimals)
            detail["weight_after"] = running_weight
        if carves[i].rest_goods is not None:
            detail["cost_before"] = round_basis(
                money_total([carves[i].rest_goods, carves[i].part_goods,
                             *carves[i].rest_landed.values(), *carves[i].part_landed.values()]), refuse=False)
            detail["cost_after"] = round_basis(money_total([carves[i].rest_goods, *carves[i].rest_landed.values()]), refuse=False)
        children_detail.append(detail)

        # Preserve prices from parent via pricing events (excluding cost - carved below)
        for price_type, price_val in parent_prices.items():
            await emit_event(
                session,
                company_id=company_id,
                entity_id=child_eid,
                entity_type="item",
                event_type="item.pricing.set",
                data={"price_type": price_type, "new_price": price_val},
                actor_id=user.id,
                location_id=None,
                source="api",
                idempotency_key=f"{split_key}:{i}:price:{price_type}",
                metadata_={"reason": "from_split"},
            )
        # The child's goods cost; its landed pools came with item.created
        if carves[i].part_goods is not None:
            await emit_event(
                session,
                company_id=company_id,
                entity_id=child_eid,
                entity_type="item",
                event_type="item.pricing.set",
                data=carves[i].part_cost,
                actor_id=user.id,
                location_id=None,
                source="api",
                idempotency_key=f"{split_key}:{i}:cost",
                metadata_={"reason": "from_split"},
            )

    derived_parent_qty = round(parent_qty - total_child_qty, 10)
    # A hand-set mother amount (a re-weigh) that diverges from the server-derived
    # remainder is a gated amount edit (edit_inventory_amounts). An amount equal to
    # the remainder and the split itself stay on
    # edit_inventory, so an operator can always split without the amount permission.
    if mother_qty is not None:
        if mother_qty < 0:
            raise HTTPException(status_code=422, detail=t("inventory.err_remaining_qty_negative"))
        if round(mother_qty, 10) != derived_parent_qty and not role_has_permission(settings, role, "edit_inventory_amounts"):
            raise missing_permission("edit_inventory_amounts")
    if mother_weight is not None and not parent_is_weight_unit:
        if mother_weight < 0:
            raise HTTPException(status_code=422, detail=t("inventory.err_remaining_weight_negative"))
        if (derived_mother_weight is None or round(mother_weight, weight_decimals) != derived_mother_weight) and not role_has_permission(settings, role, "edit_inventory_amounts"):
            raise missing_permission("edit_inventory_amounts")
    # Clamp sub-epsilon residuals from float subtraction to an exact zero (a submitted
    # negative override was rejected above, never silently zeroed).
    derived_parent_qty = max(derived_parent_qty, 0.0)
    new_parent_qty = mother_qty if mother_qty is not None else derived_parent_qty
    # The mother keeps what the last carve left her at the derived remainder.
    mother: dict = {"new_qty": derived_parent_qty, "landed_costs": remaining["landed_costs"]}
    if remaining["cost_base"] is not None:
        mother["cost_base"] = remaining["cost_base"]
    await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="item",
        event_type="item.quantity.adjusted",
        data=mother,
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=f"{split_key}:mother",
        metadata_={"reason": "split_parent"},
    )
    if round(new_parent_qty, 10) != derived_parent_qty:
        # A re-weigh that finds more or fewer units than the split leaves is a stock count:
        # the same quantity and value change, journal and event as POST /items/{id}/adjust.
        await adjust_item_quantity(session, company_id, user.id, entity_id, {"new_qty": new_parent_qty},
                                   source="api", idempotency_key=f"{split_key}:count")

    # Apply mother parcel overrides: weight computed server-side, pieces computed server-side
    computed_mother_pieces: int | None = None
    clear_mother_pieces = False
    if parent_pieces is not None:
        if parent_is_pieces_unit:
            # Pieces track quantity for a piece-unit item.
            computed_mother_pieces = _to_int_pieces(new_parent_qty)
        elif all(_child_pieces(c) is not None for c in children):
            computed_mother_pieces = parent_pieces - total_child_pieces
        else:
            # A pile was not counted, so how the pieces divide is unknown.
            # Clear the mother's count rather than keeping the full total, which
            # would duplicate it against children that carry none (issue #223).
            clear_mother_pieces = True

    computed_mother_weight: float | None = None
    if parent_is_weight_unit:
        pass   # the quantity events above carry her weight (engine._seal_net_weight)
    elif mother_weight is not None:
        # User explicitly re-weighed the mother parcel — use that value directly.
        computed_mother_weight = round(mother_weight, weight_decimals)
    else:
        computed_mother_weight = derived_mother_weight
    # A child was not weighed, so neither side's weight is known: the lot shows none until it is.
    clear_mother_weight = parent_weight is not None and computed_mother_weight is None and not parent_is_weight_unit
    notices = [catalog_refusal("inventory.split_rest_unweighed", sku=parent_sku or "")] if (
        clear_mother_weight and new_parent_qty > 0) else []

    if clear_mother_weight or computed_mother_weight is not None or computed_mother_pieces is not None or clear_mother_pieces:
        fields_changed: dict[str, dict] = {}
        if clear_mother_weight or computed_mother_weight is not None:
            fields_changed["weight"] = {"old": parent.state.get("weight"), "new": computed_mother_weight}
        if computed_mother_pieces is not None or clear_mother_pieces:
            new_attrs = dict(parent_attrs)
            if clear_mother_pieces:
                new_attrs.pop("pieces", None)
            else:
                new_attrs["pieces"] = computed_mother_pieces
            fields_changed["attributes"] = {"old": parent_attrs, "new": new_attrs}
        await emit_event(
            session,
            company_id=company_id,
            entity_id=entity_id,
            entity_type="item",
            event_type="item.updated",
            data={"fields_changed": fields_changed},
            actor_id=user.id,
            location_id=None,
            source="api",
            idempotency_key=f"{split_key}:measures",
            metadata_={"reason": "split_parent"},
        )

    # If parent quantity is now 0, mark as archived (consumed by split)
    if new_parent_qty == 0:
        await emit_event(
            session,
            company_id=company_id,
            entity_id=entity_id,
            entity_type="item",
            event_type="item.status.set",
            data={"new_status": "archived"},
            actor_id=user.id,
            location_id=None,
            source="api",
            idempotency_key=f"{split_key}:archived",
            metadata_={"reason": "consumed_by_split"},
        )

    # Delta: weight expected to remain minus weight measured. Asserted only when a real
    # measurement exists (full consumption, measured 0, or an operator re-weigh) and
    # every child carries a weight; otherwise None (honest degradation, no false anomaly).
    if new_parent_qty == 0:
        measured_remaining: float | None = 0.0
    elif mother_weight is not None:
        measured_remaining = round(mother_weight, weight_decimals)
    else:
        measured_remaining = None
    if parent_weight is not None and measured_remaining is not None and all(c.weight is not None for c in payload.children):
        split_delta: float | None = round(parent_weight - total_child_weight - measured_remaining, weight_decimals)
    else:
        split_delta = None

    # Emit item.split for history
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="item",
        event_type="item.split",
        data={
            "child_ids": child_eids,
            "child_skus": child_skus,
            "quantities": child_qty_list,
            "parent_sku": parent_sku or "",
            "children_detail": children_detail,
            "delta": split_delta,
            "weight_unit": parent_weight_unit,
        },
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=split_key,
        metadata_={"split_request": request_digest, **({"notices": notices} if notices else {})},
    )

    await session.commit()
    return {
        "event_id": entry.id,
        "children": [{"id": eid, "sku": sku} for eid, sku in zip(child_eids, child_skus)],
        "notices": notices,
    }


async def split_off_child(session: AsyncSession, *, company_id, user_id, parent_proj: Projection,
                          child_qty: float, action: str, child_weight: float | None = None,
                          child_pieces: int | None = None,
                          child_cost_base: float | None = None,
                          landed_of: str | None = None,
                          landed_part: dict[str, float] | None = None,
                          reason: str | None = None) -> tuple[str, str]:
    """Split one child of ``child_qty`` off ``parent_proj`` -> ``(child_eid, child_sku)``.

    The child keeps the parent SKU (same product; a distinct lot by barcode / entity_id)
    and is the split-off portion; the mother keeps the remainder. The cost divides by
    carve_cost: goods by quantity unless ``child_cost_base`` names the child's share, and
    each landed pool by quantity (only bill ``landed_of``'s for goods going back to its
    supplier, and a pool named in ``landed_part`` by the amount named), the two sides always
    adding back to the whole.

    ``reason`` is what the user typed for it, kept in the lot's history.

    ``action`` names what the user is doing (a key of line_measures.splitting_off): a lot
    whose Allow Splitting is off refuses any part smaller than the whole with HTTP 409,
    before anything is written.

    Weight and pieces come only from the explicit args; the mother keeps ``parent - child``
    of each, and a part measuring more than its lot is refused. An omitted measure is
    unknown: the child carries none and the mother's becomes unknown too, since what is
    left cannot be worked out. A lot sold by weight (or by pieces) measures its quantity,
    on both sides, whatever figure it had stored.

    Invariants (raise ValueError if violated):
      - child_qty must not exceed the locked parent quantity, nor be finer than its unit
      - pieces are whole numbers
      - sell_by is a weight unit  -> child_weight equals child_qty
      - sell_by is a pieces unit  -> child_pieces equals child_qty

    Does NOT commit; the caller owns the transaction.
    """
    from celerp.services.line_measures import splitting_off
    from celerp.services.units import exceeds_precision
    from celerp.services.auto_je import company_currency
    from celerp_inventory.services import carve_cost

    # Lock and re-read the live parent projection before carving: split_off_child emits
    # the mother's new quantity as an ABSOLUTE value, so two concurrent carves of one
    # parcel must each base their decrement on the current committed quantity, not on a
    # snapshot read earlier. FOR UPDATE serializes them so the second decrements from the
    # first's result instead of overwriting it (lost update). Serializing the read alone
    # only fixes ordering; the capacity check just below is what stops a carve larger than
    # what is actually on hand, which is the other half of "no phantom stock".
    entity_id = parent_proj.entity_id
    parent = (await _lock_items_for_physical_mutation(session, company_id, [entity_id])).get(entity_id)
    if parent is None:
        raise ValueError("parent item no longer exists")
    parent_sku = parent.state.get("sku", "")
    parent_qty = float(parent.state.get("quantity") or 0)
    parent_attrs = dict(parent.state.get("attributes") or {})

    # --- validate against the locked quantity (no floor, no silent clamp) ---
    if round(child_qty - parent_qty, 10) > 0:
        raise ValueError(f"cannot split {child_qty:g} of {parent_qty:g} available")
    if not splitting_allowed(parent.state) and child_qty < parent_qty - 1e-9:
        raise HTTPException(status_code=409, detail=splitting_off(parent_sku, action))
    # The part becomes a new lot, so its quantity is a new figure: judged by the storage check
    # before anything is written, as every new figure is.
    to_stored_float(to_decimal(child_qty), what="label.quantity")
    if action in ("return", "write_off"):
        # The part leaves stock as soon as it is carved, so the mother must keep the goods
        # finalized invoices set aside: judged on the mother as the carve would leave it.
        from celerp.services.auto_je import refuse_stranding_set_aside
        await refuse_stranding_set_aside(session, company_id, entity_id, parent.state,
                                         {**parent.state, "quantity": parent_qty - child_qty})

    units = await _get_company_units(session, company_id)
    unit_map = {u["name"]: u for u in units}
    sell_by = parent.state.get("sell_by") or ""
    weight_type = is_weight_unit(sell_by, unit_map)
    pieces_type = is_pieces_unit(sell_by, unit_map)
    stored_weight = _read_float(parent.state, "weight")
    stored_pieces = _read_pieces(parent.state)
    # The quantity of a lot sold by a measure is that measure, so a stored figure that has
    # drifted from it, or is missing (an import, an older receipt), is carved from the quantity.
    parent_weight = parent_qty if weight_type else stored_weight
    parent_pieces = parent_qty if pieces_type and stored_pieces is not None else stored_pieces
    if sell_by in unit_map and exceeds_precision(child_qty, int(unit_map[sell_by].get("decimals") or 0)):
        raise Refused("inventory.split_too_precise", qty=f"{child_qty:g}", unit=sell_by)

    if weight_type and child_weight is None:
        child_weight = child_qty
    if pieces_type and child_pieces is None:
        child_pieces = child_qty

    if weight_type and child_weight is not None and abs(child_weight - child_qty) > 1e-9:
        raise ValueError("for weight-sold items child_weight must equal child_qty")
    if pieces_type and child_pieces is not None and abs(child_pieces - child_qty) > 1e-9:
        raise ValueError("for piece-sold items child_pieces must equal child_qty")
    ch_pieces = _to_int_pieces(child_pieces) if child_pieces is not None else None

    # What the mother keeps of each measure: the difference when both sides are known,
    # unknown when the part's is not. A part measuring more than its lot is refused.
    fields_changed: dict[str, dict] = {}
    weight_after: float | None = None
    if parent_weight is not None:
        if child_weight is not None:
            weight_after = round(parent_weight - child_weight, 10)
            if weight_after < 0:
                raise Refused("inventory.split_weight_exceeds_lot",
                                    weight=f"{child_weight:g}", lot_weight=f"{parent_weight:g}")
        if not weight_type:   # sold by a weight unit, the quantity event carries her weight (engine._seal_net_weight)
            fields_changed["weight"] = {"old": parent.state.get("weight"), "new": weight_after}
    pieces_after: int | None = None
    if parent_pieces is not None:
        if ch_pieces is not None:
            pieces_after = _to_int_pieces(parent_pieces) - ch_pieces
            if pieces_after < 0:
                raise Refused("inventory.split_pieces_exceeds_lot",
                                    pieces=ch_pieces, lot_pieces=f"{parent_pieces:g}")
        fields_changed["pieces"] = {"old": stored_pieces, "new": pieces_after}

    # The split child is the same product as the parent: it KEEPS the parent SKU and is
    # distinguished only by its own unique barcode / entity_id (SKUs repeat across lots).
    child_sku = parent_sku

    carve = carve_cost(parent.state, child_qty, await company_currency(session, company_id),
                       child_cost_base, landed_of, landed_part)

    parent_prices = {
        k: parent.state[k] for k in parent.state
        if k.endswith("_price") and parent.state[k] is not None and k != "cost_price"
    }

    # --- create the child ---
    child_eid = f"item:{uuid.uuid4()}"
    # Mint a fresh free barcode through the hardened allocator, which skips any value
    # already held as a barcode OR rfid_epc so this new physical lot never collides with
    # an existing tag.
    child_barcode = (await allocate_internal_codes(session, company_id))[0]
    child_attrs = dict(parent_attrs)
    if ch_pieces is not None:
        child_attrs["pieces"] = ch_pieces
    else:
        child_attrs.pop("pieces", None)
    child_data = lot_fields(parent.state)
    if carve.part_landed:
        child_data["landed_costs"] = carve.part_landed
    from celerp_inventory.services import (
        normalize_sku as _normalize_family_sku,
        resolve_catalog_anchor_for_item as _resolve_family_anchor,
    )
    try:
        _family_anchor = await _resolve_family_anchor(
            session, company_id, entity_id
        )
    except ValueError:
        _family_anchor = None
    child_data.update({
        "sku": child_sku,
        "name": parent.state.get("name", child_sku),
        "quantity": child_qty,
        "status": "available",
        "attributes": child_attrs,
        "barcode": child_barcode,
        # Resolve a possibly-unset parent default to a concrete bool: a None parent
        # (splittable by default) must not emit a None the item.created schema rejects.
        "allow_splitting": splitting_allowed(parent.state),
    })
    if (
        _family_anchor is not None
        and _normalize_family_sku((_family_anchor.state or {}).get("sku"))
        == _normalize_family_sku(child_sku)
    ):
        child_data["catalog_item_id"] = _family_anchor.entity_id
    else:
        child_data.pop("catalog_item_id", None)
    if child_weight is not None:
        child_data["weight"] = child_weight
    await emit_event(session, company_id=company_id, entity_id=child_eid, entity_type="item",
                     event_type="item.created", data=child_data, actor_id=user_id,
                     location_id=_parse_uuid(parent.state.get("location_id")), source="fulfill_split",
                     idempotency_key=str(uuid.uuid4()), metadata_={"parent_id": entity_id})
    # Origin marker on the child: "Split from <mother>" - the child's first history entry.
    origin = await emit_event(
        session, company_id=company_id, entity_id=child_eid, entity_type="item",
        event_type="item.split_from",
        data={"parent_id": entity_id, "parent_sku": parent_sku or "", "qty": child_qty,
              "pieces": ch_pieces if parent_pieces is not None else None,
              "weight": child_weight if parent_weight is not None else None},
        actor_id=user_id, location_id=_parse_uuid(parent.state.get("location_id")),
        source="fulfill_split", idempotency_key=str(uuid.uuid4()), metadata_={"reason": "from_split"})
    for price_type, price_val in parent_prices.items():
        await emit_event(session, company_id=company_id, entity_id=child_eid, entity_type="item",
                         event_type="item.pricing.set", data={"price_type": price_type, "new_price": price_val},
                         actor_id=user_id, location_id=None, source="fulfill_split",
                         idempotency_key=str(uuid.uuid4()), metadata_={"reason": "from_split"})
    if carve.part_goods is not None:
        await emit_event(session, company_id=company_id, entity_id=child_eid, entity_type="item",
                         event_type="item.pricing.set", data=carve.part_cost,
                         actor_id=user_id, location_id=None, source="fulfill_split",
                         idempotency_key=str(uuid.uuid4()), metadata_={"reason": "from_split"})

    # --- reduce the mother ---
    # The one change a memo may make to a lot it holds (engine._refuse_held_lot_change).
    carved = HeldLotCarve(entity_id, child_qty, child_weight, ch_pieces)
    new_parent_qty = round(parent_qty - child_qty, 10)
    adjusted: dict = {"new_qty": new_parent_qty, "landed_costs": carve.rest_landed}
    if carve.rest_goods is not None:
        adjusted["cost_base"] = carve.rest_goods
    await emit_event(session, company_id=company_id, entity_id=entity_id, entity_type="item",
                     event_type="item.quantity.adjusted", data=adjusted,
                     actor_id=user_id, location_id=None, source="fulfill_split",
                     idempotency_key=str(uuid.uuid4()), metadata_={"reason": "split_parent"},
                     held_lot_carve=carved)
    if fields_changed:
        await emit_event(session, company_id=company_id, entity_id=entity_id, entity_type="item",
                         event_type="item.updated", data={"fields_changed": fields_changed},
                         actor_id=user_id, location_id=None, source="fulfill_split",
                         idempotency_key=str(uuid.uuid4()), metadata_={"reason": "split_parent"},
                         held_lot_carve=carved)

    # history
    child_detail: dict = {
        "child_id": child_eid, "child_sku": child_sku, "origin_event_id": origin.id,
        "qty_before": parent_qty, "qty_after": new_parent_qty,
    }
    if parent_pieces is not None and ch_pieces is not None:
        child_detail["pieces_before"] = _to_int_pieces(parent_pieces)
        child_detail["pieces_after"] = pieces_after
    if parent_weight is not None and child_weight is not None:
        child_detail["weight_before"] = parent_weight
        child_detail["weight_after"] = weight_after
    if carve.rest_goods is not None:
        child_detail["cost_before"] = to_float(parent.state.get("cost_total") or 0)
        child_detail["cost_after"] = round_basis(money_total([carve.rest_goods, *carve.rest_landed.values()]), refuse=False)
    await emit_event(session, company_id=company_id, entity_id=entity_id, entity_type="item",
                     event_type="item.split",
                     data={"child_ids": [child_eid], "child_skus": [child_sku], "quantities": [child_qty],
                           "parent_sku": parent_sku or "", "children_detail": [child_detail],
                           **({"reason": reason} if reason else {})},
                     actor_id=user_id, location_id=None, source="fulfill_split",
                     idempotency_key=str(uuid.uuid4()), metadata_={})
    return child_eid, child_sku


async def restock_measures(session: AsyncSession, *, company_id, user_id, lot_id: str, lot_state: dict,
                           new_qty: float, unit_map: dict, weight_delta: float | None = None,
                           pieces_delta: int | None = None, source: str, idempotency_key: str,
                           metadata: dict) -> None:
    """Keep a lot's weight and pieces true when stock is added to or taken off it.

    Call with the lot's state from before the quantity change, in the same transaction.
    The measure the lot is sold by follows its new quantity: its pieces here, its weight in the
    quantity event (engine._seal_net_weight, which keeps a weight held in another weight unit). Any other known measure moves
    by the signed delta stated for it; with no delta stated, or a result below zero, what
    the lot now measures cannot be worked out, so the measure becomes unknown. An unknown
    measure stays unknown, unless the lot held nothing before and the delta is all it holds.
    Emits one ``item.updated`` when a measure changes; history is never rewritten.
    """
    sell_by = lot_state.get("sell_by") or ""
    old_qty = float(lot_state.get("quantity") or 0)

    def after(old: float | None, sold_by: bool, delta: float | None) -> float | None:
        if sold_by:
            return new_qty if old is not None else None
        if delta is None:
            return None
        if old is None:
            return delta if old_qty <= 1e-9 and delta > 0 else None
        measure_qty = round(old + delta, 10)
        return measure_qty if measure_qty >= 0 else None

    fields_changed: dict[str, dict] = {}
    old_weight = _read_float(lot_state, "weight")
    weight = old_weight if is_weight_unit(sell_by, unit_map) else after(old_weight, False, weight_delta)
    if weight != old_weight:
        fields_changed["weight"] = {"old": lot_state.get("weight"), "new": weight}
    old_pieces = _read_pieces(lot_state)
    pieces = after(old_pieces, is_pieces_unit(sell_by, unit_map), pieces_delta)
    if pieces != old_pieces:
        fields_changed["pieces"] = {"old": old_pieces, "new": _to_int_pieces(pieces) if pieces is not None else None}
    if fields_changed:
        await emit_event(session, company_id=company_id, entity_id=lot_id, entity_type="item",
                         event_type="item.updated", data={"fields_changed": fields_changed},
                         actor_id=user_id, location_id=None, source=source,
                         idempotency_key=idempotency_key, metadata_=metadata)


@router.post("/{entity_id}/transform", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory", "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-result-permissions": ["set_inventory_prices"]}, summary="Turn an inventory item into one or more different items, such as cutting raw stock into finished pieces.")
async def transform_item(entity_id: str, payload: TransformBody, company_id=Depends(get_current_company_id), _: None = require_permission("edit_inventory"), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    _validate_sku(payload.child_sku)
    parent = (await _lock_items_for_physical_mutation(session, company_id, [entity_id])).get(entity_id)
    if parent is None or not is_item_available(parent.state):
        raise HTTPException(status_code=404, detail=t("inventory.err_item_unavailable"))
    if payload.expected_version is not None and parent.version != payload.expected_version:
        from celerp_inventory.services import CostVersionStale
        raise HTTPException(status_code=409, detail=CostVersionStale().detail)

    # Validate
    if payload.child_quantity <= 0:
        raise HTTPException(status_code=422, detail=t("inventory.err_transform_qty"))
    if not payload.child_category.strip():
        raise HTTPException(status_code=422, detail=t("inventory.err_transform_category"))
    if payload.child_weight is not None and payload.child_weight < 0:
        raise HTTPException(status_code=422, detail=t("inventory.err_split_weight_negative"))

    # Validate child_sell_by against company unit map (consistent with split/patch flows)
    _transform_units = await _get_company_units(session, company_id)
    _transform_unit_map = {u["name"]: u for u in _transform_units}
    if payload.child_sell_by not in _transform_unit_map:
        raise HTTPException(status_code=422, detail=t("inventory.err_unit_unknown", unit=payload.child_sell_by))
    validate_quantity(payload.child_quantity, _transform_unit_map[payload.child_sell_by]["decimals"])
    # A typed child weight unit must be a weight-sold child's sell unit and a weight stated in
    # it its quantity, or the transform is refused naming the field (units.net_weight_refusal);
    # with no unit, the child weight measures the yield in the mother's unit and stands.
    _given = {"weight_unit": payload.child_weight_unit,
              **({"weight": payload.child_weight} if payload.child_weight_unit else {})}
    weight_refusal = net_weight_refusal(_given, {"sell_by": payload.child_sell_by, "quantity": payload.child_quantity},
                                        _transform_unit_map, _field_name)
    if weight_refusal:
        raise HTTPException(status_code=422, detail=weight_refusal)

    # Child SKU uniqueness against existing items is no longer enforced - SKUs may
    # repeat across physical lots; lot identity is carried by barcode / entity_id.

    parent_qty = float(parent.state.get("quantity") or 0)
    parent_attrs = dict(parent.state.get("attributes") or {})
    # Sell-price fields (retail/wholesale/custom price-list rates — every *_price except cost).
    # These are intentionally DROPPED on the child: a transform changes what the item is, so the
    # pre-transform sell price must not carry over (it would let the user accidentally sell the
    # transformed goods at the old price). The user sets the new sell price manually before selling.
    parent_price_keys = {k for k in parent.state if k.endswith("_price") and k != "cost_price"}
    # The parent's absolute cost (lot_cost_of_sale), judged exactly as it is by the storage check.
    from celerp.services.auto_je import lot_cost_of_sale
    parent_cost_total = round_basis(lot_cost_of_sale(parent.state))
    # A cost that differs from the parent's is a price write, so it takes the same
    # set_inventory_prices gate as PATCH, and so is any cost sent for a parent whose goods cost
    # is not known: the page opens that box empty, so a value sent was typed and confirms it.
    # With no cost sent (or a known parent's cost sent back) the child keeps the parent's cost.
    cost_kept = payload.child_cost_total is None or (
        payload.child_cost_total == parent_cost_total and goods_cost_known(parent.state))
    if not cost_kept:
        reject_price_change({"cost_total"}, role, settings)
    effective_cost = payload.child_cost_total if payload.child_cost_total is not None else parent_cost_total
    cost_refusal = negative_cost_error(payload.child_sku, effective_cost)
    if cost_refusal:
        raise HTTPException(status_code=422, detail=cost_refusal)
    # Kept at the parent's cost, the child carries the parent's landed pools beside its goods
    # cost; a cost the user restates is the child's goods cost entire.
    child_landed = dict(parent.state.get("landed_costs") or {}) if effective_cost == parent_cost_total else {}
    child_goods = round_basis(to_decimal(effective_cost) - money_total(v or 0 for v in child_landed.values()))
    parent_location_id = parent.state.get("location_id")
    currency = settings.get("currency", "USD")
    parent_account = parent.state.get(LOT_ACCOUNT_FIELD)
    parent_booked = booked_value(parent, currency)
    # Read before the parent is archived: the mother's net weight as its item page shows it.
    parent_net_weight = _parent_net_weight(parent.state, _transform_unit_map)
    parent_weight_unit = item_net_weight(parent.state, _transform_unit_map)[1]

    # The new product's own count: its quantity when sold by the piece, else the one given. The
    # mother's count is never carried over.
    child_pieces = (int(payload.child_quantity)
                    if is_pieces_unit(payload.child_sell_by, _transform_unit_map)
                    and payload.child_quantity == int(payload.child_quantity) else payload.child_pieces)

    child_eid = f"item:{uuid.uuid4()}"
    # Lock the code namespace so a concurrent allocator cannot mint the same barcode.
    child_barcode = (await allocate_internal_codes(session, company_id))[0]

    # Copy-all-then-override: inherit every parent field; reset only identity/qty/cost/status.
    # Also override sell_by and category — the purpose of a transform is to change these.
    child_data: dict = {k: v for k, v in lot_fields(parent.state).items() if k not in parent_price_keys}
    child_data.update({
        "sku": payload.child_sku,
        "name": (payload.child_name or "").strip() or parent.state.get("name", payload.child_sku),
        "quantity": payload.child_quantity,
        "sell_by": payload.child_sell_by,
        "category": payload.child_category,
        "status": "available",
        "attributes": {k: v for k, v in parent_attrs.items() if k != "pieces"},
        "barcode": child_barcode,
    })
    if child_landed:
        child_data["landed_costs"] = child_landed
    # A transform yields a DIFFERENT product, so no product-family identity carries.
    child_data.pop("gtin", None)
    child_data.pop("catalog_item_id", None)
    if payload.child_weight is not None:
        child_data["weight"] = payload.child_weight
    if payload.child_weight_unit:
        child_data["weight_unit"] = payload.child_weight_unit
    if child_pieces is not None:
        child_data["attributes"]["pieces"] = child_pieces
    # Sold by a weight unit, the child stores its quantity as its net weight in that unit (the
    # event writer), never a unit inherited from the mother. The submitted child weight still
    # measures the yield against the mother in the transform record below.
    # A Default Sell Qty the child's unit cannot hold is not carried over (never rounded):
    # the child scans its unit's default, and the result says which setting was left behind.
    notices = []
    dropped_qty = sell_qty_misfit(child_data.get("default_sell_qty"), payload.child_sell_by, _transform_unit_map)
    if dropped_qty is not None:
        child_data.pop("default_sell_qty")
        notices.append(refusal(
            "item.default_sell_qty_not_carried",
            f"Default Sell Qty {dropped_qty:g} was not carried over: {payload.child_sell_by} cannot hold it. "
            "Scanning the new item adds its normal quantity until you set a Default Sell Qty.",
            qty=f"{dropped_qty:g}", unit=payload.child_sell_by))

    # 1. Mark parent archived (consumed by transform), first: goods an invoice holds
    #    cannot be made into something else, and are refused before anything is written.
    await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="item",
        event_type="item.status.set",
        data={"new_status": "archived"},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={"reason": "consumed_by_transform"},
    )

    # 2. Create child
    await emit_event(
        session,
        company_id=company_id,
        entity_id=child_eid,
        entity_type="item",
        event_type="item.created",
        data=child_data,
        actor_id=user.id,
        location_id=_parse_uuid(parent_location_id),
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={"parent_id": entity_id},
    )

    # 1b. Origin marker on the child: "Transformed from <mother>" — the child's first history entry.
    transform_origin = await emit_event(
        session,
        company_id=company_id,
        entity_id=child_eid,
        entity_type="item",
        event_type="item.transformed_from",
        data={
            "parent_id": entity_id,
            "parent_sku": parent.state.get("sku") or "",
            "qty": payload.child_quantity,
            "category": payload.child_category,
            "pieces": child_pieces,
            "weight": payload.child_weight,
        },
        actor_id=user.id,
        location_id=_parse_uuid(parent_location_id),
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={"reason": "from_transform"},
    )

    # 2. Sell prices are intentionally NOT copied — the child starts with no sell price (see the
    #    parent_price_keys note above). Only cost carries over.

    # 2b. Set child goods cost via item.pricing.set (consistent with split/post_item flows).
    #     Kept at the parent's cost, it is as known as the parent's; a cost sent is known.
    await emit_event(
        session,
        company_id=company_id,
        entity_id=child_eid,
        entity_type="item",
        event_type="item.pricing.set",
        data={"price_type": "cost_total", "new_price": child_goods,
              **({GOODS_COST_UNKNOWN: True} if cost_kept and not goods_cost_known(parent.state) else {})},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={"reason": "from_transform"},
    )

    # 5. Emit transform event
    # Delta: processing/trim loss = mother weight in minus the yield weighed out, recorded
    # only when both exist in one unit (history-only, not gated by edit_inventory_amounts).
    # The yield is the child weight in its own unit, or in the mother's when none is named;
    # there is no conversion between weight units, so another unit records no delta.
    _t_weight_unit = parent_weight_unit or "gram"
    _t_weight_decimals = (_transform_unit_map.get(_t_weight_unit) or {}).get("decimals", 2)
    _t_yield_unit = payload.child_weight_unit or _t_weight_unit
    transform_delta = (
        round(parent_net_weight - payload.child_weight, _t_weight_decimals)
        if (parent_net_weight is not None and payload.child_weight is not None
            and _t_yield_unit == _t_weight_unit) else None
    )
    idempotency_key = payload.idempotency_key or str(uuid.uuid4())
    await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="item",
        event_type="item.transform",
        data={
            "child_id": child_eid,
            "child_sku": payload.child_sku,
            "child_category": payload.child_category,
            "parent_cost_total": parent_cost_total,
            "child_cost_total": effective_cost,
            "parent_sku": parent.state.get("sku") or "",
            "child_origin_event_id": transform_origin.id,
            # Mother is consumed by the transform (archived) → after-values are 0.
            "qty_before": parent_qty,
            "qty_after": 0,
            "pieces_before": _read_pieces(parent.state),
            "pieces_after": 0 if _read_pieces(parent.state) is not None else None,
            "weight_before": parent_net_weight,
            "weight_after": 0 if parent_net_weight is not None else None,
            "delta": transform_delta,
            "weight_unit": _t_weight_unit,
        },
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=idempotency_key,
        metadata_={},
    )

    # A cost the user restates changes the value the stock holds, so the change is booked
    # on the lot's inventory account against stock gains or shrinkage, as a cost edit is.
    if parent_account:
        from celerp.services.auto_je import entry_day

        await book_resulting_value(
            session, company_id, user.id, parent_account, parent_booked, child_eid,
            je_id=f"je:auto:{child_eid}:cost-restated:transform", idem=f"transform-restate:{child_eid}",
            day=await entry_day(session, company_id),
            metadata={"trigger": "item.cost_restated", "item_id": child_eid, "transformed_from": entity_id})

    await session.commit()
    return {"child_id": child_eid, "child_sku": payload.child_sku, "parent_sku": parent.state.get("sku", ""),
            "notices": notices}



# A merge sent with an idempotency key gets its result id from the key, so every
# delivery of the same merge names the same item and the same journal entry.
_MERGE_ID_NAMESPACE = uuid.UUID("6f1d3c52-9a1e-4c55-9d1e-2a7f5b0e8c41")


def _merge_result_id(company_id, idempotency_key: str | None) -> str:
    if not idempotency_key:
        return f"item:{uuid.uuid4()}"
    return f"item:{uuid.uuid5(_MERGE_ID_NAMESPACE, f'{company_id}:{idempotency_key}')}"


def _check_merge_request(payload: MergeBody) -> None:
    _validate_sku(payload.resulting_sku)
    if len(payload.source_entity_ids) < 2:
        raise HTTPException(status_code=422, detail=t("inventory.err_merge_min_two"))
    if len(set(payload.source_entity_ids)) != len(payload.source_entity_ids):
        raise HTTPException(status_code=422, detail=t("inventory.err_merge_duplicate"))
    if payload.target_sku_from not in payload.source_entity_ids:
        raise HTTPException(status_code=422, detail=t("inventory.err_merge_target_not_source"))


def _merge_request_digest(payload: MergeBody) -> str:
    """What a merge asks for, whatever order its items are listed in. A retry under
    the same idempotency key must ask for exactly this."""
    canonical = {
        "sources": sorted(payload.source_entity_ids),
        "target": payload.target_sku_from,
        "quantity": payload.resulting_quantity,
        "cost_total": payload.resulting_cost_total,
        "name": payload.resulting_name,
        "sku": payload.resulting_sku,
        "attributes": payload.resolved_attributes or {},
    }
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, default=str).encode()).hexdigest()


def _merge_fingerprint(payload: MergeBody, sources: list[Projection], reclass, outputs: list) -> str:
    """Names what the merge asks for, the stock its plan was made from, and where its
    value goes. Keyed, so it reveals nothing about cost to a role that cannot see cost."""
    from celerp.config import settings as app_settings

    basis = {
        "request": _merge_request_digest(payload),
        "sources": [[p.entity_id, p.state] for p in sorted(sources, key=lambda p: p.entity_id)],
        "destination": reclass.destination,
        "moves": {code: str(amount) for code, amount in reclass.moves.items()},
        "currency": reclass.currency,
        "outputs": outputs,
    }
    message = json.dumps(basis, sort_keys=True, default=str).encode()
    return hmac.new(app_settings.jwt_secret.encode(), message, hashlib.sha256).hexdigest()


async def _merge_disclosure(session: AsyncSession, company_id, reclass, settings: dict, role: str) -> dict | None:
    """The inventory accounts a merge moves value between, named as the chart names
    them, for the person merging. The amounts are goods cost, so a role that cannot
    see cost gets the accounts only."""
    from celerp.services.posting_readiness import account_names

    disclosure = reclass.disclosure()
    if not disclosure:
        return None
    names = await account_names(session, company_id,
                                [disclosure["destination"], *(m["account"] for m in disclosure["moves"])])
    disclosure["destination_name"] = names[disclosure["destination"]]
    hide = not role_has_permission(settings, role, "view_inventory_costs")
    disclosure["moves"] = [{**m, "name": names[m["account"]], **({"amount": None} if hide else {})}
                           for m in disclosure["moves"]]
    return disclosure


@dataclass
class MergePlan:
    """Everything a merge writes, decided once from the source items as they stand."""

    sources: list[Projection]
    create_data: dict
    price_fields: dict
    merged_sku: str
    location_id: uuid.UUID | None
    reclass: object
    disclosure: dict | None
    fingerprint: str


def _merged_cost(sources: list[Projection], value: Decimal, resulting_qty: float) -> dict:
    """The cost fields of a merged lot's item.created. It keeps its sources' value; their
    landed pools carry summed per "<bill>::<kind>", and cost_total names the goods part, the
    rest of the value. The goods cost is known only when every source that is not empty
    (goods_cost_empty) has a known one; a lot of sources without value or known cost has no
    cost. Empty sources waiting at one known unit cost keep it while nothing is on hand."""
    pools: dict[str, float] = {}
    for p in sources:
        for key, amount in (p.state.get("landed_costs") or {}).items():
            pools[key] = round_basis(to_decimal(pools.get(key)) + to_decimal(amount))
    pools = {k: v for k, v in pools.items() if v}
    counted = [p.state for p in sources if not goods_cost_empty(p.state)]
    unknown = any(not goods_cost_known(st) for st in counted)
    if not value and (unknown or not counted):
        waiting = {p.state.get("cost_price") for p in sources}
        if (not counted and not float(resulting_qty) and len(waiting) == 1 and None not in waiting
                and all(goods_cost_known(p.state) for p in sources)):
            (cost_price,) = waiting
            return {"cost_price": to_float(cost_price)}
        return {}
    out: dict = {"cost_total": round_basis(value - money_total(pools.values()))}
    if pools:
        out["landed_costs"] = pools
    if unknown:
        out[GOODS_COST_UNKNOWN] = True
    return out


def _merged_prices(sources: list[Projection], price_lists: list[dict], currency: str) -> dict:
    """The merged lot's selling unit prices: each the quantity-weighted average of the
    stocked sources' (quantity above 0), to the currency's rate ceiling, and left unset when
    a stocked source has none. A source without stock neither sets nor blocks a price; with
    no stocked source, a price every source agrees on is kept. Read from the item as the
    read model shows it: a list's price is one price whether a source holds it under the
    list's raw name (under attributes) or its conventional key, and the merged lot holds it
    under the conventional key; derived lists and cost are never stored."""
    flats = [(flatten_item(p.state, p.entity_id), float(p.state.get("quantity") or 0)) for p in sources]
    skip = {"cost_total", "cost_price", *COST_DERIVED_ITEM_KEYS, *derived_price_keys(price_lists)}
    list_of = {k: pl["name"] for pl in price_lists if pl.get("name") for k in (pl["name"], price_key(pl["name"]))}

    def price(flat: dict, key: str) -> float | None:
        return stored_price(flat, list_of[key]) if key in list_of else to_float(flat.get(key), tolerant=True)

    keys = {price_key(list_of[k]) if k in list_of else k for flat, _ in flats for k in flat
            if k not in skip and not k.endswith("_price_total") and is_price_item_key(k, price_lists)}
    keys -= skip
    stocked = [(flat, qty) for flat, qty in flats if qty > 0]
    out: dict = {}
    for key in sorted(keys):
        if stocked:
            units = [(price(flat, key), qty) for flat, qty in stocked]
            if any(unit is None for unit, _ in units):
                continue
            if len({unit for unit, _ in units}) == 1:
                out[key] = units[0][0]
                continue
            total = sum((to_decimal(unit) * to_decimal(qty) for unit, qty in units), Decimal(0))
            out[key] = float(round_rate(total / sum((to_decimal(qty) for _, qty in units), Decimal(0)), currency))
        else:
            units = {price(flat, key) for flat, _ in flats}
            if len(units) == 1 and None not in units:
                out[key] = next(iter(units))
    return out


async def _plan_merge(session: AsyncSession, company_id, payload: MergeBody, settings: dict, role: str,
                      rows: dict[str, Projection]) -> MergePlan:
    """The one merge plan, shared by the preview and the merge itself. ``rows`` are the
    source items as read by the caller; the merge passes them locked."""
    from celerp.connectors import ownership, registry
    from celerp.services.auto_je import company_currency, merge_reclassification
    from celerp.connectors.product_links import external_link_for_state
    from celerp_inventory.services import normalize_sku

    reject_system_item_fields({"attributes": payload.resolved_attributes or {}})
    price_lists = (await get_price_config(session, company_id))[0]
    reject_price_change(price_keys_in({"attributes": payload.resolved_attributes or {}}, price_lists), role, settings)
    source_projections: list[Projection] = []
    for sid in payload.source_entity_ids:
        proj = rows.get(sid)
        if proj is None:
            raise HTTPException(status_code=404, detail=t("inventory.err_merge_item_missing", item=sid))
        refuse_draft(proj.state or {}, sid)
        status = str((proj.state or {}).get("status") or "").lower()
        if status == "merged":
            raise HTTPException(status_code=409, detail=t("inventory.err_merge_already_merged",
                                                                   item=(proj.state or {}).get("sku") or sid))
        if not is_item_available(proj.state or {}):
            sku = (proj.state or {}).get("sku") or sid
            raise HTTPException(status_code=409,
                                detail=t("inventory.err_merge_not_on_hand",
                                          item=sku, status=status or "no status"))
        source_projections.append(proj)

    try:
        connected = await ownership.connected_connector_platforms(session, company_id)
    except ownership.ConnectorOwnershipError:
        raise HTTPException(
            status_code=503,
            detail=t("inventory.err_merge_stores_unchecked"),
        )
    live = sorted(
        registry.get(platform).display_name
        for platform in connected
        if any(external_link_for_state(proj.state or {}, platform) for proj in source_projections)
    )
    if live:
        raise HTTPException(
            status_code=409,
            detail=t("inventory.err_merge_linked", stores=", ".join(live)),
        )
    explicit_catalog_ids = {
        str((proj.state or {}).get("catalog_item_id"))
        for proj in source_projections
        if (proj.state or {}).get("catalog_item_id")
    }
    if len(explicit_catalog_ids) > 1:
        raise HTTPException(
            status_code=409,
            detail=t("inventory.err_merge_products_differ"),
        )
    merged_catalog_id = next(iter(explicit_catalog_ids), None)
    if merged_catalog_id is None:
        from celerp_inventory.services import resolve_catalog_anchor_for_item
        inferred_catalog_ids: set[str] = set()
        inference_failed = False
        for proj in source_projections:
            try:
                inferred = await resolve_catalog_anchor_for_item(
                    session, company_id, proj.entity_id
                )
            except ValueError:
                inference_failed = True
                break
            inferred_catalog_ids.add(inferred.entity_id)
        if not inference_failed and len(inferred_catalog_ids) == 1:
            inferred_id = next(iter(inferred_catalog_ids))
            if any(proj.entity_id != inferred_id for proj in source_projections):
                merged_catalog_id = inferred_id
    catalog_anchor = (
        await session.get(
            Projection,
            {"company_id": company_id, "entity_id": merged_catalog_id},
        )
        if merged_catalog_id else None
    )
    if merged_catalog_id and (
        catalog_anchor is None or catalog_anchor.entity_type != "item"
    ):
        raise HTTPException(
            status_code=409,
            detail=t("inventory.err_merge_product_link"),
        )
    if catalog_anchor is not None:
        anchor_sku = normalize_sku((catalog_anchor.state or {}).get("sku"))
        for proj in source_projections:
            source_catalog_id = (proj.state or {}).get("catalog_item_id")
            if (
                not source_catalog_id
                and normalize_sku((proj.state or {}).get("sku")) != anchor_sku
            ):
                raise HTTPException(
                    status_code=409,
                    detail=t("inventory.err_merge_products_differ"),
                )

    # Validate: all items must share the same category.
    categories = {str(p.state.get("category") or "").strip() for p in source_projections}
    if len(categories) > 1:
        raise HTTPException(
            status_code=422,
            detail=t("inventory.err_merge_categories",
                     categories=", ".join(category_label(c) if c else "--" for c in sorted(categories))),
        )

    # Validate units: merging sums quantities (in the sell unit) and weights (in their weight
    # unit), so the sources must agree on both - you cannot add grams to carats. Each source's
    # weight is the one its item page shows (shown_net_weight), never a stale stored unit; a
    # weight kept in another weight unit than its sell unit is summed in that unit.
    unit_map = build_unit_map(settings_units(settings))
    net_weights = [shown_net_weight(p.state, unit_map) for p in source_projections]
    sell_units = {str(p.state.get("sell_by") or "").strip() for p in source_projections}
    sell_units.discard("")
    if len(sell_units) > 1:
        raise HTTPException(
            status_code=422,
            detail=t("inventory.err_merge_units", units=", ".join(display_unit(u) for u in sorted(sell_units))),
        )
    held_units = [str(unit or "").strip() if weight not in (None, "") else "" for weight, unit in net_weights]
    weight_units = set(held_units) - {""}
    if len(weight_units) > 1:
        # The way out names the one unit every listed item can take: sold by a weight unit, an
        # item's weight is set only in that unit; otherwise any unit does, so the one most hold.
        sell_unit = next(iter(sell_units), "")
        way_out = sell_unit if is_weight_unit(sell_unit, unit_map) else max(sorted(weight_units), key=held_units.count)
        raise HTTPException(
            status_code=422,
            detail=t("inventory.err_merge_weight_units", unit=display_unit(way_out), units=", ".join(
                f"{p.state.get('sku') or p.entity_id} ({display_unit(u)})"
                for p, u in zip(source_projections, held_units) if u)),
        )

    # Resolve target projection (SKU/barcode/name/prices come from this source).
    target_proj = rows[payload.target_sku_from]

    def _get_expiry(proj: Projection) -> str | None:
        raw = proj.state.get("expires_at")
        if raw:
            return str(raw)[:10]
        attrs = proj.state.get("attributes") or {}
        raw_attr = attrs.get("expiry_date") or attrs.get("warranty_exp")
        return str(raw_attr)[:10] if raw_attr else None

    # Compute defaults.
    total_qty = sum(float(p.state.get("quantity") or 0) for p in source_projections)
    # One source of unknown weight leaves the merged weight unknown, never short.
    weights = [float(weight) for weight, _unit in net_weights if weight not in (None, "")]
    total_weight = sum(weights) if len(weights) == len(source_projections) else None
    # The merged lot keeps the value its sources record, which is what the books carry
    # for them (lot_origin.recorded_value): a source with no cost adds nothing.
    merged_cost_total = money_total(recorded_value(p.state) for p in source_projections)

    expiry_dates = sorted(e for p in source_projections if (e := _get_expiry(p)))
    earliest_expiry = expiry_dates[0] if expiry_dates else None

    # Resolve attributes: collect all keys across sources.
    # Expiry-related attributes are handled separately (earliest wins); exclude from conflict resolution.
    _EXPIRY_ATTR_KEYS = frozenset({"expiry_date", "warranty_exp", "expires_at"})

    all_attr_keys: set[str] = set()
    for p in source_projections:
        all_attr_keys.update((p.state.get("attributes") or {}).keys())
    all_attr_keys -= _EXPIRY_ATTR_KEYS
    # Prices are averaged per unit (_merged_prices) wherever a source keeps them, never resolved as attributes.
    all_attr_keys = {k for k in all_attr_keys
                     if not is_price_item_key(k, price_lists) and k not in derived_price_keys(price_lists)}
    # `pieces` may live TOP-LEVEL (imports / POST /items) rather than under attributes, so the loop
    # above misses it. Add it whenever any source has a piece count so it's resolved (summed) below.
    if any(_read_pieces(p.state) is not None for p in source_projections):
        all_attr_keys.add("pieces")

    # Classify the merged category's fields by their SCHEMA type, not by the shape of their values.
    # A merge must NEVER sum a field or invent a value. Only genuinely numeric-typed fields
    # (number/money/rate/weight) drop to no-value; every other conflicting field collapses to the "Mixed"
    # system value. Keying off the value shape (as before) misclassified custom attributes whose
    # values merely look numeric (free fields, or selects with numeric options) and silently dropped
    # them instead of showing "Mixed".
    from celerp.services.field_schema import get_effective_field_schema, MIXED_VALUE, _BASE_FIELDS
    _merge_category = (next(iter(categories), "") or "").strip() or None
    _schema = await get_effective_field_schema(session, company_id, category=_merge_category)
    _dropdown_keys = {f["key"] for f in _schema if f.get("type") in ("select", "status")}
    _numeric_keys = {f["key"] for f in _schema if f.get("type") in NUMERIC_SCHEMA_TYPES}
    # A schema-defined category attribute (e.g. `type`, `grade`, `color`) may be stored TOP-LEVEL
    # rather than under `attributes` — a field edit / POST /items keeps it there (only `pieces`/cost
    # are normalized). The attributes-only scan above misses those keys, so the value is silently
    # DROPPED on merge (no `Mixed` on conflict, and the shared value lost when sources agree). Add
    # every schema attribute key so each is resolved below via a top-level-OR-`attributes` read.
    # Base/core fields (quantity, weight, status, …) and price columns are handled separately and
    # must NOT be treated as attributes.
    _base_field_keys = frozenset(f["key"] for f in _BASE_FIELDS)
    _schema_attr_keys = {
        f["key"] for f in _schema
        if f["key"] not in _base_field_keys and not f["key"].endswith("_price")
    }
    all_attr_keys |= (_schema_attr_keys - _EXPIRY_ATTR_KEYS)

    resolved_attrs: dict = {}
    for key in all_attr_keys:
        if key == "pieces":
            # `pieces` is an EXTENSIVE/additive count (unlike intensive numeric attributes such as
            # size or grade), so it is summed rather than collapsed. Coerce every source's value to
            # a number (int/float/str are equivalent). If every source has pieces set → the merged
            # item's pieces is the sum; if any source has it unset, the true total is unknowable, so
            # the merged item carries NO pieces. See issue #197.
            coerced = [_num_pieces(_read_pieces(p.state)) for p in source_projections]
            if coerced and all(v is not None for v in coerced):
                total_pieces = money_total(coerced)
                resolved_attrs["pieces"] = int(total_pieces) if total_pieces == total_pieces.to_integral_value() else to_float(total_pieces)
            # else: at least one source lacks pieces → omit the key (no value)
            continue
        # Collect raw attribute values (preserve original type for numeric fields). Read from
        # top-level OR `attributes` so a field-edited value (top-level) is seen just like a nested
        # one — this is what makes conflicts resolve to "Mixed" and agreements keep their value.
        raw_values = [_read_attr(p.state, key) for p in source_projections if _has_attr(p.state, key)]
        if not raw_values:
            continue  # no source carries this attribute in either location → nothing to resolve
        str_values = [str(v) for v in raw_values]
        unique_str_vals = set(str_values)
        if len(unique_str_vals) == 1:
            # No conflict — carry forward the original typed value.
            resolved_attrs[key] = raw_values[0]
        elif key in _dropdown_keys:
            # Dropdown field: never sum and never invent an option — differing sources collapse
            # to the system "Mixed" value (issue: merge must not create new dropdown values).
            resolved_attrs[key] = MIXED_VALUE
        elif key in _numeric_keys:
            # Numeric-typed field — summing invents a meaningless value (size 1 + 2 ≠ 3; 18K + 14K ≠ 32K),
            # and a numeric cell cannot render the "Mixed" label. The correct value is unknowable, so
            # the merged item carries NO value for it.
            continue  # omit the key → no value
        else:
            # Any other conflicting field (custom/free attribute, text, etc.) collapses to the "Mixed"
            # system value so the conflict stays visible instead of silently vanishing. An explicit
            # user override via resolved_attributes still wins.
            if payload.resolved_attributes and key in payload.resolved_attributes:
                resolved_attrs[key] = str(payload.resolved_attributes[key])
            else:
                resolved_attrs[key] = MIXED_VALUE

    # Apply user overrides.
    resulting_qty = payload.resulting_quantity if payload.resulting_quantity is not None else total_qty
    # Truncate float-summation noise to the sell unit's precision (e.g. 0.1 + 0.2 -> 0.3, not
    # 0.30000000000000004). All sources share one sell_by (validated above). A quantity typed
    # finer than the unit allows is refused, never rounded.
    _common_sell_by = next(iter(sell_units), "") or str(target_proj.state.get("sell_by") or "")
    _qty_dp = unit_map.get(_common_sell_by, {}).get("decimals")
    if _qty_dp is not None:
        if payload.resulting_quantity is None:
            resulting_qty = round(float(resulting_qty), _qty_dp)
        else:
            validate_quantity(float(resulting_qty), _qty_dp)
    # A hand-set resulting_quantity that diverges from the natural summed total is a
    # gated amount edit (edit_inventory_amounts); a natural merge (no override, or an
    # override equal to the total) stays on edit_inventory.
    if payload.resulting_quantity is not None:
        if payload.resulting_quantity < 0:
            raise HTTPException(status_code=422, detail=t("inventory.err_merge_qty_negative"))
        _natural_qty = round(float(total_qty), _qty_dp) if _qty_dp is not None else float(total_qty)
        if resulting_qty != _natural_qty and not role_has_permission(settings, role, "edit_inventory_amounts"):
            raise missing_permission("edit_inventory_amounts")
    # A merge keeps the value of what it combines. Changing that value is a cost
    # correction on the merged item, never part of the merge. A role that may not
    # write prices is refused as for any price write, so its answer says nothing
    # about the cost.
    currency = await company_currency(session, company_id)
    # A role that cannot see cost gets one answer whatever the amount, so it learns nothing of it.
    if payload.resulting_cost_total is not None and not role_has_permission(settings, role, "view_inventory_costs"):
        raise missing_permission("view_inventory_costs")
    if payload.resulting_cost_total is not None and (
        round_money(to_decimal(payload.resulting_cost_total), currency) != round_money(to_decimal(merged_cost_total), currency)
    ):
        reject_price_change({"cost_total"}, role, settings)
        raise HTTPException(
            status_code=422,
            detail=t("inventory.err_merge_cost_locked"),
        )
    resulting_name = payload.resulting_name if payload.resulting_name is not None else str(target_proj.state.get("name") or "")

    # Update expiry_date attribute to earliest.
    if earliest_expiry:
        resolved_attrs["expiry_date"] = earliest_expiry

    target_state = target_proj.state
    # The merged item is genuinely new, so its SKU can be the target's (default),
    # or a custom value the user typed (issue #190). SKU is a product-type that may
    # repeat across lots (per-lot identity is the barcode + entity_id), so no
    # uniqueness check is applied - consistent with create/rename.
    merged_sku = (payload.resulting_sku or "").strip() or str(target_state.get("sku") or "")
    cost_refusal = negative_cost_error(
        lot_label({"sku": merged_sku, "name": resulting_name}, _merge_result_id(company_id, payload.idempotency_key)),
        merged_cost_total)
    if cost_refusal:
        raise HTTPException(status_code=422, detail=cost_refusal)
    if catalog_anchor is not None and normalize_sku(merged_sku) != normalize_sku(
        (catalog_anchor.state or {}).get("sku")
    ):
        raise HTTPException(
            status_code=409,
            detail=t("inventory.err_merge_keep_sku"),
        )
    create_data: dict = {
        "sku": merged_sku,
        "name": resulting_name,
        "quantity": resulting_qty,
        "sell_by": str(target_state.get("sell_by") or "piece"),
        "status": "available",
        "allow_splitting": splitting_allowed(target_state),
        "default_sell_qty": target_state.get("default_sell_qty"),
        "attributes": resolved_attrs,
    }
    if merged_catalog_id:
        create_data["catalog_item_id"] = merged_catalog_id
    # The merged lot keeps the surviving lot's inventory account; value held in any
    # other account moves into it with the merge.
    reclass = merge_reclassification(target_state, [p.state for p in source_projections], currency)
    create_data[LOT_ACCOUNT_FIELD] = reclass.destination
    # The merged lot's value is booked to the cent; a figure the books cannot store is
    # refused before anything is written.
    to_stored_float(round_money(merged_cost_total, currency), what="field.cost_total")

    # The merged item is the same product as the target, so carry the target's product
    # GTIN. The physical RFID/EPC tag is NOT carried: the merged item is a new physical
    # unit (the merge mints a fresh barcode), so it starts with no physical tag.
    for field in ("category", "location_id", "description", "unit", "tax_codes", "gtin"):
        val = target_state.get(field)
        if val is not None:
            create_data[field] = str(val) if field == "location_id" else val

    if total_weight is not None:
        create_data["weight"] = total_weight
    weight_unit = next(iter(weight_units), None) or item_net_weight(target_state, unit_map)[1]
    if weight_unit:
        create_data["weight_unit"] = weight_unit

    # The merged lot's value is its sources' (merged_cost_total), its landed cost their pools
    # summed per bill and kind, and its goods cost the rest of the value: known only when every
    # source holding units or goods value has a known goods cost (goods_cost_known).
    create_data.update(_merged_cost(source_projections, merged_cost_total, resulting_qty))
    price_fields = _merged_prices(source_projections, price_lists, currency)

    raw_loc = target_state.get("location_id")
    return MergePlan(
        sources=source_projections,
        create_data=create_data,
        price_fields=price_fields,
        merged_sku=merged_sku,
        location_id=uuid.UUID(str(raw_loc)) if raw_loc else None,
        reclass=reclass,
        disclosure=await _merge_disclosure(session, company_id, reclass, settings, role),
        fingerprint=_merge_fingerprint(payload, source_projections, reclass, [create_data, price_fields]),
    )


@router.post("/merge/preview", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-confirm": False, "x-celerp-agent-result-permissions": ["edit_inventory_amounts", "set_inventory_prices", "view_inventory_costs"], "x-celerp-agent-field-visibility": True}, summary="Show what merging several items into one would do to stock and the books, before anything is changed.")
async def preview_merge(payload: MergeBody, company_id=Depends(get_current_company_id), _: None = require_permission("edit_inventory"), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), session: AsyncSession = Depends(get_session)) -> dict:
    """What merging these items would do to the books, before the user confirms. Send
    the same body the merge will be confirmed with (every field but ``idempotency_key``
    and ``plan_fingerprint`` counts): the merge refuses if the request or its items
    change between this preview and the confirmation."""
    _check_merge_request(payload)
    rows = {p.entity_id: p for p in (await session.execute(select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "item",
        Projection.entity_id.in_(payload.source_entity_ids)))).scalars()}
    plan = await _plan_merge(session, company_id, payload, settings, role, rows)
    return {"inventory_reclassification": plan.disclosure, "plan_fingerprint": plan.fingerprint,
            "result": await _merge_result_preview(session, company_id, plan, role, settings)}


async def _merge_result_preview(session: AsyncSession, company_id, plan: MergePlan, role: str,
                                settings: dict) -> dict:
    """The merged item's unit prices on every stored price list (None where it has none),
    and for a role that may see cost its value, unit cost and whether its goods cost is
    known, read as an item read would show the result: the same projection, flatten and
    field visibility."""
    from celerp.services.field_schema import get_effective_field_schema

    state = apply_item_event({}, "item.created", {**plan.create_data, **plan.price_fields})
    flat = flatten_item(state, "")
    price_lists = (await get_price_config(session, company_id))[0]
    listed = [price_key(pl["name"]) for pl in price_lists
              if pl.get("name") and not is_derived(pl) and not is_cost_list_name(pl["name"])]
    shown = {key: flat.get(key) for key in dict.fromkeys((*listed, *plan.price_fields, "cost_total", "cost_price"))}
    can_see_costs = role_has_permission(settings, role, "view_inventory_costs")
    field_schema = await get_effective_field_schema(session, company_id, category=flat.get("category"))
    out = apply_item_visibility([shown], role, field_schema, can_see_costs,
                                can_author_drafts=role_has_permission(settings, role, "edit_inventory"))[0]
    if can_see_costs:
        out["goods_cost_known"] = goods_cost_known(state)
    return out


@router.post("/merge", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-result-permissions": ["edit_inventory_amounts", "set_inventory_prices", "view_inventory_costs"]}, summary="Merge several inventory items into one new item.")
async def merge_items(payload: MergeBody, company_id=Depends(get_current_company_id), _: None = require_permission("edit_inventory"), role: str = Depends(get_current_role), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    """Merge the items into one new item. Preview the merge first with POST
    /items/merge/preview and confirm it with the ``plan_fingerprint`` that preview
    returned: a merge without one is refused, and so is one whose items changed since
    the preview. A retry of the same request under the same ``idempotency_key``
    returns the first merge's result without a new preview."""
    _check_merge_request(payload)
    from celerp.connectors import ownership
    from celerp.services.account_roles import current_settings
    from celerp.services.auto_je import create_for_merge_reclassification, merge_residual_je_id

    # Hold every product channel steady (connect and disconnect wait) before the
    # item locks, so the link check in the plan cannot race a connector change.
    for platform in sorted(ownership.PRODUCT_CHANNEL_PLATFORMS):
        await ownership.lock_connector_key(session, platform)
    locked_sources = await _lock_items_for_physical_mutation(session, company_id, payload.source_entity_ids)
    request_digest = _merge_request_digest(payload)
    if payload.idempotency_key:
        # A repeat delivery of a merge that already happened gets its result again. Read
        # under the item locks, so a delivery still in flight finishes first.
        replay = await find_event_by_idempotency(session, company_id, payload.idempotency_key)
        if replay is not None:
            meta = replay.metadata_ or {}
            if replay.event_type != "item.created" or meta.get("merge_request") != request_digest:
                raise HTTPException(status_code=409, detail=t("contacts.err_resubmitted"))
            if await _merge_undone(session, company_id, replay.entity_id):
                raise HTTPException(status_code=409, detail=t("inventory.err_merge_undone"))
            return {"id": replay.entity_id, "inventory_reclassification": meta.get("inventory_reclassification")}

    # Plan again under the locks, from the settings as last committed, and refuse if
    # the items are no longer what the user reviewed.
    settings = await current_settings(session, company_id)
    plan = await _plan_merge(session, company_id, payload, settings, role, locked_sources)
    if payload.plan_fingerprint is None:
        raise HTTPException(status_code=422, detail=t("inventory.err_merge_unreviewed"))
    if not hmac.compare_digest(payload.plan_fingerprint, plan.fingerprint):
        raise HTTPException(status_code=409, detail=t("inventory.err_merge_stale"))

    new_entity_id = _merge_result_id(company_id, payload.idempotency_key)
    # What the books carry for the sources, read before the merge takes them off stock.
    carried = money_total(booked_value(p, plan.reclass.currency) for p in plan.sources)
    # The merged item is a new physical lot, so it mints a FRESH barcode rather than
    # inheriting the target's: the source items are deactivated (status="merged") but
    # keep their barcodes, so copying the target's here would collide with the still
    # indexed source under uq_projection_company_item_barcode. allocate_internal_codes
    # locks the company's code namespace, so a concurrent create/split/merge cannot
    # mint the same barcode.
    create_data = {**plan.create_data, "barcode": (await allocate_internal_codes(session, company_id))[0]}
    await emit_event(
        session,
        company_id=company_id,
        entity_id=new_entity_id,
        entity_type="item",
        event_type="item.created",
        data=create_data,
        actor_id=user.id,
        location_id=plan.location_id,
        source="api",
        idempotency_key=payload.idempotency_key or f"merge:{new_entity_id}",
        metadata_={"merged_from": payload.source_entity_ids, "merge_request": request_digest,
                   "inventory_reclassification": plan.disclosure},
    )

    # Carry attached files from every source onto the merged item (dedup by id; keep one hero)
    # so merging never drops attachments.
    from datetime import datetime as _dt, timezone as _tz
    _seen_files: set[str] = set()
    _hero_used = False
    for proj in plan.sources:
        for f in (proj.state.get("files") or []):
            fid = f.get("id")
            if not fid or fid in _seen_files:
                continue
            _seen_files.add(fid)
            is_hero = bool(f.get("is_hero")) and not _hero_used
            if is_hero:
                _hero_used = True
            await emit_event(
                session,
                company_id=company_id,
                entity_id=new_entity_id,
                entity_type="item",
                event_type="item.file.attached",
                data={
                    "entity_id": new_entity_id,
                    "entity_type": "item",
                    "file_id": fid,
                    "filename": f.get("filename", ""),
                    "mime": f.get("mime", ""),
                    "size": f.get("size", 0),
                    "url": f.get("url", ""),
                    "document_tag": f.get("document_tag"),
                    "description": f.get("description"),
                    "uploaded_at": f.get("uploaded_at") or _dt.now(_tz.utc).isoformat(),
                    "is_hero": is_hero,
                },
                actor_id=user.id,
                location_id=None,
                source="api",
                idempotency_key=f"merge:{new_entity_id}:file:{fid}",
                metadata_={"reason": "from_merge"},
            )


    for price_type, price_val in plan.price_fields.items():
        await emit_event(
            session,
            company_id=company_id,
            entity_id=new_entity_id,
            entity_type="item",
            event_type="item.pricing.set",
            data={"price_type": price_type, "new_price": to_stored_float(price_val, what="field.new_price")},
            actor_id=user.id,
            location_id=None,
            source="api",
            idempotency_key=f"merge:{new_entity_id}:price:{price_type}",
            metadata_={"reason": "from_merge"},
        )

    # Emit item.merged marker on the new item for history display.
    source_skus = {p.entity_id: str(p.state.get("sku") or p.entity_id) for p in plan.sources}
    await emit_event(
        session,
        company_id=company_id,
        entity_id=new_entity_id,
        entity_type="item",
        event_type="item.merged",
        data={
            "source_entity_ids": payload.source_entity_ids,
            "source_skus": source_skus,
            "resulting_qty": float(plan.create_data["quantity"]),
        },
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=f"merge:{new_entity_id}:marker",
        metadata_={},
    )

    # Deactivate all source items: qty=0, is_available=False, merged_into=new item.
    new_sku = plan.merged_sku or new_entity_id
    for proj in plan.sources:
        await emit_event(
            session,
            company_id=company_id,
            entity_id=proj.entity_id,
            entity_type="item",
            event_type="item.source_deactivated",
            data={
                "merged_into": new_entity_id,
                "merged_into_sku": new_sku,
                "original_qty": float(proj.state.get("quantity") or 0),
                "original_status": str(proj.state.get("status") or "available"),
                "original_status_doc_id": proj.state.get("status_doc_id"),
                "original_status_doc_number": proj.state.get("status_doc_number"),
                "original_status_line_entity_id": proj.state.get("status_line_entity_id"),
            },
            actor_id=user.id,
            location_id=None,
            source="api",
            idempotency_key=f"merge:{new_entity_id}:source:{proj.entity_id}",
            metadata_={},
        )

    day = business_date_at(datetime.now(timezone.utc), settings.get("timezone"))
    await create_for_merge_reclassification(
        session, company_id=company_id, user_id=user.id, merged_id=new_entity_id, merged_sku=new_sku,
        source_ids=payload.source_entity_ids, reclass=plan.reclass, ts=day,
    )
    if plan.reclass.destination:
        await book_resulting_value(
            session, company_id, user.id, plan.reclass.destination, carried, new_entity_id,
            je_id=merge_residual_je_id(new_entity_id), idem=f"merge-residual:{new_entity_id}", day=day,
            metadata={"trigger": "item.merged", "item_id": new_entity_id, "source_ids": payload.source_entity_ids})

    await session.commit()
    return {"id": new_entity_id, "inventory_reclassification": plan.disclosure}


async def _latest_item_event(session: AsyncSession, company_id, entity_id: str):
    from celerp.models.ledger import LedgerEntry
    return (await session.execute(
        select(LedgerEntry).where(LedgerEntry.company_id == company_id, LedgerEntry.entity_id == entity_id)
        .order_by(LedgerEntry.id.desc()).limit(1)
    )).scalar_one_or_none()


async def _merge_undone(session: AsyncSession, company_id, entity_id: str) -> bool:
    from celerp.models.ledger import LedgerEntry
    return (await session.execute(select(LedgerEntry.id).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_id == entity_id,
        LedgerEntry.event_type == "item.merge_undone").limit(1))).first() is not None


@router.post("/{entity_id}/undo-merge", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory"}, summary="Undo a merge so the merged items hold their own stock again.")
async def undo_merge(entity_id: str, company_id=Depends(get_current_company_id), _: None = require_permission("edit_inventory"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    """Undo a merge: the merged items hold their own stock again, each on the inventory
    account it was in before, and the merge's reclassification entry is reversed.

    Only while nothing has happened to the merged item or its sources since the merge;
    after that the merge is part of what followed and stays."""
    merged = (await session.get(Projection, {"company_id": company_id, "entity_id": entity_id}))
    if merged is None or merged.entity_type != "item":
        raise HTTPException(status_code=404, detail=t("inventory.err_item_not_found"))
    marker = await _latest_item_event(session, company_id, entity_id)
    if marker is None or marker.event_type != "item.merged":
        raise HTTPException(status_code=409, detail=(
            t("inventory.err_merge_can_no_longer_undone_merged")))
    source_ids = list(marker.data["source_entity_ids"])
    locked = await _lock_items_for_physical_mutation(session, company_id, [entity_id, *source_ids])
    marker = await _latest_item_event(session, company_id, entity_id)
    if marker is None or marker.event_type != "item.merged" or entity_id not in locked:
        raise HTTPException(status_code=409, detail=(
            t("inventory.err_merge_can_no_longer_undone_merged")))
    restores = []
    for sid in source_ids:
        last = await _latest_item_event(session, company_id, sid)
        if sid not in locked or last is None or last.event_type != "item.source_deactivated" \
                or (last.data or {}).get("merged_into") != entity_id:
            raise HTTPException(status_code=409, detail=(
                t("inventory.err_merge_can_no_longer_undone_one")))
        if not (last.data or {}).get("original_status"):
            raise HTTPException(status_code=409, detail=(
                t("inventory.err_merge_was_made_before_merges_could")))
        restores.append((sid, last.data))

    from celerp.services.auto_je import void_for_merge_reclassification
    await void_for_merge_reclassification(session, company_id=company_id, user_id=user.id, merged_id=entity_id)
    for sid, data in restores:
        await emit_event(
            session, company_id=company_id, entity_id=sid, entity_type="item", event_type="item.unmerged",
            data={"merged_into": entity_id, "restored_status": data["original_status"],
                  "source_doc_id": data.get("original_status_doc_id"),
                  "doc_number": data.get("original_status_doc_number"),
                  "source_line_entity_id": data.get("original_status_line_entity_id")},
            actor_id=user.id, location_id=None, source="api",
            idempotency_key=f"merge-undo:{entity_id}:{sid}", metadata_={},
        )
    await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="item", event_type="item.merge_undone",
        data={"source_entity_ids": source_ids}, actor_id=user.id, location_id=None, source="api",
        idempotency_key=f"merge-undo:{entity_id}", metadata_={},
    )
    await session.commit()
    return {"id": entity_id, "restored": source_ids}


@router.post("/{entity_id}/adjust", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory", "x-celerp-agent-key": "idempotency_key"}, summary="Adjust the quantity of an inventory item, such as after a count or damage.")
async def adjust_item(entity_id: str, payload: AdjustBody, company_id=Depends(get_current_company_id), _: None = require_permission("adjust_inventory"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    data = payload.model_dump(exclude_none=True, exclude={"returned_qty"})
    if payload.returned_qty is not None:
        row = (await lock_projections(session, company_id, [entity_id])).get(entity_id)
        done = await find_event_by_idempotency(session, company_id, payload.idempotency_key)
        if done is not None and (done.entity_id, done.event_type) == (entity_id, "item.quantity.adjusted"):
            return {"event_id": done.id}
        on_hand = to_decimal((row.state if row else {}).get("quantity") or 0)
        if to_decimal(payload.returned_qty) > on_hand:
            raise HTTPException(status_code=422, detail=t(
                "inventory.total_exceeds_available", total=f"{payload.returned_qty:g}", available=f"{on_hand:g}"))
        data["new_qty"] = float(on_hand - to_decimal(payload.returned_qty))
    entry = await adjust_item_quantity(
        session, company_id, user.id, entity_id, data,
        source="api", idempotency_key=payload.idempotency_key or str(uuid.uuid4()),
        # A return takes goods off the figure; it says nothing of what lies on the shelf.
        metadata={"reason": "supplier_return"} if payload.returned_qty is not None else None,
    )
    await session.commit()
    return {"event_id": entry.id}


@router.post("/{entity_id}/price", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-any-permission": ["set_inventory_prices", "edit_inventory"], "x-celerp-agent-result-permissions": ["edit_inventory", "set_inventory_prices"]}, summary="Set one price of an inventory item, such as its retail or cost price.")
async def set_item_price(entity_id: str, payload: PriceBody, company_id=Depends(get_current_company_id), user=Depends(get_current_user), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), session: AsyncSession = Depends(get_session)) -> dict:
    _price_lists, _base_name, _ = await get_price_config(session, company_id)
    # Guard both the conventional key ("trade_price") and the raw list name ("Trade"):
    # resolve_price honors a direct-name key first, so storing one would shadow the formula.
    if payload.price_type in derived_price_keys(_price_lists) or price_key(payload.price_type) in derived_price_keys(_price_lists):
        raise HTTPException(
            status_code=422,
            detail=t("inventory.err_price_derived", lists=_field_name(payload.price_type, _price_lists),
                     base=price_list_label(_base_name)),
        )
    # Setting a price requires set_inventory_prices, except that a draft's creator
    # (edit_inventory) authors its cost while it is still a draft - the same carve-out
    # patch_item applies, so the pricing tab's Cost card works for the person entering
    # the item. Sell prices stay gated, and the gate re-arms once the item is available.
    _proj = await get_item_projection(session, company_id, entity_id, lock=True)
    _is_draft = _status_of(_proj) == "draft"
    if not (is_cost_price_type(payload.price_type) and draft_cost_carveout(_is_draft, role, settings)):
        reject_price_change({payload.price_type}, role, settings)
    event = dict(
        entity_id=entity_id,
        event_type="item.pricing.set",
        data={**payload.model_dump(exclude_none=True),
              "old_price": replaced_price(_proj.state or {}, payload.price_type)},
        actor_id=user.id,
        source="api",
        idempotency_key=payload.idempotency_key or str(uuid.uuid4()),
    )
    if is_cost_price_type(payload.price_type):
        return await _restate_cost_or_409(session, company_id, **event)
    entry = await emit_event(session, company_id=company_id, entity_type="item", location_id=None, metadata_={}, **event)
    await session.commit()
    return {"event_id": entry.id}


@router.post("/{entity_id}/status", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory", "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-result-permissions": ["revert_items_to_draft"]}, summary="Change the status of an inventory item, such as available, on hold or sold.")
async def set_item_status(entity_id: str, payload: StatusBody, company_id=Depends(get_current_company_id), _: None = require_permission("edit_inventory"), user=Depends(get_current_user), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), session: AsyncSession = Depends(get_session)) -> dict:
    await reject_draft_status_change_via_generic_path(session, company_id, entity_id, payload.new_status)
    await assert_status_change_allowed(session, company_id, entity_id, payload.new_status, role, settings)
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="item",
        event_type="item.status.set",
        data={**payload.model_dump(exclude_none=True), **_kept(payload.new_status)},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=payload.idempotency_key or str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id}


async def assert_reservable(session: AsyncSession, company_id, entity_id: str, quantity: float,
                            release: bool = False) -> None:
    """A reservation holds part of an available lot: it grows only on an available lot, it
    moves by a positive quantity, and it stays between nothing and the lot's quantity.
    Judged on the locked row, so two reservations racing on one lot never over-commit it."""
    row = await lock_item(session, company_id, entity_id)
    if row is None:
        raise HTTPException(status_code=404, detail=t("inventory.err_item_not_found"))
    state = row.state or {}
    refuse_draft(state, entity_id)
    sku = state.get("sku") or entity_id
    status = status_value(state.get("status"))
    if not release and status != "available":
        raise HTTPException(status_code=409, detail=refusal(
            "item.reserve_not_available", f"{sku} is {status}: only available stock can be reserved.",
            sku=sku, status=status))
    change = -quantity if release else quantity
    held = float(state.get("quantity") or 0)
    reserved = float(state.get("reserved_quantity") or 0) + change
    if quantity <= 0 or not 0 <= reserved <= held:
        raise HTTPException(status_code=422, detail=refusal(
            "item.reserve_out_of_range",
            f"{sku} holds {held:g} with {reserved - change:g} reserved: a reservation change of "
            f"{change:g} would leave {reserved:g}, outside 0 to {held:g}.",
            sku=sku, held=f"{held:g}", reserved=f"{reserved - change:g}", change=f"{change:g}",
            result=f"{reserved:g}"))


@router.post("/{entity_id}/reserve", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory", "x-celerp-agent-key": "idempotency_key"}, summary="Reserve an inventory item for a customer so it is not sold to anyone else.")
async def reserve_item(entity_id: str, payload: ReserveBody, company_id=Depends(get_current_company_id), _: None = require_permission("edit_inventory"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    await assert_reservable(session, company_id, entity_id, payload.quantity)
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="item",
        event_type="item.reserved",
        data=payload.model_dump(exclude_none=True),
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=payload.idempotency_key or str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id}


@router.post("/{entity_id}/unreserve", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory", "x-celerp-agent-key": "idempotency_key"}, summary="Release the reservation on an inventory item.")
async def unreserve_item(entity_id: str, payload: ReserveBody, company_id=Depends(get_current_company_id), _: None = require_permission("edit_inventory"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    await assert_reservable(session, company_id, entity_id, payload.quantity, release=True)
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="item",
        event_type="item.unreserved",
        data=payload.model_dump(exclude_none=True),
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=payload.idempotency_key or str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id}


@router.post("/{entity_id}/expire", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory"}, summary="Mark an inventory item as expired.")
async def expire_item(entity_id: str, company_id=Depends(get_current_company_id), _: None = require_permission("adjust_inventory"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    await assert_expirable(session, company_id, entity_id)
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="item",
        event_type="item.expired",
        data=_kept("expired"),
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id}


# ── Import endpoint (CIF) ─────────────────────────────────────────────────────
# The request/result models and the committer body live in services.py so every
# transport shares one implementation; this route is the raw-event-batch transport.


@router.post("/import/batch", response_model=BatchImportResult, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "records[].idempotency_key", "x-celerp-agent-selection": "records", "x-celerp-agent-result-permissions": ["edit_inventory_amounts", "set_inventory_prices", "view_inventory_costs"]}, summary="Import a batch of inventory items, creating new ones and updating those that already exist.")
async def batch_import_items(
    body: BatchImportRequest,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("import_export_data"),
    __: None = require_permission("edit_inventory"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    auth: AuthContext = Depends(get_auth_context),
) -> BatchImportResult:
    """Batch-import CIF item records. Idempotent on idempotency_key. Max 500 per call.

    The raw-event-batch transport: records arrive already shaped by the caller.
    The writer is services.write_import_batch, shared with /import/rows and the
    agent /import/commit.
    """
    if (peer := await peer_batch(auth, session, body.records)) is not None:
        return BatchImportResult(**peer)
    role, settings = await _import_authority(session, company_id, user.id)
    return await commit_import_batch(session, company_id, user, role, settings, body)


# ---------------------------------------------------------------------------
# Import history + undo
# ---------------------------------------------------------------------------


@router.get("/import/batches", openapi_extra={"x-celerp-agent": True}, summary="List the item imports done in this company, newest first.")
async def list_import_batches(
    company_id=Depends(get_current_company_id),
    _: None = require_permission("import_export_data"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """List all import batches for this company, newest first."""
    from sqlalchemy import select as _select

    from celerp_inventory.models_import_batch import ImportBatch

    rows = (await session.execute(
        _select(ImportBatch)
        .where(ImportBatch.company_id == company_id)
        .order_by(ImportBatch.imported_at.desc())
    )).scalars().all()

    return {"batches": [
        {
            "id": str(b.id),
            "entity_type": b.entity_type,
            "filename": b.filename,
            "row_count": b.row_count,
            "status": b.status,
            "reversible": b.reversible,
            "imported_at": b.imported_at.isoformat(),
            "undone_at": b.undone_at.isoformat() if b.undone_at else None,
        }
        for b in rows
    ]}


async def _undoable_batch(session: AsyncSession, company_id, batch_uuid: uuid.UUID, *, lock: bool):
    """The company's import batch, refused when it is missing, already undone or not reversible.
    Only a batch of the company is read, so another company's batch is never locked."""
    from celerp_inventory.models_import_batch import ImportBatch

    query = select(ImportBatch).where(ImportBatch.id == batch_uuid, ImportBatch.company_id == company_id)
    if lock:
        query = query.with_for_update()
    batch = (await session.execute(query.execution_options(populate_existing=True))).scalar_one_or_none()
    if batch is None:
        raise HTTPException(status_code=404, detail=t("inventory.err_import_not_found"))
    if batch.status == "undone":
        raise HTTPException(status_code=409, detail=t("inventory.err_import_already_undone"))
    if not batch.reversible:
        raise HTTPException(status_code=409, detail={
            **catalog_refusal("inventory.err_import_not_reversible"), "code": "import_not_reversible"})
    return batch


@router.post("/import/batches/{batch_id}/undo", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory"}, summary="Undo an item import, removing the items it created and taking its stock off the books.")
async def undo_import_batch(
    batch_id: str,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("import_export_data"),
    __: None = require_permission("edit_inventory"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Undo an import: remove the items it created and take off the books exactly the
    opening stock it booked for them, in one step. Refused, with nothing changed, when the
    import did more than create those items (it is not reversible), an item was changed or
    used since, or its opening stock was booked another way, or the import's entry cannot be
    voided (a locked period)."""
    from datetime import datetime, timezone as _tz

    from celerp.models.ledger import LedgerEntry
    from celerp.services.auto_je import _void_je_if_posted

    try:
        batch_uuid = uuid.UUID(batch_id)
    except ValueError:
        raise HTTPException(status_code=404, detail=t("inventory.err_import_not_found"))
    # The company lock serialises this with any chunk still adding to the batch. The batch
    # is read first without a lock: its items are locked before it, in rank order, and the
    # locked batch must still list exactly those items.
    await lock_company(session, company_id)
    batch = await _undoable_batch(session, company_id, batch_uuid, lock=False)
    entity_ids = list(batch.entity_ids or [])
    entry_ids = list((await session.execute(select(Projection.entity_id).where(
        Projection.company_id == company_id,
        Projection.entity_id.startswith(f"je:auto:opening-stock:{batch.id}:", autoescape=True)))).scalars())
    # The import's entries before its items, as every writer of documents and items does.
    entries = list((await lock_projections(session, company_id, entry_ids)).values())
    rows = await lock_projections(session, company_id, entity_ids)
    batch = await _undoable_batch(session, company_id, batch_uuid, lock=True)
    if list(batch.entity_ids or []) != entity_ids:
        raise HTTPException(status_code=409, detail={
            **catalog_refusal("inventory.err_import_items_changed"), "code": "import_items_modified",
            "entity_ids": sorted(set(entity_ids) ^ set(batch.entity_ids or [])),
        })
    unexpected = sorted(e.entity_id for e in entries if (e.state or {}).get("status") != "posted")
    if unexpected:
        raise HTTPException(status_code=409, detail={
            **catalog_refusal("inventory.err_import_entry_changed"), "code": "import_entry_changed",
            "entity_ids": unexpected,
        })

    # Only what the import itself wrote may be on the items: their creation (with the
    # files a store's first sync pulled onto them), and the inventory account the
    # import's own entry booked them into.
    created_by_import = set(batch.idempotency_keys or [])
    booked_by_import: set[str] = set()
    # Files the import attached itself go with their items: {entity id: {file id: mime}}.
    own_files: dict[str, dict[str, str]] = {}
    modified = {eid for eid, row in rows.items() if row.entity_type != "item"}
    for eid, event_type, key, meta, data in (await session.execute(
        select(LedgerEntry.entity_id, LedgerEntry.event_type, LedgerEntry.idempotency_key, LedgerEntry.metadata_,
               LedgerEntry.data)
        .where(LedgerEntry.company_id == company_id, among(LedgerEntry.entity_id, entity_ids)))).all():
        if key in created_by_import:
            if event_type == "item.file.attached":
                own_files.setdefault(eid, {})[(data or {}).get("file_id")] = (data or {}).get("mime", "")
            continue
        if event_type == RECORDED and (meta or {}).get("recorded_by") == "opening stock":
            booked_by_import.add(eid)
            continue
        modified.add(eid)
    modified |= {eid for eid, row in rows.items()
                 if (row.state or {}).get(LOT_ACCOUNT_FIELD) and eid not in booked_by_import}
    modified |= await depended_on(session, company_id, {e: [e] for e in entity_ids},
                                  besides=[e.entity_id for e in entries],
                                  own_files={e: set(files) for e, files in own_files.items()})
    if modified:
        raise HTTPException(
            status_code=409,
            detail={
                **catalog_refusal("inventory.err_import_items_changed"), "code": "import_items_modified",
                "entity_ids": sorted(modified),
            },
        )

    # The entry comes off first: a locked period refuses it before anything is removed.
    for entry in entries:
        await _void_je_if_posted(
            session, company_id=company_id, user_id=user.id, doc_id=str(batch.id), je_id=entry.entity_id,
            idem_key=f"import-undo:{entry.entity_id}", reason="Import undone", trigger="item.import-undone")
    await erase_items(session, company_id, entity_ids)
    batch.status = "undone"
    # Release the operation so the same source can be imported again as a new entry.
    batch.operation_key = None
    batch.undone_at = datetime.now(_tz.utc)
    batch.undone_by = user.id
    await session.commit()
    from celerp.services.attachments import delete_stored_file
    for files in own_files.values():
        for file_id, mime in files.items():
            try:
                await delete_stored_file(str(company_id), file_id, mime)
            except Exception:
                logging.getLogger(__name__).warning(
                    "could not delete stored file %s of an undone import", file_id)

    return {
        "ok": True,
        "removed": len(entity_ids),
    }


# ---------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------

def _fmt_ts(val) -> str:
    """Ensure timestamps are ISO 8601 UTC with Z suffix."""
    if not val:
        return ""
    s = str(val).strip()
    if not s:
        return ""
    if s.endswith("Z"):
        return s
    if s.endswith("+00:00"):
        return s[:-6] + "Z"
    return s.rstrip() + "Z"


@router.get(
    "/export/csv",
    dependencies=[require_permission("view_inventory"), require_permission("import_export_data")],
    openapi_extra={"x-celerp-agent": True, "x-celerp-agent-field-visibility": True, "x-celerp-agent-result-permissions": ["edit_inventory", "view_documents", "view_inventory_costs"], "x-celerp-agent-download": "/inventory/export/csv"},
    summary="Download the item list as a CSV file, with the same filters as the list.",
)
async def export_items_csv(
    request: Request,
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    filters: ItemListFilters = Depends(item_list_filters),
    cols: str | None = None,
) -> StreamingResponse:
    """The item list as CSV: the list's filters and order, every matching row (pagination never
    applies) and, via ``cols``, the columns the screen shows in the order it shows them."""
    from celerp.services.field_schema import get_effective_field_schema

    price_config = await get_price_config(session, company_id)
    can_see_costs = role_has_permission(settings, role, "view_inventory_costs")
    # The column universe: the default export set, the effective schema (the filtered category's
    # when exactly one is selected, else the base item schema plus every category's fields, as
    # the All view's column manager offers them) and the derived money columns.
    single_cat = filters.category if filters.category and "," not in filters.category else None
    schema = await get_effective_field_schema(session, company_id, category=single_cat)
    category_fields: list[dict] = [] if single_cat else [
        fld for fields in (settings.get("category_schemas") or {}).values() for fld in fields
    ]
    price_cols = [price_key(pl["name"]) for pl in price_config[0] if pl.get("name")]
    default_cols = ["id", "sku", "name", "category", "quantity", "status"] + price_cols + [
        "weight", "weight_unit", "pieces", "sell_by", "barcode", "gtin", "rfid_epc", "hs_code",
        "purchase_sku", "purchase_name", "purchase_unit", "purchase_conversion_factor",
        "created_at", "updated_at",
    ]
    virtual = {fld["key"]: fld["paired_with"] for fld in schema if fld.get("virtual") and fld.get("paired_with")}
    # Image fields are list-only previews with no CSV representation.
    allowed = set(default_cols) | {
        fld["key"] for fld in schema + category_fields if fld.get("type") != "image"
    } | {"holding_value", "sold_price"}
    # The columns are settled before the rows are fetched, so an unknown column costs no query.
    out_cols = resolve_export_cols(cols, default_cols, allowed)
    listed = await query_items(session, company_id, role, filters, _attr_filters(request))

    # A column the role may not see leaves the header, not just the cells: the rows were already
    # stripped by the list pipeline, so this keeps the header honest. A cost-list column such as
    # landed_price is not a key apply_field_visibility names, so it is dropped here by list name,
    # and a virtual total follows the column it pairs with.
    probe_keys = set(out_cols) | {virtual[c] for c in out_cols if c in virtual}
    visible = set(apply_item_visibility([{k: 1 for k in probe_keys}], role, schema, can_see_costs)[0])
    if not can_see_costs:
        visible -= {price_key(pl["name"]) for pl in price_config[0] if pl.get("name") and is_cost_list_name(pl["name"])}
    out_cols = [c for c in out_cols if c in visible and virtual.get(c, c) in visible]

    unit_map = build_unit_map(await read_company_units(session, company_id))
    currency = settings.get("currency") or "USD"

    def _rows():
        for it in listed["items"]:
            row = dict(it)
            if row.get("cost_price") is not None:
                row["cost_price"] = exported_cost_text(row, per_unit=True)
            # A virtual total the row does not carry is what the table shows: the lot's whole value
            # for the cost total, else the price times the quantity, at the currency's precision.
            for total_key, price_col in virtual.items():
                if total_key in row:
                    continue
                if total_key == "cost_price_total" and row.get("cost_total") not in (None, ""):
                    row[total_key] = exported_cost_text(row)
                elif row.get(price_col) not in (None, ""):
                    row[total_key] = money_text(
                        to_decimal(row[price_col]) * to_decimal(row.get("quantity") or 0), currency)
            # The measure the sell unit already IS derives from quantity: the stored companion
            # field is absent on fresh items and can go stale after sales. Matches the table
            # (shown_net_weight), so a weight kept in another weight unit exports as stored.
            sell_by = row.get("sell_by")
            if is_weight_unit(sell_by, unit_map):
                weight, row["weight_unit"] = shown_net_weight(row, unit_map)
                row["weight"] = "" if weight is None else weight
            elif is_pieces_unit(sell_by, unit_map):
                row["pieces"] = row.get("quantity", "")
            row["created_at"] = _fmt_ts(row.get("created_at"))
            row["updated_at"] = _fmt_ts(row.get("updated_at"))
            yield row

    return StreamingResponse(
        csv_stream(out_cols, _rows()),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=items.csv"},
    )


def setup_api_routes(app) -> None:
    from celerp_inventory.routes_attachments import router as attachments_router
    # attachments_router first: its specific sub-paths (e.g. /files/{id}) must
    # be registered before the catch-all /{entity_id} route in the main router.
    app.include_router(attachments_router, prefix="/items", tags=["attachments"])
    app.include_router(router, prefix="/items", tags=["items"])
    from celerp.importers.sinks import register_sink
    from celerp_inventory.migration_sink import SINK
    register_sink(SINK)
