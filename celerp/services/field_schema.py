# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Kernel service: effective item field schema resolution.

Extracted from routers/companies.py so celerp-inventory module can import
it without a cross-module router dependency.
"""
from __future__ import annotations

import uuid as _uuid

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import CONSIGNOR_FIELD, CONSIGNOR_PAYABLE_FIELD, LOT_ACCOUNT_FIELD, ON_BOOKS_FIELD, refusal
from celerp.localization.pack_fields import hs_code_label, pack_fields
from celerp.models.company import Company
from celerp.services.cost_visibility import COST_DERIVED_ITEM_KEYS
from celerp.services.units import SEALED_NET_WEIGHT
from celerp.services.pricing import PRICE_LISTS_FALLBACK, is_cost_list_name, is_derived, price_key, price_lists_in
from ui.i18n import field_label_key

# Reserved system value for a field whose sources disagreed and cannot be reconciled (e.g. a merge
# of items holding different values for a dropdown or custom attribute). There is ONE canonical form,
# "Mixed", stored and displayed verbatim — no separate lowercase sentinel vs capitalized label.
MIXED_VALUE = "Mixed"

# Category presets in earlier releases kept a lot's weight (in grams) and origin under their own
# attribute keys; the core fields own both now. The one mapping every reader goes through.
LEGACY_CATEGORY_FIELDS: dict[str, str] = {"weight_g": "weight", "origin_country": "country_of_origin"}

# Item amount fields hand-edited on the item surface, gated by the
# edit_inventory_amounts permission. One source of truth, mirroring the
# COST_ITEM_KEYS precedent in celerp.services.cost_visibility.
AMOUNT_ITEM_KEYS: frozenset[str] = frozenset({"quantity", "weight", "pieces", "gross_weight"})

# Item keys only the app's own item events write: the cost components derived from cost_total
# and landed cost, reservation and fulfilment counters, lineage and document links, files, the
# lot's inventory account, consignor payable, consignor and books state, ownership, expiry, catalog aliases and the
# net-weight record the event writer seals (units.SEALED_NET_WEIGHT). A create, an
# import or an edit may set cost_total and the prices (permission-gated), never these.
SYSTEM_ITEM_KEYS: frozenset[str] = COST_DERIVED_ITEM_KEYS | {
    "entity_id", "company_id", "reserved_quantity", "quantity_fulfilled",
    "children", "child_skus", "merged_into", "merged_from", "split_from", "transformed_from", "returned_from", "transformed_into",
    "fulfilled_for_docs", "status_doc_id", "status_doc_number", "status_line_entity_id",
    "manufacturing_order_id", "files", "attachments", "preview_image_id",
    LOT_ACCOUNT_FIELD, CONSIGNOR_PAYABLE_FIELD, CONSIGNOR_FIELD, ON_BOOKS_FIELD, "consignment_flag", "is_expired", "_catalog_sku_aliases",
    SEALED_NET_WEIGHT,
}


def reject_system_item_fields(data: dict) -> None:
    """Refuse item data from outside the app that names a SYSTEM_ITEM_KEYS field, at the top
    level or under attributes. Called where item data enters (create, edit, import); the
    app's own events set these fields, so emit_event never calls it."""
    attributes = data.get("attributes")
    keys = set(data) | (set(attributes) if isinstance(attributes, dict) else set())
    managed = sorted(SYSTEM_ITEM_KEYS & keys)
    if managed:
        fields = ", ".join(managed)
        raise HTTPException(status_code=422, detail=refusal(
            "item.app_owned_fields",
            f"These fields are set by the app and cannot be entered: {fields}. Remove them and try again.",
            fields=fields))


def out_of_category_keys(settings: dict, category: str) -> set[str]:
    """The category attributes an item of ``category`` does not define: keys some other
    category's schema defines that neither the item schema nor ``category``'s own schema
    does. Empty for an item with no category or a category with no schema, as the
    inventory table resolves its cells. The one rule behind the write refusal
    (refuse_out_of_category_attributes) and the inventory table's not-applicable cells."""
    schemas = all_category_schemas(settings)
    own = schemas.get(category) if category else None
    if not isinstance(own, list):
        return set()
    return (set(union_category_attr_keys(schemas)) - {f["key"] for f in effective_field_schema(settings)}
            - {f.get("key") for f in own})


