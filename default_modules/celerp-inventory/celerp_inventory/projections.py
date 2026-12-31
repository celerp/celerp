# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

from copy import deepcopy

from celerp.accounting_roles import (
    CONSIGNOR_FIELD, CONSIGNOR_PAYABLE_FIELD, INCOME_ACCOUNT_FIELD, LOT_ACCOUNT_FIELD, ON_BOOKS_FIELD, RECOGNIZE_FIELD)
from celerp.services.money import money_total, round_basis, to_decimal, to_float
from celerp.services.goods_cost import GOODS_COST_UNKNOWN
from celerp.services.cost_visibility import COST_ITEM_KEYS
from celerp.services.field_schema import LEGACY_CATEGORY_FIELDS
from celerp.services.units import NET_WEIGHT_WRITES, SEALED_NET_WEIGHT, WEIGHT_FIELDS

# Maps old weight_unit abbreviations to new unit names
_WEIGHT_UNIT_MAP: dict[str, str] = {
    "ct": "carat",
    "g": "gram",
    "kg": "kg",
    "oz": "oz",
    "lb": "lb",
}

_IMAGE_MIME_PREFIXES = ("image/",)

# Statuses where an item is available for operations (split, transform, etc.)
# Allowlist by design: unknown/new statuses are unavailable until explicitly added here.
# is_item_available() is the single source of truth — derive at read time, never store.
_ACTIVE_STATUSES: frozenset[str] = frozenset({"available", "active"})
# The status an item holds until something sets one; state without a status reads as this.
DEFAULT_ITEM_STATUS = "available"
# The statuses a lot can be written off from: stock free to use, and an expired lot, which is
# still on the books until it is written off.
WRITE_OFF_FROM = frozenset({DEFAULT_ITEM_STATUS, "expired"})


def writable_off(state: dict | None) -> bool:
    """Whether the Write off stock terminal takes a lot: its stock is on the books and its
    status is one it can be written off from (WRITE_OFF_FROM)."""
    from celerp.services.lot_origin import in_stock
    s = state or {}
    return in_stock(s) and (s.get("status") or DEFAULT_ITEM_STATUS) in WRITE_OFF_FROM

# ── Core vs attribute partition (single source of truth for the WRITE side) ──────────────────────
# Keys that live at the TOP LEVEL of item state: identity, quantities, cost bases, lifecycle markers,
# relationships, files, and system fields. EVERYTHING ELSE is a category attribute and belongs under
# state["attributes"] — including `pieces`. Per-price-list fields (`*_price` / `*_price_total`) also
# stay top-level and are matched by suffix in `is_core_item_key`.
#
# Reads flatten both locations, so top-level vs nested is invisible to normal consumers; only raw-state
# readers (e.g. merge conflict resolution) care. Normalizing on write keeps storage canonical so those
# readers stay correct. If a NEW top-level state key is ever added to the projection, add it here too —
# otherwise it would be misclassified as an attribute and relocated.
CORE_ITEM_KEYS: frozenset[str] = frozenset({
    # the attributes container itself is top-level (holds all category attributes); a field edit may
    # replace it wholesale via fields_changed["attributes"], so it must NOT be treated as an attribute
    "attributes",
    # identity / system
    "id", "entity_id", "company_id", "sku", "name", "barcode", "gtin", "rfid_epc",
    "category", "status",
    "created_at", "updated_at", "location_id", "location_name", "idempotency_key", "external_links",
    "is_sync_to_shopify",
    # quantities / measures  (NOTE: `pieces` is intentionally NOT core — it lives under attributes)
    "quantity", "sell_by", "unit", "weight", "weight_unit", "gross_weight", "gross_weight_unit",
    "reserved_quantity", "quantity_fulfilled",
    # cost bases (per-list *_price fields are matched by suffix, not listed)
    "cost_total", "cost_price", "cost_base", "cost_landed", "landed_costs", GOODS_COST_UNKNOWN,
    # reorder / planning
    "reorder_point", "reorder_qty",
    # flags / classification
    "allow_splitting", "default_sell_qty", "inventory_type", "pick_method", "consignment_flag", "item_type",
    "is_expired", "expires_at", "landed_cost_kind", "recoverable",
    # the inventory account the lot's value sits in, and for a consigned lot the account
    # its sale is owed to its consignor on and that consignor (celerp.accounting_roles)
    LOT_ACCOUNT_FIELD, CONSIGNOR_PAYABLE_FIELD, CONSIGNOR_FIELD,
    # the revenue account the item's sales are credited to (journal_accounts.income_account_of)
    INCOME_ACCOUNT_FIELD,
    # whether the item's sales recognize over their service period (celerp.services.recognition)
    RECOGNIZE_FIELD,
    # whether an archived or expired lot still holds its stock (celerp.services.lot_origin)
    ON_BOOKS_FIELD,
    # purchase side
    "purchase_sku", "purchase_name", "purchase_unit", "purchase_conversion_factor",
    # free-text core fields
    "short_description", "description", "notes", "hs_code", "batch_no",
    # relationships / lifecycle markers
    "parent_id", "parent_sku", "children", "child_skus", "merged_into", "split_from",
    "transformed_from", "returned_from", "transformed_into", "fulfilled_for_docs", "catalog_item_id",
    "_catalog_sku_aliases",
    "status_doc_id", "status_doc_number", "status_line_entity_id",
    # manufactured-lot identity: a produced lot links to its product and its run, and flags itself
    "parent_item_id", "manufacturing_order_id", "lot",
    # files / media
    "files", "attachments", "preview_image_id",
    # derived on every read by flatten_item (the list photo); never searched or faceted
    "thumbnail_file_id",
    # other structured internals
    "recipe", "workflow", "tax_codes",
})