def out_of_category_refusal(category: str, attributes: str) -> dict:
    """The refusal for values of ``attributes`` on an item of ``category``, as the write
    boundary sends it and the inventory table shows it on a not-applicable cell."""
    return refusal(
        "item.attribute_not_in_category",
        f"The {category} category has no {attributes} attribute. Add it to {category} in "
        f"Settings > Inventory > Categories, or leave it empty.",
        attributes=attributes, category=category)


def refuse_out_of_category_attributes(settings: dict, after: dict, held: list[dict]) -> None:
    """Refuse an item write that gives a category attribute (out_of_category_keys) a value
    the item's resulting category does not define. A value one of ``held`` (the item's
    attributes before the write, or those of the lots a new lot came from) already carries
    passes, and an empty value always does, so an item holding such a value from before
    keeps taking every other edit and can always be cleared. Called for every live item
    write (events.engine._item_applied)."""
    category = after.get("category") or ""
    attrs = after.get("attributes") or {}
    bad = sorted(k for k in out_of_category_keys(settings, category) & attrs.keys()
                 if attrs[k] not in (None, "") and all(h.get(k) != attrs[k] for h in held))
    if bad:
        raise HTTPException(status_code=422, detail=out_of_category_refusal(category, ", ".join(bad)))

# Fields whose edit is gated by edit_inventory_amounts. Superset of the numeric
# amount keys with sell_by added: changing the sell unit rewrites quantity, so it
# carries the same authority as editing an amount directly. Kept distinct from
# AMOUNT_ITEM_KEYS, which also drives the non-negative numeric validator on create
# and import - sell_by is a unit string and must never reach that float() path.
AMOUNT_EDIT_GATED_KEYS: frozenset[str] = AMOUNT_ITEM_KEYS | {"sell_by"}

# Schema-field keys for the canonical cost price list, stripped from /me/item-schema
# for callers without view_inventory_costs. Distinct from cost_visibility.COST_ITEM_KEYS,
# which names the item-DATA keys (cost_total, not the virtual schema key cost_price_total).
COST_SCHEMA_KEYS: frozenset[str] = frozenset({"cost_price", "cost_price_total"})