def is_core_item_key(key: str) -> bool:
    """True if `key` stays at the top level of item state (core field or a per-list price field)."""
    return key in CORE_ITEM_KEYS or key.endswith("_price") or key.endswith("_price_total")


def _normalize_attributes(current: dict) -> None:
    """Relocate every non-core top-level field into state["attributes"] (in place).

    Category attributes (grade, type, color, …) and `pieces` belong under `attributes`; only core
    identity/quantity/cost/lifecycle/price fields stay top-level. Some producers put attributes
    top-level (a field edit, `POST /items` extra fields), which this heals so storage is canonical.
    A top-level value takes precedence over an existing nested one — it is the freshly written value.
    """
    movable = [k for k in current if k != "attributes" and not is_core_item_key(k)]
    if not movable:
        return
    attrs = dict(current.get("attributes") or {})
    for k in movable:
        val = current.pop(k)
        if val is None:
            attrs.pop(k, None)
        else:
            attrs[k] = val
    current["attributes"] = attrs


def _written(event_type: str, data: dict, before: dict) -> dict:
    """The fields an event writes, with their new values. An edit or a CSV upsert names each
    field it sets or clears; a create or snapshot gives a value only where it carries one. An
    edit that replaces the whole attributes (``fields_changed["attributes"]``) writes each key
    it gives and clears each key holding a value in the replaced attributes (``before``'s) that
    it leaves out."""
    if event_type == "item.updated":
        changed = data.get("fields_changed") or {}
        out = {k: c.get("new") for k, c in changed.items() if k != "attributes" and isinstance(c, dict)}
        whole = (changed.get("attributes") or {}).get("new") if isinstance(changed.get("attributes"), dict) else None
        if isinstance(whole, dict):
            out.update({k: None for k, v in (before.get("attributes") or {}).items()
                        if k not in whole and v not in (None, "")})
            out.update(whole)
        return out
    if event_type in {"item.created", "item.snapshot", "item.patched"}:
        attrs = data.get("attributes") if isinstance(data.get("attributes"), dict) else {}
        given = {**data, **attrs}
        return given if event_type == "item.patched" else {k: v for k, v in given.items() if v not in (None, "")}
    return {}


def _fold_legacy_category_fields(current: dict, written: dict) -> None:
    """Land an event's write of an old preset key on its core field (in place), as the event is
    applied: a later write or clear of the old key updates or clears the core field. A core
    field the same event writes wins over the old key in it. A weight that is not a finite number
    (text, true, nan, an infinity, a number too large for a float) stays in the attributes as
    given; an empty old key never stays."""
    attrs = dict(current.get("attributes") or {})
    if not LEGACY_CATEGORY_FIELDS.keys() & (written.keys() | attrs.keys()):
        return
    for old, core in LEGACY_CATEGORY_FIELDS.items():
        if old not in written:
            if old in attrs and attrs[old] in (None, ""):
                attrs.pop(old)
            continue
        attrs.pop(old, None)
        value = written[old]
        if core in written:
            continue
        if value in (None, ""):
            if core == "weight":
                current.pop("weight", None)
            else:
                attrs.pop(core, None)
        elif core != "weight":
            attrs[core] = value
        elif (weight := to_float(value, tolerant=True)) is not None:
            current["weight"], current["weight_unit"] = weight, "gram"
        else:
            attrs[old] = value
    current["attributes"] = attrs


def is_item_available(state: dict) -> bool:
    """Derive availability from status. Single authoritative check — no stored flag."""
    return str(state.get("status") or DEFAULT_ITEM_STATUS).lower() in _ACTIVE_STATUSES


def is_manufacturable(item_state: dict | None) -> bool:
    """A product made from a recipe: an order for it is met by making it, whatever is in stock."""
    recipe = (item_state or {}).get("recipe") or {}
    return bool(recipe.get("components"))


# What demand_claim says a document may do with an item.
FREE_STOCK = "free"          # any document may draw it
OWN_RESERVED = "reserved"    # reserved to this document: only it may draw it