# Default price lists (used when company has none configured)
# Base schema fields (without price columns - those are injected dynamically)
_BASE_FIELDS: list[dict] = [
    {"key": "thumbnail",         "label": "Image",             "type": "image",  "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": -1, "show_in_table": False, "label_key": "field.label.thumbnail"},
    {"key": "sku",               "label": "SKU",               "type": "text",   "editable": True,  "required": True,  "options": [],                                            "visible_to_roles": [],               "position": 0,  "show_in_table": True, "label_key": "field.label.sku"},
    {"key": "name",              "label": "Name",              "type": "text",   "editable": True,  "required": True,  "options": [],                                            "visible_to_roles": [],               "position": 1,  "show_in_table": True, "label_key": "field.label.name"},
    {"key": "category",          "label": "Category",          "type": "text",   "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 2,  "show_in_table": True, "label_key": "field.label.category"},
    {"key": "quantity",          "label": "Qty",               "type": "number", "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 3,   "show_in_table": True,  "tooltip_key": "field.tooltip.quantity", "label_key": "field.label.quantity"},
    {"key": "sell_by",           "label": "Sell Unit",         "type": "text",   "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 3.05,"show_in_table": False, "tooltip_key": "field.tooltip.sell_by", "label_key": "field.label.sell_by"},
    {"key": "weight",            "label": "Net Weight",        "type": "number", "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 3.02, "show_in_table": False,  "tooltip_key": "field.tooltip.weight", "label_key": "field.label.weight"},
    {"key": "weight_unit",       "label": "Net Weight Unit",   "type": "text",   "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 3.15,"show_in_table": False, "tooltip_key": "field.tooltip.weight_unit", "label_key": "field.label.weight_unit"},
    {"key": "pieces",            "label": "Pieces",            "type": "number", "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 3.06,"show_in_table": False,  "tooltip_key": "field.tooltip.pieces", "label_key": "field.label.pieces"},
    {"key": "reorder_point",     "label": "Reorder Point",     "type": "number", "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 3.7, "show_in_table": False, "tooltip_key": "field.tooltip.reorder_point", "label_key": "field.label.reorder_point"},
    {"key": "reorder_qty",       "label": "Reorder Qty",       "type": "number", "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 3.72,"show_in_table": False, "tooltip_key": "field.tooltip.reorder_qty", "label_key": "field.label.reorder_qty"},
    {"key": "gross_weight",      "label": "Gross Weight",      "type": "number", "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 3.25,"show_in_table": False, "tooltip_key": "field.tooltip.gross_weight", "label_key": "field.label.gross_weight"},
    {"key": "gross_weight_unit", "label": "Gross Weight Unit", "type": "text",   "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 3.3, "show_in_table": False, "tooltip_key": "field.tooltip.gross_weight_unit", "label_key": "field.label.gross_weight_unit"},
    {"key": "inventory_type",    "label": "Inventory Type",    "type": "select", "editable": True,  "required": False, "options": ["stocked", "component", "non_stocked", "service", "freight"], "visible_to_roles": [],               "position": 4.2, "show_in_table": False, "tooltip_key": "field.tooltip.inventory_type", "label_key": "field.label.inventory_type"},
    {"key": "allow_splitting",   "label": "Allow Splitting",   "type": "bool",   "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 4.5, "show_in_table": False, "tooltip_key": "field.tooltip.allow_splitting", "label_key": "field.label.allow_splitting"},
    {"key": "default_sell_qty",  "label": "Default Sell Qty",  "type": "select", "editable": True,  "required": False, "options": ["full"],                                       "visible_to_roles": [],               "position": 4.55, "show_in_table": False, "tooltip_key": "field.tooltip.default_sell_qty", "label_key": "field.label.default_sell_qty"},
    {"key": "pick_method",       "label": "Stock Cutting",     "type": "select", "editable": True,  "required": False, "options": ["default", "fifo", "fefo", "lifo"], "visible_to_roles": [],               "position": 4.6, "show_in_table": False, "tooltip_key": "field.tooltip.pick_method", "label_key": "field.label.pick_method"},
    {"key": "location_name",     "label": "Location",          "type": "text",   "editable": False, "required": False, "options": [],                                            "visible_to_roles": [],               "position": 5,  "show_in_table": True,  "tooltip_key": "field.tooltip.location_name", "label_key": "field.label.location_name"},
    # Price columns are injected dynamically at position 6+ by _inject_price_columns()
    # Read-only: status changes only through dedicated actions (Make Available, Revert
    # to Draft), never a free-form dropdown edit - same convention as document status.
    {"key": "status",            "label": "Status",            "type": "status", "editable": False, "required": False, "options": [], "visible_to_roles": [],               "position": 2.5, "show_in_table": True, "label_key": "field.label.status"},
    {"key": "short_description", "label": "Short Description", "type": "text",   "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 101, "show_in_table": False, "label_key": "field.label.short_description"},
    {"key": "description",       "label": "Description",       "type": "text",   "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 102, "show_in_table": False, "label_key": "field.label.description"},
    {"key": "notes",             "label": "Notes",             "type": "text",   "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 103, "show_in_table": False, "label_key": "field.label.notes"},
    {"key": "barcode",           "label": "Barcode",           "type": "text",   "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 104, "show_in_table": False,  "tooltip_key": "field.tooltip.barcode", "label_key": "field.label.barcode"},
    {"key": "gtin",              "label": "GTIN / UPC / EAN",  "type": "text",   "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 104.1, "show_in_table": False, "tooltip_key": "field.tooltip.gtin", "label_key": "field.label.gtin"},
    {"key": "rfid_epc",          "label": "RFID / EPC",        "type": "text",   "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 104.2, "show_in_table": False, "tooltip_key": "field.tooltip.rfid_epc", "label_key": "field.label.rfid_epc"},
    {"key": "hs_code",           "label": "HS Code",           "type": "text",   "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 104.5, "show_in_table": False, "tooltip_key": "field.tooltip.hs_code", "label_key": "field.label.hs_code"},
    {"key": "country_of_origin", "label": "Country of Origin", "type": "text",   "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 104.52,"show_in_table": False, "tooltip_key": "field.tooltip.country_of_origin", "label_key": "field.label.country_of_origin"},
    {"key": "preferred_supplier","label": "Preferred Supplier","type": "text",   "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 104.54,"show_in_table": False, "tooltip_key": "field.tooltip.preferred_supplier", "label_key": "field.label.preferred_supplier"},
    {"key": "batch_no",          "label": "Batch / Lot No",    "type": "text",   "editable": True,  "required": False, "options": [],                                            "visible_to_roles": [],               "position": 104.55,"show_in_table": False, "tooltip_key": "field.tooltip.batch_no", "label_key": "field.label.batch_no"},
    {"key": "purchase_sku",              "label": "Purchase SKU",              "type": "text",   "editable": True,  "required": False, "options": [],  "visible_to_roles": [],  "position": 104.6, "show_in_table": False, "tooltip_key": "field.tooltip.purchase_sku", "label_key": "field.label.purchase_sku"},
    {"key": "purchase_name",             "label": "Purchase Name",             "type": "text",   "editable": True,  "required": False, "options": [],  "visible_to_roles": [],  "position": 104.7, "show_in_table": False, "tooltip_key": "field.tooltip.purchase_name", "label_key": "field.label.purchase_name"},
    {"key": "purchase_unit",             "label": "Purchase Unit",             "type": "text",   "editable": True,  "required": False, "options": [],  "visible_to_roles": [],  "position": 104.8, "show_in_table": False,  "tooltip_key": "field.tooltip.purchase_unit", "label_key": "field.label.purchase_unit"},
    {"key": "purchase_conversion_factor","label": "Conversion Factor",         "type": "number", "editable": True,  "required": False, "options": [],  "visible_to_roles": [],  "position": 104.9, "show_in_table": False, "tooltip_key": "field.tooltip.purchase_conversion_factor", "label_key": "field.label.purchase_conversion_factor"},
    {"key": "created_at",        "label": "Created",           "type": "date",   "editable": False, "required": False, "options": [],                                            "visible_to_roles": [],               "position": 107, "show_in_table": False, "label_key": "field.label.created_at"},
    {"key": "updated_at",        "label": "Updated",           "type": "date",   "editable": False, "required": False, "options": [],                                            "visible_to_roles": [],               "position": 108, "show_in_table": False, "label_key": "field.label.updated_at"},
]

# Built-in fields keyed for O(1) lookup when rehydrating stripped metadata.
_BASE_FIELD_BY_KEY: dict[str, dict] = {f["key"]: f for f in _BASE_FIELDS}


def builtin_label_keys() -> dict[str, str]:
    """The translation key of each built-in item field's label, keyed by field key.
    The single source every item import screen names its targets from."""
    return {f["key"]: f["label_key"] for f in _BASE_FIELDS if f.get("label_key")}


def _rehydrate_builtin_metadata(schema: list[dict]) -> list[dict]:
    """Reattach canonical label_key/tooltip_key to built-in fields.

    The item schema PATCH model does not carry label_key or tooltip_key, so a
    company that customizes its schema stores built-in fields stripped of both.
    Reattach them from _BASE_FIELDS, keyed strictly on built-in membership so
    custom fields and dynamic price columns are never touched. label_key is
    restored only when the stored label still equals the canonical English label
    (a user-renamed built-in keeps its literal label and is never translated);
    tooltip_key is restored for every built-in key, since there is no
    custom-tooltip edit path. Idempotent: a field that already carries a key is
    left as-is."""
    out: list[dict] = []
    for f in schema:
        base = _BASE_FIELD_BY_KEY.get(f.get("key"))
        if base is None:
            out.append(f)
            continue
        updated = dict(f)
        if ("label_key" not in updated and base.get("label_key")
                and updated.get("label") == base.get("label")):
            updated["label_key"] = base["label_key"]
        if "tooltip_key" not in updated and base.get("tooltip_key"):
            updated["tooltip_key"] = base["tooltip_key"]
        out.append(updated)
    return out


def _rehydrate_category_label_keys(fields: list[dict]) -> list[dict]:
    """Reattach the label_key of each category field whose label is still a library
    label (the category PATCH model drops it, as it does for built-ins), so the field
    reads in the user's language; a renamed field keeps its literal label."""
    out = []
    for f in fields:
        key = None if "label_key" in f else field_label_key(f.get("label") or "")
        out.append({**f, "label_key": key} if key else f)
    return out


def _inject_price_columns(base: list[dict], price_lists: list[dict]) -> list[dict]:
    """Insert a money column for each price list after position 5 (location).

    For every cost-type price list (e.g. "Cost"), a paired virtual column
    ``<key>_total`` is injected immediately after it (position + 0.01).
    This column displays ``unit_price × quantity`` and is never stored.
    """
    existing_keys = {f["key"] for f in base}
    # The list opens with the main sell price; the other price lists are in Columns.
    main = next((pl.get("name", "") for pl in price_lists if not is_cost_list_name(pl.get("name", ""))), None)
    price_cols = []
    for i, pl in enumerate(price_lists):
        name = pl.get("name", "")
        key = price_key(name)
        if key in existing_keys:
            continue  # already present (stored schema round-trip)
        # "Cost" price lists are restricted to admin/manager
        restricted = is_cost_list_name(name)
        pos = 6 + i
        price_cols.append({
            "key": key,
            "label": name,
            "type": "rate",  # a unit price is a rate (may carry > currency precision); total stays money
            "editable": not is_derived(pl),  # derived lists are computed, never edited per item
            "required": False,
            "options": [],
            "visible_to_roles": ["admin", "manager"] if restricted else [],
            "position": pos,
            "show_in_table": name == main,
        })
        if restricted:
            # Virtual total column: always paired with the cost price column
            price_cols.append({
                "key": f"{key}_total",
                "label": f"{name} (Total)",
                "type": "money",
                "editable": True,
                "required": False,
                "options": [],
                "visible_to_roles": ["admin", "manager"],
                "position": pos + 0.01,
                "show_in_table": False,
                "virtual": True,           # never stored; computed at render time
                "paired_with": key,        # always moves with this field
            })
    return sorted(base + price_cols, key=lambda f: f.get("position", 999))


def cost_columns(price_lists: list[dict]) -> list[dict]:
    """The cost schema columns (cost_price and its virtual total) generated for the given
    price lists, empty if none is a cost list. Used to re-inject the cost fields that the
    company-scoped /me/item-schema strips, for a draft whose cost is item-visible - the
    single source the schema endpoint would have produced, never a hand-built copy."""
    return [f for f in _inject_price_columns([], price_lists) if f.get("key") in COST_SCHEMA_KEYS]


def all_category_schemas(company_settings: dict) -> dict:
    """Every category's attribute schema, keyed by category name.

    Defaults contributed by the modules the company uses (the
    ``category_schema`` slot) merged with the company's own
    ``category_schemas``, which win.
    """
    from celerp.modules.registry import uses_module
    from celerp.modules.slots import get as get_slot

    merged: dict = {}
    for contrib in get_slot("category_schema"):
        cat = contrib.get("category")
        if cat and cat not in merged and uses_module(company_settings, contrib.get("_module")):
            merged[cat] = contrib.get("fields") or []
    merged.update(company_settings.get("category_schemas") or {})
    return {cat: _rehydrate_category_label_keys(fields) if isinstance(fields, list) else fields
            for cat, fields in merged.items()}


def union_category_attr_keys(cat_schemas: dict) -> list[str]:
    """The deduplicated union of attribute keys across all category schemas.

    Stable-ordered (first appearance), so the import mapper offers and suggests
    the same category attributes on every transport.
    """
    seen: dict[str, None] = {}
    for fields in cat_schemas.values():
        if not isinstance(fields, list):
            continue
        for field in fields:
            key = field.get("key") or ""
            if key and key not in seen:
                seen[key] = None
    return list(seen)


# The schema field types whose stored values are numeric, so a field of one of these
# types is range/exact scope-searchable and classified numeric on merge. Single source
# for that classification, consumed by the inventory search and merge paths.
NUMERIC_SCHEMA_TYPES: frozenset[str] = frozenset({"number", "money", "rate", "weight"})

# Field keys a company can never hide through a visible_to_roles override. status drives
# lifecycle membership filtering (sold/archived/draft) that runs BEFORE field visibility
# in list_items, so a role-restricted status would be a membership oracle: probing
# ?status=sold against the default view discloses the hidden value. Forcing an empty
# visible_to_roles keeps that pre-visibility filter safe.
NON_HIDEABLE_FIELD_KEYS: frozenset[str] = frozenset({"status"})

# Backward-compatible constant: base fields + default price columns
DEFAULT_ITEM_SCHEMA: list[dict] = _inject_price_columns(_BASE_FIELDS, PRICE_LISTS_FALLBACK)


def _with_missing_defaults(stored: list[dict], defaults: list[dict]) -> list[dict]:
    """*stored* plus every default field it lacks, each placed directly after the
    default that precedes it (at the start when none does), so a field added to the
    defaults lands where it belongs in a customised schema rather than at the end."""
    out = list(stored)
    keys = {f["key"] for f in out}
    prev: str | None = None
    for f in defaults:
        if f["key"] not in keys:
            out.insert(next((i + 1 for i, g in enumerate(out) if g["key"] == prev), 0), f)
            keys.add(f["key"])
        prev = f["key"]
    return out


async def get_effective_field_schema(
    session: AsyncSession, company_id, category: str | None = None, entity: str = "item"
) -> list[dict]:
    """Return the effective field schema of ``entity`` (item, contact, document) for the
    given company/category. Contacts and documents carry only the country pack's fields.

    Price columns are dynamically generated from the company's configured
    price lists (settings["price_lists"]), not hardcoded.

    If the stored schema is missing default fields (e.g. after a partial PATCH),
    missing defaults are added after their default predecessor so clients always see
    the full set in order.
    """
    co = await session.get(
        Company,
        _uuid.UUID(str(company_id)) if isinstance(company_id, str) else company_id,
    )
    if co is None:
        return DEFAULT_ITEM_SCHEMA if entity == "item" else []
    return effective_field_schema(co.settings or {}, category, entity)


def _pack_schema_fields(settings: dict, entity: str, position: float) -> list[dict]:
    """The country pack's ``entity`` fields as schema rows, after ``position``."""
    return [{"key": row["key"], "label": row["label"], "type": row.get("type", "text"),
             "editable": True, "required": False, "options": [], "visible_to_roles": [],
             "position": position + i / 100, "show_in_table": False}
            for i, row in enumerate(pack_fields(settings, entity), start=1)]


def _with_pack_item_fields(settings: dict, schema: list[dict]) -> list[dict]:
    """``schema`` with the pack's commodity code label on ``hs_code`` (a label the company
    renamed stays), its ``service_label`` for a chapter 99 code, and the pack's item fields
    it lacks after the last field."""
    label = hs_code_label(settings)
    service = hs_code_label(settings, "99")
    service = service if service != label else None
    out = [{k: v for k, v in f.items() if k != "label_key"} | {"label": label, "service_label": service}
           if label and f["key"] == "hs_code" and f.get("label_key") else f for f in schema]
    keys = {f["key"] for f in out}
    last = max((f.get("position") or 0 for f in out), default=0)
    return out + [f for f in _pack_schema_fields(settings, "item", last) if f["key"] not in keys]


def effective_field_schema(settings: dict, category: str | None = None, entity: str = "item") -> list[dict]:
    """The effective ``entity`` field schema the company settings ``settings`` give (get_effective_field_schema)."""
    if entity != "item":
        return _pack_schema_fields(settings, entity, 0)
    # Build base schema: stored fields + any missing _BASE_FIELDS defaults
    stored: list[dict] = settings.get("item_schema") or _BASE_FIELDS
    price_lists = price_lists_in(settings)
    # Inject price columns (idempotent - skips already-present keys)
    stored_with_prices = _inject_price_columns(stored, price_lists)
    full_defaults = _inject_price_columns(_BASE_FIELDS, price_lists)
    base_schema = _with_missing_defaults(stored_with_prices, full_defaults)

    # Price-column editability is config-driven only: a derived list's column is read-only,
    # a manual list's is editable. This must win over any stored schema round-trip captured
    # while the list's derived state was different.
    editable_by_key = {price_key(pl.get("name", "")): not is_derived(pl) for pl in price_lists}
    base_schema = [
        {**f, "editable": editable_by_key[f["key"]]} if f["key"] in editable_by_key else f
        for f in base_schema
    ]

    # Status is never a free-form dropdown, regardless of a stored schema round-trip
    # captured before this became a hard rule.
    base_schema = [
        {**f, "editable": False, "options": []} if f["key"] == "status" else f
        for f in base_schema
    ]

    if category:
        cat_schemas: dict[str, list[dict]] = settings.get("category_schemas") or {}
        cat_fields: list[dict] = _rehydrate_category_label_keys(cat_schemas.get(category) or [])
        if cat_fields:
            keys_in_cat = {f["key"] for f in cat_fields}
            merged = [f for f in base_schema if f["key"] not in keys_in_cat]
            merged.extend(cat_fields)
            base_schema = merged

    # Non-hideable fields carry an empty visible_to_roles no matter what a stored base or
    # category override set. Applied at the single exit so both paths are covered.
    base_schema = [
        {**f, "visible_to_roles": []} if f["key"] in NON_HIDEABLE_FIELD_KEYS else f
        for f in base_schema
    ]
    return _with_pack_item_fields(settings, _rehydrate_builtin_metadata(base_schema))


def field_visibility(settings: dict) -> dict[str, list[str]]:
    """The item field visibility config ``settings`` give: the roles each restricted
    field is visible to (``visible_to_roles``), by ``category/key`` (no category: the
    base schema), over the base schema and each category's own."""
    categories = (None, *((settings or {}).get("category_schemas") or {}))
    return {
        f"{category or ''}/{field['key']}": sorted(field["visible_to_roles"])
        for category in categories
        for field in effective_field_schema(settings or {}, category)
        if field.get("visible_to_roles")
    }