def demand_claim(state: dict, doc_id: str | None) -> str | None:
    """Can demand document ``doc_id`` consume this item? FREE_STOCK while the item is available
    (see is_item_available), OWN_RESERVED while it is reserved to ``doc_id``, and None in every
    other status: reserved to another document or to none, or not stock at all. The one rule
    fulfillment draws by and Production Planning counts supply by."""
    if is_item_available(state):
        return FREE_STOCK
    if (str(state.get("status") or "").lower() == "reserved" and doc_id
            and state.get("status_doc_id") == doc_id):
        return OWN_RESERVED
    return None


def held_elsewhere(item: dict, doc_id: str | None, line_id: str | None, source_memo_id: str | None = None) -> bool:
    """A lot this line may not newly take: reserved to another record or to none
    (``demand_claim``), reserved to this record for another of its lines, or out on a memo
    this record is not and was not made from (``out_on_another_memo``)."""
    from celerp.services.document_lines import out_on_another_memo

    if out_on_another_memo(item, doc_id, source_memo_id):
        return True
    if str(item.get("status") or "").lower() != "reserved":
        return False
    if demand_claim(item, doc_id) is None:
        return True
    holder = item.get("status_line_entity_id")
    return bool(holder) and holder != line_id

# Old attachment type → new document_tag mapping (for lazy migration)
_ATTACHMENT_TYPE_TO_TAG: dict[str, str] = {
    "image": "product_images",
    "video": "product_images",
    "certificate": "certificates",
    "view_360": "view_360",
}


def _is_image_mime(mime: str) -> bool:
    return mime.startswith("image/")


def thumbnail_file_id(state: dict) -> str | None:
    """Id of the image file the list thumbnail shows: the hero, else the first image."""
    images = [
        f for f in (state.get("files") or []) + (state.get("attachments") or [])
        if _is_image_mime(str(f.get("mime") or ""))
    ]
    preview = state.get("preview_image_id")
    if preview and any(f.get("id") == preview for f in images):
        return preview
    return images[0].get("id") if images else None


def _maybe_migrate_attachments(current: dict) -> None:
    """Lazily migrate item.state["attachments"] (old format) to item.state["files"].

    Runs only when "attachments" is non-empty and "files" is absent/empty.
    Idempotent: safe to call multiple times.
    """
    old = current.get("attachments") or []
    if not old or current.get("files"):
        return
    existing_preview = current.get("preview_image_id")
    files: list[dict] = []
    first_image_done = False
    for att in old:
        att_type = att.get("type", "image")
        tag = _ATTACHMENT_TYPE_TO_TAG.get(att_type, "product_images")
        att_id = att.get("id", "")
        is_hero = False
        if tag == "product_images" and _is_image_mime(att.get("mime", "")):
            if existing_preview:
                is_hero = att_id == existing_preview
            elif not first_image_done:
                is_hero = True
                first_image_done = True
        files.append({
            "id": att_id,
            "filename": att.get("filename", ""),
            "mime": att.get("mime", ""),
            "size": att.get("size", 0),
            "url": att.get("url", ""),
            "document_tag": tag,
            "description": att.get("label") or None,
            "uploaded_at": None,
            "is_hero": is_hero,
        })
    current["files"] = files
    current["attachments"] = []


def _sync_expiry_from_attributes(state: dict) -> dict:
    """Promote attributes.expiry_date → expires_at so the projection column stays current.

    Also promotes attributes.warranty_exp for electronics/automotive categories.
    Only sets expires_at when the attribute is a non-empty string; never clears it.
    """
    attrs = state.get("attributes") or {}
    expiry_val = attrs.get("expiry_date") or attrs.get("warranty_exp")
    if expiry_val and isinstance(expiry_val, str) and expiry_val.strip():
        state["expires_at"] = expiry_val.strip()
    return state


def _migrate_sell_by(state: dict) -> dict:
    """Migrate old sell_by="weight" format to unit name.

    Old format: sell_by="weight", weight_unit="ct", weight=<float>
    New format: sell_by="carat", quantity=<float>

    For items with both a piece count (quantity>1) and a weight,
    the piece count moves to attributes["pieces"] and quantity becomes the weight.
    """
    if state.get("sell_by") != "weight":
        return state
    weight_unit = state.get("weight_unit") or "ct"
    unit_name = _WEIGHT_UNIT_MAP.get(weight_unit, weight_unit)
    state["sell_by"] = unit_name
    weight = state.get("weight")
    if weight is not None:
        qty = float(state.get("quantity") or 0)
        if qty > 1:
            attrs = dict(state.get("attributes") or {})
            attrs["pieces"] = qty
            state["attributes"] = attrs
        state["quantity"] = float(weight)
    state.pop("weight", None)
    state.pop("weight_unit", None)
    return state


def _landed_pools_from_units(current: dict) -> None:
    """Earlier releases recorded a lot's landed cost per unit (landed_contributions), worth
    unit x quantity at any moment. Replaying their events turns each into the amount it was
    worth at that moment, the pool this build carries."""
    units = current.pop("landed_contributions", None)
    if not units:
        return
    qty = float(current.get("quantity") or 0)
    pools = dict(current.get("landed_costs") or {})
    for key, unit in units.items():
        if to_decimal(unit) and qty > 0:
            pools[key] = round_basis(to_decimal(unit) * to_decimal(qty), refuse="live")
    if pools:
        current["landed_costs"] = pools
    else:
        current.pop("landed_costs", None)


def _set_landed_pools(current: dict, pools: dict) -> None:
    kept = {k: to_float(v) for k, v in pools.items() if to_float(v or 0)}
    if kept:
        current["landed_costs"] = kept
    else:
        current.pop("landed_costs", None)


def _recompute_cost(current: dict) -> None:
    """Derive the effective cost_total = cost_base + landed cost.

    cost_base is the goods' purchase/manual cost (what the user edits). Landed cost is held as
    absolute amounts keyed by "<source_bill_id>::<kind>" (landed_costs): freight is a fixed cost
    capitalised against the stock that bore it, so more goods arriving leave it alone and only
    units leaving the lot take a share of it (_set_quantity). cost_total stays authoritative for
    valuation/COGS.

    A zero-quantity lot with no basis keeps its unit cost as cost_price until stock arrives;
    the first positive quantity turns it into basis = unit × quantity.

    Idempotent. Bootstraps cost_base from a legacy cost_total when the split is absent, so existing
    items (cost_total only, no landed) are unaffected: cost_total == cost_base.
    """
    pools = current.get("landed_costs") or {}
    qty = float(current.get("quantity") or 0)
    if current.get("cost_base") is None:
        if current.get("cost_total") is not None:
            current["cost_base"] = to_float(current["cost_total"])
        elif current.get("cost_price") is not None:
            if qty <= 0:
                return  # the unit cost waits for stock
            current["cost_base"] = round_basis(to_decimal(current["cost_price"]) * to_decimal(qty), refuse="live")
        elif not pools:
            return  # item has no cost set at all
        else:
            current["cost_base"] = 0.0
    landed = money_total(pools.values())
    current["cost_landed"] = round_basis(landed, refuse=False)
    current["cost_total"] = round_basis(to_decimal(current.get("cost_base")) + landed, refuse=False)
    current.pop("cost_price", None)  # always derived from cost_total at read time (flatten_item)


def _apply_goods_cost(current: dict, field: str, value, unknown=None) -> None:
    """The one normalization of a manual goods-cost change (cost_price or cost_total).

    cost_total is the goods basis itself. cost_price is a unit cost that _recompute_cost turns
    into basis = unit x quantity, or keeps as the unit cost of a zero-quantity lot until stock
    arrives. Clearing either removes the goods cost; landed cost stays and is re-added on top.
    ``unknown`` (the event's GOODS_COST_UNKNOWN) marks the goods part as not a known cost;
    any other change sets a known one.
    """
    for key in ("cost_base", "cost_price", "cost_total", "cost_landed", GOODS_COST_UNKNOWN):
        current.pop(key, None)
    if value not in (None, ""):
        if field == "cost_total":
            current["cost_base"] = round_basis(value, refuse="live")
        else:
            current["cost_price"] = to_float(value)
    _recompute_cost(current)
    if unknown:
        current[GOODS_COST_UNKNOWN] = True


def _set_unknown(current: dict, data: dict) -> None:
    """An event naming GOODS_COST_UNKNOWN sets (true) or clears (false) it; absent, it stays."""
    if GOODS_COST_UNKNOWN in data:
        if data[GOODS_COST_UNKNOWN]:
            current[GOODS_COST_UNKNOWN] = True
        else:
            current.pop(GOODS_COST_UNKNOWN, None)


def _kept_share(share) -> float:
    """The share of a lot's cost that the units staying keep, as the nearest float of the exact
    share, so units returning scale it back to the figure it came from (a share cut to basis
    precision would not). Judged as computed by the storage check on a live write (round_basis)."""
    round_basis(share, refuse="live")
    return to_float(share)


def _set_quantity(current: dict, new_qty, cost_base=None, landed_costs=None) -> None:
    """Move a lot to new_qty with its cost following the units (perpetual costing).

    An explicit cost_base (a receipt adding the received goods' cost, the undo of one, a
    migrated stock position carrying the source's value, or a count carving the lot to the
    cent) is the new goods basis, and the landed pools stay as they are unless the event names
    them too: goods arriving or leaving with their own cost change no freight. Explicit
    landed_costs (a split, a return or a count carving the lot, each to the cent) are the new
    pools. Otherwise the goods basis scales by new/old quantity, so units
    that leave take their share of it and units found come in at the lot's average goods
    cost. A pool is what a bill charged: units leaving take their share of it, units found
    bring none. At zero quantity the whole unit cost is kept as cost_price, so stock that
    returns later is costed at it.
    """
    old_qty = float(current.get("quantity") or 0)
    qty = float(new_qty or 0)
    pools = {k: to_float(v or 0) for k, v in (current.get("landed_costs") or {}).items()}
    if landed_costs is not None:
        pools = {k: to_float(v or 0) for k, v in landed_costs.items()}
    if cost_base is not None:
        current["cost_base"] = to_float(cost_base)
        current.pop("cost_price", None)
    else:
        basis = current.get("cost_base")
        if basis is None:
            basis = current.get("cost_total")
        if old_qty > 0 and (basis is not None or pools):
            # Fewer units keep their exact share (_kept_share). Units returning scale that
            # float back and drop its noise at basis precision (round_basis).
            if qty > 0:
                if basis is not None:
                    share = to_decimal(basis) * to_decimal(qty) / to_decimal(old_qty)
                    current["cost_base"] = _kept_share(share) if qty < old_qty else round_basis(share, refuse="live")
                if landed_costs is None and qty < old_qty:
                    pools = {k: _kept_share(to_decimal(v) * to_decimal(qty) / to_decimal(old_qty))
                             for k, v in pools.items()}
            else:
                for key in ("cost_base", "cost_total", "cost_landed"):
                    current.pop(key, None)
                current["cost_price"] = round_basis((to_decimal(basis) + money_total(pools.values())) / to_decimal(old_qty), refuse=False)
                pools = {}
    _set_landed_pools(current, pools)
    current["quantity"] = new_qty
    _recompute_cost(current)


def _stamp_status_doc(current: dict, data: dict) -> None:
    """Keep the status <-> document pairing in lockstep with a status change.

    A doc-driven status change (fulfil, memo->invoice conversion, consignment
    receive) sends source_doc_id + doc_number and stamps the pairing; any status
    change without a source doc clears it, so the pairing can never outlive the
    status that earned it.

    A reservation also names the line of its document that holds the lot
    (source_line_entity_id, the line's line_id). That stamp is kept only on a reserved
    lot and is cleared by every other change, including a shipment, which records its
    own source line."""
    if data.get("source_doc_id"):
        current["status_doc_id"] = data["source_doc_id"]
        current["status_doc_number"] = data.get("doc_number") or ""
    else:
        current.pop("status_doc_id", None)
        current.pop("status_doc_number", None)
    if data.get("source_doc_id") and current.get("status") == "reserved" and data.get("source_line_entity_id"):
        current["status_line_entity_id"] = data["source_line_entity_id"]
    else:
        current.pop("status_line_entity_id", None)


def apply_item_event(state: dict, event_type: str, data: dict) -> dict:
    sealed = data.get(SEALED_NET_WEIGHT)
    if sealed is not None:
        data = {k: v for k, v in data.items() if k != SEALED_NET_WEIGHT}
    current = _apply_item_event(state, event_type, data)
    # A weight-sold item's weight is what the event records: the event writer seals it with
    # the company's unit types (engine._seal_net_weight, units.SEALED_NET_WEIGHT on events
    # that carry no item fields). The projection never infers it from unit names, so a
    # weight recorded on an item whose sell unit is not a weight unit is never overwritten,
    # and the record lands only its weight fields, only on the events the seal writes it on.
    if isinstance(sealed, dict) and event_type not in NET_WEIGHT_WRITES:
        current.update({k: sealed[k] for k in WEIGHT_FIELDS if k in sealed})
    _fold_legacy_category_fields(current, _written(event_type, data, state))
    _keep_on_books(state, current, event_type, data)
    return current


def _keep_on_books(before: dict, after: dict, event_type: str, data: dict) -> None:
    """Archive and Expire retire a lot from the catalog while the company still owns its
    stock: the event says so, and the lot keeps holding its value (lot_origin.in_stock).
    Any other change of status, including the archived row a split, transform, merge or
    undone receipt leaves behind, clears it, so it can never hold value it gave up."""
    from celerp.services.lot_origin import RETIRED, in_stock

    status = str(after.get("status") or "").lower()
    if event_type == "item.inventory_on_books.recorded":
        kept = status in RETIRED
    elif data.get(ON_BOOKS_FIELD) is True and status in RETIRED:
        kept = in_stock(before)
    else:
        kept = bool(before.get(ON_BOOKS_FIELD)) and status == str(before.get("status") or "").lower()
    if kept:
        after[ON_BOOKS_FIELD] = True
    else:
        after.pop(ON_BOOKS_FIELD, None)


def _apply_item_event(state: dict, event_type: str, data: dict) -> dict:
    current = deepcopy(state)
    _landed_pools_from_units(current)
    if event_type in {"item.created", "item.snapshot"}:
        current.update(data)
        _landed_pools_from_units(current)
        # Category attributes (incl. `pieces`) are canonical under attributes["<key>"]. Some producers
        # put them TOP-LEVEL in the create payload — POST /items via extra="allow", CIF imports — so
        # relocate every non-core top-level field into `attributes`. This makes storage uniform across
        # producers and lets a snapshot self-heal any item stored top-level historically.
        _normalize_attributes(current)
        current.setdefault("status", DEFAULT_ITEM_STATUS)
        current.setdefault("inventory_type", "stocked")
        # Default purchase unit = sell unit, conversion = 1 (most items bought in same unit as sold)
        if not current.get("purchase_unit") and current.get("sell_by"):
            current.setdefault("purchase_unit", current["sell_by"])
        current.setdefault("purchase_conversion_factor", 1)
        current = _migrate_sell_by(current)
        current = _sync_expiry_from_attributes(current)
        _recompute_cost(current)
    elif event_type == "item.updated":
        sku_change = data["fields_changed"].get("sku")
        if sku_change and (
            str(current.get("status") or "").lower() != "merged"
            and not any((
                current.get("catalog_item_id"),
                current.get("lot"),
                current.get("parent_item_id"),
                current.get("split_from"),
                current.get("transformed_from"),
            ))
        ):
            old_sku = str(current.get("sku") or "").strip()
            new_sku = str(sku_change.get("new") or "").strip()
            if old_sku and old_sku.casefold() != new_sku.casefold():
                aliases = list(current.get("_catalog_sku_aliases") or [])
                seen = {str(value).strip().casefold() for value in aliases}
                if old_sku.casefold() not in seen:
                    aliases.append(old_sku)
                    current["_catalog_sku_aliases"] = aliases

        cost_changes: list[tuple[str, object]] = []
        for field, change in data["fields_changed"].items():
            if field == "pieces":
                # pieces always lives in attributes["pieces"] — never at top-level
                attrs = dict(current.get("attributes") or {})
                new_val = change.get("new")
                if new_val is None:
                    attrs.pop("pieces", None)
                else:
                    attrs["pieces"] = new_val
                current["attributes"] = attrs
                current.pop("pieces", None)
            elif field in COST_ITEM_KEYS:
                # Applied after the other fields, so a unit cost normalizes against the
                # quantity this same edit sets.
                cost_changes.append((field, change.get("new")))
            elif is_core_item_key(field):
                # Core / price field — stays TOP-LEVEL. Clearing (None/"") unsets it — remove the key
                # rather than storing an empty string or null, so it reads as truly absent (issue #202).
                new_val = change.get("new")
                if new_val in (None, ""):
                    current.pop(field, None)
                else:
                    current[field] = new_val
                if field == "status":
                    # A manual status edit has no source document behind it
                    _stamp_status_doc(current, {})
            else:
                # Category attribute — canonical under attributes["<field>"], never top-level (like
                # `pieces`). Clearing removes it from BOTH locations so nothing lingers if the value was
                # historically stored top-level.
                new_val = change.get("new")
                attrs = dict(current.get("attributes") or {})
                if new_val in (None, ""):
                    attrs.pop(field, None)
                else:
                    attrs[field] = new_val
                current["attributes"] = attrs
                current.pop(field, None)
        for field, value in cost_changes:
            _apply_goods_cost(current, field, value, data.get(GOODS_COST_UNKNOWN))
        current = _sync_expiry_from_attributes(current)
        _recompute_cost(current)
    elif event_type == "item.pricing.set":
        pt = data["price_type"]
        price = data["new_price"]
        if pt in COST_ITEM_KEYS:
            _apply_goods_cost(current, pt, price, data.get(GOODS_COST_UNKNOWN))
        else:
            current[pt] = price
    elif event_type == "item.status.set":
        new_status = data["new_status"]
        current["status"] = new_status
        _stamp_status_doc(current, data)
    elif event_type == "item.transferred":
        current["location_id"] = data["to_location_id"]
        if "updated_at" in data:
            current["updated_at"] = data["updated_at"]
    elif event_type == "item.quantity.adjusted":
        # Returning consigned goods to their supplier adjusts the quantity and settles the
        # borrowed/owned question in the same breath: the emitter sends consignment_flag
        # (None once nothing is left on hand, "in" while a partial balance remains). Only
        # honour the key when present, so ordinary stock adjustments never touch the flag.
        if "consignment_flag" in data:
            current["consignment_flag"] = data["consignment_flag"]
        _set_quantity(current, data["new_qty"], data.get("cost_base"), data.get("landed_costs"))
        _set_unknown(current, data)
    elif event_type == "item.cost_adjusted":
        # Restate the goods cost of a lot after the fact: manufacturing re-costs a produced lot to the
        # run's actual input cost once completion knows the true received quantity. cost_total in the
        # payload is the new absolute cost_base; the landed pools stay on top of it.
        current["cost_base"] = to_float(data["cost_total"])
        _recompute_cost(current)
        _set_unknown(current, data)
    elif event_type in ("item.inventory_account.recorded", "item.inventory_account.moved"):
        current[LOT_ACCOUNT_FIELD] = data[LOT_ACCOUNT_FIELD]
    elif event_type == "item.consignor_payable.recorded":
        current[CONSIGNOR_PAYABLE_FIELD] = data[CONSIGNOR_PAYABLE_FIELD]
        current[CONSIGNOR_FIELD] = data[CONSIGNOR_FIELD]
    elif event_type == "item.consignment.bought":
        # Bought from the consignor: the company's own stock at the bill's cost. The
        # consignment no longer names the lot; a sale or memo that does is kept.
        current["consignment_flag"] = None
        if current.get("status_doc_id") == data["consignment_doc_id"]:
            current.pop("status_doc_id", None)
            current.pop("status_doc_number", None)
        current[LOT_ACCOUNT_FIELD] = data[LOT_ACCOUNT_FIELD]
        current["cost_base"] = to_float(data["cost_total"])
        current.pop(GOODS_COST_UNKNOWN, None)
        _recompute_cost(current)
    elif event_type == "item.inventory_on_books.recorded":
        pass  # _keep_on_books
    elif event_type == "item.landed_cost.allocated":
        # The absolute landed amount one (source bill, kind) puts on this lot; amount=0 removes it.
        pools = dict(current.get("landed_costs") or {})
        pools[f"{data['source_bill_id']}::{data['kind']}"] = to_float(data.get("amount") or 0)
        _set_landed_pools(current, pools)
        _recompute_cost(current)
    elif event_type == "item.landed_cost.applied":
        # Earlier releases: a per-unit amount, worth unit x the quantity the lot held then.
        pools = dict(current.get("landed_costs") or {})
        pools[f"{data['source_bill_id']}::{data['kind']}"] = (
            round_basis(to_decimal(data.get("unit_amount")) * to_decimal(current.get("quantity")), refuse="live"))
        _set_landed_pools(current, pools)
        _recompute_cost(current)
    elif event_type in {"item.expired", "item.disposed"}:  # item.disposed is legacy; maps to archived
        current["is_expired"] = event_type == "item.expired"
        current["status"] = "expired" if event_type == "item.expired" else "archived"
        _stamp_status_doc(current, {})
    elif event_type == "item.written_off":
        # Off the books via the manager-gated Write off stock terminal. The status badge
        # links back to the source write-off list, where the reason and destination account
        # are single-sourced (DRY); nothing about them is copied onto the item row.
        current["status"] = "disposed"
        _stamp_status_doc(current, {"source_doc_id": data.get("source_list_id"),
                                    "doc_number": data.get("doc_number")})
    elif event_type == "item.returned_to_supplier":
        # Back with the supplier: the lot leaves stock, its badge links to the document the
        # goods came in on, and consigned goods stop being held on consignment.
        current["status"] = "disposed"
        _stamp_status_doc(current, {"source_doc_id": data.get("source_doc_id")})
        if "consignment_flag" in data:
            current["consignment_flag"] = data["consignment_flag"]
    elif event_type == "item.supplier_return_undone":
        # The supplier credit note for the return was voided: the goods are back in stock.
        current["status"] = data["restored_status"]
        _stamp_status_doc(current, {})
    elif event_type == "item.split":
        # Parent stays available with reduced qty (qty reduction via item.quantity.adjusted)
        current["children"] = data.get("child_ids", [])
        current["child_skus"] = data.get("child_skus", [])
    elif event_type == "item.split_from":
        # Origin marker on the child: state comes from item.created. History-only.
        current["split_from"] = data.get("parent_id")
    elif event_type == "item.transform":
        current["transformed_into"] = data.get("child_id")
    elif event_type == "item.transformed_from":
        # Origin marker on the child: state comes from item.created. History-only.
        current["transformed_from"] = data.get("parent_id")
    elif event_type == "item.merged":
        # No-op: marker event only. Real state is set by item.created on the new item.
        pass
    elif event_type == "item.source_deactivated":
        # Emitted on source items when absorbed by a merge.
        current["quantity"] = float(data.get("original_qty") or current.get("quantity") or 0)
        current["status"] = "merged"
        _stamp_status_doc(current, {})
        current["merged_into"] = data.get("merged_into")
    elif event_type == "item.unmerged":
        # The merge this lot went into was undone: it holds its stock again.
        current["status"] = data["restored_status"]
        _stamp_status_doc(current, data)
        current.pop("merged_into", None)
    elif event_type == "item.merge_undone":
        # The merge result gives its stock back to the sources it was made from.
        _set_quantity(current, 0.0)
        current["status"] = "archived"
        _stamp_status_doc(current, {})
    elif event_type == "item.consumed":
        # What is drawn down carries its share of cost, exactly as a sale relieves COGS.
        qty = float(current.get("quantity") or 0)
        _set_quantity(current, max(0.0, qty - float(data["quantity_consumed"])),
                      data.get("cost_base"), data.get("landed_costs"))
    elif event_type == "item.produced":
        current["quantity"] = float(current.get("quantity", 0)) + float(data["quantity_produced"])
    elif event_type == "item.recipe.set":
        # Dumb full-replace: inventory stores the recipe verbatim; all interpretation
        # (validation, cost roll-up) lives in celerp-manufacturing.
        current["recipe"] = data["recipe"]
    elif event_type == "item.workflow.set":
        # Dumb full-replace: inventory stores the production workflow verbatim;
        # interpretation (worksheet, future scheduling) lives downstream. Mirrors
        # item.recipe.set (module boundary: data here, meaning elsewhere).
        current["workflow"] = data["workflow"]
    elif event_type == "item.reserved":
        current["reserved_quantity"] = float(current.get("reserved_quantity", 0)) + float(data["quantity"])
    elif event_type == "item.unreserved":
        current["reserved_quantity"] = max(0.0, float(current.get("reserved_quantity", 0)) - float(data["quantity"]))
    elif event_type == "item.fulfilled":
        current["quantity"] = float(data.get("quantity_fulfilled", 0))
        current["quantity_fulfilled"] = float(data.get("quantity_fulfilled", 0))
        current["status"] = "memo_out" if data.get("doc_type") == "memo" else "sold"
        _stamp_status_doc(current, data)
        current.setdefault("fulfilled_for_docs", [])
        current["fulfilled_for_docs"].append(data["source_doc_id"])
    elif event_type == "item.fulfillment_reversed":
        current["quantity"] = float(data["quantity_restored"])
        current["status"] = "available"
        _stamp_status_doc(current, {})
        doc_id = data.get("source_doc_id")
        fulfilled_docs = current.get("fulfilled_for_docs", [])
        if doc_id and doc_id in fulfilled_docs:
            fulfilled_docs.remove(doc_id)
            current["fulfilled_for_docs"] = fulfilled_docs
    elif event_type == "item.patched":
        # CSV upsert: merge data fields into existing state, then re-run migrations
        current.update(data)
        # Pairing invariant: status_doc_number and status_doc_id travel together.
        # An upsert carrying exactly one of them (truthy; "" counts as absent), or
        # changing status without a source doc, drops the stale pairing.
        has_number = bool(data.get("status_doc_number"))
        has_id = bool(data.get("status_doc_id"))
        if has_number != has_id or ("status" in data and not has_id):
            _stamp_status_doc(current, {})
        _normalize_attributes(current)  # keep attributes canonical if the upsert carried them top-level
        current = _migrate_sell_by(current)
        current = _sync_expiry_from_attributes(current)
        _recompute_cost(current)
    elif event_type == "item.file.attached":
        _maybe_migrate_attachments(current)
        current.setdefault("files", [])
        entry: dict = {
            "id": data["file_id"],
            "filename": data["filename"],
            "mime": data["mime"],
            "size": data["size"],
            "url": data.get("url", ""),
            "document_tag": data.get("document_tag"),
            "description": data.get("description"),
            "uploaded_at": data.get("uploaded_at"),
            "is_hero": bool(data.get("is_hero", False)),
        }
        if data.get("remote"):
            entry["remote"] = data["remote"]
        if entry["is_hero"]:
            for f in current["files"]:
                f["is_hero"] = False
            current["preview_image_id"] = entry["id"]
        # F9 (idempotency): keep file_id unique in the projection. Re-applying the same
        # item.file.attached - a replayed event, or two call sites each emitting it (the
        # F1 class) - must not create a duplicate list entry. Update in place if the
        # file_id is already present; otherwise append.
        _existing = next((f for f in current["files"] if f.get("id") == entry["id"]), None)
        if _existing is not None:
            _existing.update(entry)
        else:
            current["files"].append(entry)
    elif event_type == "item.file.tagged":
        for f in current.get("files", []):
            if f.get("id") == data["file_id"]:
                f["document_tag"] = data["document_tag"]
    elif event_type == "item.file.description_updated":
        for f in current.get("files", []):
            if f.get("id") == data["file_id"]:
                f["description"] = data["description"]
    elif event_type == "item.file.deleted":
        fid = data["file_id"]
        was_hero = any(f.get("is_hero") and f.get("id") == fid for f in current.get("files", []))
        current["files"] = [f for f in current.get("files", []) if f.get("id") != fid]
        if was_hero:
            imgs = [f for f in current["files"] if _is_image_mime(f.get("mime", ""))]
            if imgs:
                imgs[0]["is_hero"] = True
                current["preview_image_id"] = imgs[0]["id"]
            else:
                current["preview_image_id"] = None
    elif event_type == "item.file.hero_set":
        fid = data["file_id"]
        for f in current.get("files", []):
            f["is_hero"] = f.get("id") == fid
        hero = next((f for f in current.get("files", []) if f.get("is_hero")), None)
        current["preview_image_id"] = hero["id"] if hero else None
    else:
        raise ValueError(f"Unsupported item event: {event_type}")
    # The lots a merged lot came from are its merge event's metadata, never item state.
    current.pop("merged_from", None)
    if isinstance(current.get("attributes"), dict):
        current["attributes"].pop("merged_from", None)
    return current
