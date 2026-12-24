# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Canonical unit-of-measure definitions and quantity precision validation.

Single source of truth imported by both celerp-inventory and celerp-docs.
"""

from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from fastapi import HTTPException

from celerp.accounting_roles import catalog_refusal, refusal
from celerp.services.goods_cost import lot_label
from celerp.services.money import money_number, to_decimal, to_float
from celerp.services.record_quantities import (
    TEMPLATE_DOC_TYPES, doc_still_moving, run_name, run_still_moving, sent_out_by, template_label,
)

# Units sold by weight/volume/length allow fractional quantities.
# "piece" (decimals=0) enforces positive integers.
DEFAULT_UNITS: list[dict] = [
    {"name": "piece",  "label": "Piece",          "decimals": 0, "unit_type": "pieces"},
    {"name": "carat",  "label": "Carat (ct)",      "decimals": 2, "unit_type": "weight"},
    {"name": "gram",   "label": "Gram (g)",         "decimals": 2, "unit_type": "weight"},
    {"name": "kg",     "label": "Kilogram (kg)",    "decimals": 3, "unit_type": "weight"},
    {"name": "oz",     "label": "Ounce (oz)",       "decimals": 2, "unit_type": "weight"},
    {"name": "lb",     "label": "Pound (lb)",       "decimals": 2, "unit_type": "weight"},
    {"name": "liter",  "label": "Liter (L)",        "decimals": 2, "unit_type": "quantity"},
    {"name": "meter",  "label": "Meter (m)",        "decimals": 2, "unit_type": "quantity"},
]

# sell_by values that represent services - quantity precision is not enforced.
SERVICE_SELL_BY: frozenset[str] = frozenset({"service", "hour"})

# Inventory types that carry no pickable stock: the stock guard and fulfillment skip them.
# (non_stocked is intentionally NOT here - it keeps its existing fulfillment behaviour.)
NON_STOCK_INVENTORY_TYPES: frozenset[str] = frozenset({"service", "freight"})

# Landed-cost component kinds carried on a freight-typed charge line (refines reporting + GL routing).
LANDED_COST_KINDS: frozenset[str] = frozenset({"freight", "insurance", "duty", "import_vat"})


def is_non_stock_line(inventory_type: str | None, sell_by: str | None = None) -> bool:
    """True for charge/service lines that have no stock to pick (service or freight, by type or unit)."""
    return (inventory_type or "stocked") in NON_STOCK_INVENTORY_TYPES or (sell_by or "") in SERVICE_SELL_BY


def default_receive_as(inventory_type: str | None, sell_by: str | None = None) -> str:
    """How a purchase line for this item comes in unless the user says otherwise: an item
    that is not kept in stock (a service, a charge, a non-stocked item) is an expense."""
    if inventory_type == "non_stocked" or is_non_stock_line(inventory_type, sell_by):
        return "expense"
    return "stock"


# How a purchase line's goods come in.
RECEIVE_KINDS: tuple[str, ...] = ("stock", "expense", "asset")


def line_receive_kind(line: dict) -> str:
    """What a purchase line brings in: stock, an expense or an asset. The kind stored on the
    line wins; a line saved without one is stock when it names an item or SKU and an expense
    otherwise. A parcel a receipt created (``entity_id``) is not a catalog reference."""
    kind = str(line.get("receive_as") or "").strip().lower()
    if kind in RECEIVE_KINDS:
        return kind
    return "stock" if line.get("sku") or line.get("item_id") else "expense"


def is_landed_component(inventory_type: str | None) -> bool:
    """True for a freight-typed line (a landed-cost component: freight/insurance/duty/import_vat)."""
    return (inventory_type or "stocked") == "freight"


def build_unit_map(units: list[dict]) -> dict[str, dict]:
    """Return a name-keyed dict for O(1) lookup."""
    return {u["name"]: u for u in units}


async def get_company_units(session, company_id) -> list[dict]:
    """The company's units config (DEFAULT_UNITS when it has none), for a write that validates
    quantities against it.

    Read under the company lock, as the last holder committed it: a precision change commits
    under the same lock, so a quantity checked here can never be stored under decimals it was
    not checked against. A copy the session loaded earlier in the request is never trusted."""
    from celerp.models.company import Company
    from celerp.services.company_lock import holds_locked_company, locked_company

    if holds_locked_company(session, company_id):
        company = await session.get(Company, company_id)
    else:
        company = await locked_company(session, company_id)
    return units_of(company)


async def read_company_units(session, company_id) -> list[dict]:
    """The company's units config for display only, without taking the company lock. A write
    validates with get_company_units instead."""
    from celerp.models.company import Company

    return units_of(await session.get(Company, company_id))


def units_of(company) -> list[dict]:
    """The units of a loaded company row (DEFAULT_UNITS when it has none, or no row)."""
    return settings_units(company.settings if company else None)


def settings_units(settings: dict | None) -> list[dict]:
    """The units a company settings value holds (DEFAULT_UNITS when it has none)."""
    return (settings or {}).get("units") or DEFAULT_UNITS


# Item events whose data the item takes as its fields: engine._seal_net_weight writes its weight
# fields there.
NET_WEIGHT_WRITES = frozenset({"item.created", "item.snapshot", "item.patched", "item.updated"})
# The weight fields engine._seal_net_weight records on any other item event (a sale, an
# adjustment). Set by Celerp alone: item data from outside never names it
# (field_schema.SYSTEM_ITEM_KEYS), emit_event drops a writer's copy before anything reads the
# event, and the projection lands only its WEIGHT_FIELDS, only on those events.
SEALED_NET_WEIGHT = "sealed_net_weight"
# The fields that record a lot's weight: how much, and in which unit.
WEIGHT_FIELDS = ("weight", "weight_unit")


def is_weight_unit(unit_name: str | None, unit_map: dict[str, dict]) -> bool:
    """Return True if the named unit has unit_type='weight'."""
    if not unit_name:
        return False
    return unit_map.get(unit_name, {}).get("unit_type") == "weight"


def item_net_weight(item: dict, unit_map: dict[str, dict]) -> tuple:
    """The (net weight, weight unit) an item holds, raw as stored.

    Sold by a weight unit, the item's quantity IS its net weight in that unit, which is
    what the item page shows; the stored weight/weight_unit can lag behind it (an older
    sell-by change, a transform or a sale). Otherwise the stored weight fields are the
    item's own record."""
    sell_by = item.get("sell_by")
    if is_weight_unit(sell_by, unit_map):
        return item.get("quantity"), sell_by
    return item.get("weight"), item.get("weight_unit")


def net_weight_fields(item: dict, unit_map: dict[str, dict], before: dict | None = None) -> dict:
    """The weight fields an item sold by a weight unit stores ({} for any other item):
    its weight unit is the sell_by and its weight the quantity, as item_net_weight reads.
    Also {} for an item that keeps, as it was (``before``, the item ahead of the write), a
    weight held in another weight unit (net_weight_in_other_unit): neither figure can be read
    as the other, so the stored weight stays until a person changes it."""
    sell_by = item.get("sell_by")
    if not is_weight_unit(sell_by, unit_map):
        return {}
    if (before is not None and net_weight_in_other_unit(before, unit_map) and net_weight_in_other_unit(item, unit_map)
            and (item.get("weight"), item.get("weight_unit")) == (before.get("weight"), before.get("weight_unit"))):
        return {}
    quantity = item.get("quantity")
    return {"weight_unit": sell_by, **({"weight": quantity} if quantity is not None else {})}


def net_weight_in_other_unit(item: dict, unit_map: dict[str, dict]) -> bool:
    """True when an item sold by a weight unit stores a weight in another weight unit (2 gram
    on an item sold by the carat): units carry no conversion, so neither the weight nor the
    quantity can be read as the other, and neither replaces the other unread."""
    sell_by, weight_unit = item.get("sell_by"), item.get("weight_unit")
    return (is_weight_unit(sell_by, unit_map) and is_weight_unit(weight_unit, unit_map)
            and weight_unit != sell_by and item.get("weight") not in (None, ""))


def shown_net_weight(item: dict, unit_map: dict[str, dict]) -> tuple:
    """The (net weight, weight unit) every reader shows for an item: item_net_weight's, except
    that a weight held in another weight unit (net_weight_in_other_unit) is a measurement of
    its own and is shown as stored."""
    if net_weight_in_other_unit(item, unit_map):
        return item.get("weight"), item.get("weight_unit")
    return item_net_weight(item, unit_map)


def quantity_in_unit(item: dict, unit: str, unit_map: dict[str, dict]):
    """The item's net weight (item_net_weight) when it is held in ``unit``, else None: a
    weight is never read in another unit, since units carry no conversion between them."""
    weight, weight_unit = item_net_weight(item, unit_map)
    return weight if weight_unit == unit else None


def sell_unit_needs_quantity(given: dict, before: dict | None, item: dict, unit_map: dict[str, dict]) -> bool:
    """True when a write moves an item (``before``, ``item`` the state after) onto another sell
    unit and gives (``given``) no quantity, where keeping the numbers would misstate them: a
    move between a weight unit and any other unit (1 piece kept as 1 carat, 10 carat as 10
    pieces), or between two weight units on an item whose weight is held in another unit than
    its quantity (net_weight_in_other_unit: the two figures differ, so one of them would be
    lost). A move between two weight units otherwise is a unit correction, not a conversion:
    the quantity, weight, cost and prices stay as they are. Else the quantity in the new unit
    has to come with the change."""
    old, new = (before or {}).get("sell_by"), item.get("sell_by")
    if not before or new == old or given.get("quantity") not in (None, ""):
        return False
    old_weight, new_weight = is_weight_unit(old, unit_map), is_weight_unit(new, unit_map)
    if old_weight and new_weight:
        return net_weight_in_other_unit(before, unit_map)
    return old_weight or new_weight


def net_weight_conflict(given: dict, item: dict, unit_map: dict[str, dict],
                        before: dict | None = None) -> str | None:
    """The first field a user gives (``given``) that would leave an item sold by a weight
    unit with a weight that is not its measurement, None when there is none: "quantity" when
    the write moves the item (``before``) onto another sell unit with no quantity
    (sell_unit_needs_quantity), else the first weight field that contradicts what the item
    stores (net_weight_fields of ``item``, the state after the write). The event writer
    stores the sell unit whatever a writer passes; net_weight_refusal tells a user who typed
    a different value instead of dropping it. "weight_unit" also when the write moves an item
    sold by any other unit onto a weight unit and leaves the weight it records as it was, but
    that weight is not held in the new unit (quantity_in_unit): it is never replaced unread by
    the quantity, so the weight has to come in the new unit, or be cleared, with the move."""
    if sell_unit_needs_quantity(given, before, item, unit_map):
        return "quantity"
    fields = net_weight_fields(item, unit_map, before)
    if ("weight_unit" in fields and before is not None and not is_weight_unit(before.get("sell_by"), unit_map)
            and before.get("weight") not in (None, "")
            and tuple(item.get(k) for k in WEIGHT_FIELDS) == tuple(before.get(k) for k in WEIGHT_FIELDS)
            and quantity_in_unit(before, item["sell_by"], unit_map) is None):
        return "weight_unit"
    for key in reversed(WEIGHT_FIELDS):  # the unit first: a weight in another unit reads as a wrong weight
        value = given.get(key)
        if key not in fields or value in (None, ""):
            continue
        expected = fields[key]
        if key == "weight_unit":
            agrees = str(value).strip() == expected
        else:
            given_weight, stored_weight = (to_decimal(v, tolerant=True) for v in (value, expected))
            try:
                agrees = None not in (given_weight, stored_weight) and (
                    sum_quantities([given_weight], 10) == sum_quantities([stored_weight], 10))
            except InvalidOperation:  # too many digits to round to 10 places: no weight agrees
                agrees = False
        if not agrees:
            return key
    return None


def net_weight_refusal(given: dict, item: dict, unit_map: dict[str, dict], label=str,
                       before: dict | None = None):
    """The refusal naming net_weight_conflict's field (``label`` names it for the message)
    and the value the item stores there, or asking for the quantity in the new sell unit;
    nothing when there is no conflict. A move onto no sell unit at all asks for the unit."""
    key = net_weight_conflict(given, item, unit_map, before)
    if key is None:
        return
    if key == "quantity" and not item.get("sell_by"):
        return catalog_refusal("inventory.err_sell_by_required")
    if key == "quantity":
        return catalog_refusal("inventory.err_sell_unit_needs_quantity",
                               item=lot_label(item, str(item.get("id") or "")), unit=item.get("sell_by"))
    expected = net_weight_fields(item, unit_map, before)[key]
    shown = expected if key == "weight_unit" else plain_number(sum_quantities([expected], 10))
    return catalog_refusal("inventory.err_weight_is_quantity", field=label(key),
                           unit=item.get("sell_by"), expected=shown)


def is_pieces_unit(unit_name: str | None, unit_map: dict[str, dict]) -> bool:
    """Return True if the named unit has unit_type='pieces'."""
    if not unit_name:
        return False
    return unit_map.get(unit_name, {}).get("unit_type") == "pieces"


def exceeds_precision(qty: float, decimals: int) -> bool:
    """True if *qty* has more decimal places than *decimals* allows.

    Uses Decimal round-trip to avoid float arithmetic artifacts
    (e.g. 2.55 * 100 = 254.999...).
    """
    d = Decimal(str(qty))
    return d != d.quantize(Decimal(10) ** -decimals, rounding=ROUND_HALF_UP)


def unit_decimals(sell_by: str | None, unit_map: dict[str, dict]) -> int | None:
    """The decimal places a quantity in this unit may have, or None when the unit is absent,
    unknown or a service, whose quantities are not constrained."""
    if not sell_by or sell_by in SERVICE_SELL_BY or sell_by not in unit_map:
        return None
    return int(unit_map[sell_by].get("decimals") or 0)


def sum_quantities(quantities, decimals: int | None = None) -> Decimal:
    """Quantities added exactly and rounded to the unit's decimal places (none: as summed), so
    0.1 and 0.2 carat make 0.3, never the float sum 0.30000000000000004. The one sum of
    quantities that a money share is taken by (money.received_share)."""
    quantity = sum((to_decimal(qty or 0) for qty in quantities), Decimal(0))
    if decimals is not None:
        quantity = quantity.quantize(Decimal(10) ** -decimals, rounding=ROUND_HALF_UP)
    return quantity


def quantity_step(unit_name: str | None, unit_map: dict[str, dict]) -> float | None:
    """The smallest quantity the named unit allows (1 for piece, 0.01 for gram), or None when
    the unit is unknown or a service, whose quantities are not constrained."""
    decimals = unit_decimals(unit_name, unit_map)
    return None if decimals is None else 10.0 ** -decimals


def validate_quantity(qty: float, decimals: int, *, label: str | None = None) -> None:
    """Raise HTTP 422 if *qty* has more decimal places than *decimals* allows.

    label: the item or line the quantity is for, named in the message when given.
    """
    try:
        finer = exceeds_precision(qty, decimals)
    except InvalidOperation:  # more digits than a quantity holds at these decimals (or not finite)
        raise HTTPException(status_code=422, detail=catalog_refusal("quantity.too_large", qty=f"{qty:g}"))
    if finer:
        typed = f"{to_decimal(qty).normalize():f}"  # every digit given, never cut to 6 figures
        rule = f"{typed} is more precise than this unit allows (at most {decimals} decimal places)."
        detail = (refusal("quantity.precision", f"{label}: {rule}", label=label, qty=typed, decimals=decimals)
                  if label else
                  refusal("quantity.precision_plain", rule, qty=typed, decimals=decimals))
        raise HTTPException(status_code=422, detail=detail)


def _typed(quantity) -> float:
    """A quantity as a float; text is read through money's one reader (money.money_number), so
    text that is no number ("12_50", "1e3") raises TypeError like any other non-number."""
    return float(money_number(quantity) if isinstance(quantity, str) else quantity)


def _finer_than(value, decimals: int) -> bool:
    try:
        qty = _typed(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(qty) and exceeds_precision(qty, decimals)


def _positive(value) -> bool:
    try:
        return _typed(value) > 0
    except (TypeError, ValueError):
        return False


def _places(quantity) -> int:
    """The decimal places a stored quantity uses (0.275 -> 3)."""
    return max(0, -Decimal(str(to_float(quantity))).normalize().as_tuple().exponent)


def _line_unit(line: dict, item_unit: dict[str, str]) -> str | None:
    """A line's unit: its own, else its item's, found by item id or SKU."""
    return line.get("unit") or line.get("sell_by") or item_unit.get(line.get("item_id")) \
        or item_unit.get(line.get("sku"))


def _item_units(items: dict[str, dict]) -> dict[str, str]:
    return {key: state.get("sell_by") for entity_id, state in items.items()
            for key in (entity_id, state.get("sku")) if key}


def _still_moving(entity_id: str, entity_type: str, state: dict, items: dict[str, dict]) -> list[tuple[dict, float]]:
    """Each line of a document, list or manufacturing run with the quantity on it that can still
    move: what a document can still receive, ship or carry into a converted document
    (doc_still_moving), a list's lines while it is a draft or finalized (its closing action
    is still to come), and what an open run still has to issue and receive. ``items`` are the
    item states by id, to tell which goods a document already sent out."""
    from celerp.services.document_lines import line_item_id
    from celerp.services.list_behavior import DRAFT, FINALIZED

    if entity_type == "doc":
        return doc_still_moving(state, lambda line: sent_out_by(items.get(line_item_id(line)) or {}, entity_id))
    if entity_type == "mfg_order":
        return run_still_moving(state)
    return [(line, line.get("quantity")) for line in state.get("line_items") or []
            if isinstance(line, dict)] if state.get("status") in (None, DRAFT, FINALIZED) else []


async def require_moving_fits_units(session, company_id, entity_id: str, entity_type: str, state: dict,
                                    also: list[tuple[dict, float]] = (), template: str | None = None) -> None:
    """A document, list or manufacturing run about to move again (unvoided, reopened, back to
    draft, undone, or copied into a new draft or a new document) holds what it can then still
    move, and the item quantities ``also`` names, to its units' decimal places today: a precision
    change let them through while they were history, so they are checked as a line writer checks
    them, under the company lock. ``state`` is the state it is about to take. A quantity finer
    than its unit allows, or in its item's unit once that is no longer one of the company's units,
    is refused 422 naming the line, the unit and the way out, before anything is written; a document a subscription makes names that subscription (``template``)."""
    await require_moving_fits(session, company_id, entity_id, entity_type, state,
                              await get_company_units(session, company_id), also, template)


async def require_moving_fits(session, company_id, entity_id: str, entity_type: str, state: dict, units: list[dict],
                              also: list[tuple[dict, float]] = (), template: str | None = None) -> None:
    """require_moving_fits_units against ``units``, read by the caller: a write reads them under
    the company lock (get_company_units), a page or an advice that only reads takes the
    display copy (read_company_units)."""
    from sqlalchemy import or_, select

    from celerp.models.projections import Projection
    from celerp.services.document_lines import line_item_id

    # A run's moving lines name only their items, so they are known before the items are read.
    named = [line for line, _ in _still_moving(entity_id, entity_type, state, {})] \
        if entity_type == "mfg_order" else [line for line in state.get("line_items") or [] if isinstance(line, dict)]
    keys = {key for line in [*named, *(line for line, _ in also)]
            for key in (line_item_id(line), line.get("sku")) if key}
    items = dict((await session.execute(select(Projection.entity_id, Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "item",
        or_(Projection.entity_id.in_(keys), Projection.state["sku"].as_string().in_(keys))))).all()) if keys else {}
    lines = [*_still_moving(entity_id, entity_type, state, items), *also]
    item_unit = _item_units(items)
    unit_map = build_unit_map(units)
    for line, qty in lines:
        unit = _line_unit(line, item_unit)
        item = items.get(line.get("item_id")) or {}
        label = str(line.get("name") or line.get("sku") or item.get("sku") or item.get("name") or "-")
        # An item is sold by one of the company's units, so a line in its item's unit that is no
        # longer one names a unit removed while this was history: its scan and checks would
        # read it as unknown. A line's own unit can be free text and is not held to the list.
        if unit and unit not in unit_map and unit not in SERVICE_SELL_BY and _positive(qty) \
                and unit in (item_unit.get(line.get("item_id")), item_unit.get(line.get("sku"))):
            add_back = f"add {unit} back in Global Config, Inventory, Units"
            if template:
                raise HTTPException(status_code=422, detail=refusal(
                    "units.template_unit_removed",
                    f"Subscription {template} lists {label} in {unit}, which is no longer one of your units. "
                    f"To go ahead, {add_back}, or cancel this subscription and set up a new one in a unit "
                    f"you have.", template=template, label=label, unit=unit))
            raise HTTPException(status_code=422, detail=refusal(
                "units.moving_unit_removed",
                f"{label} is in {unit}, which is no longer one of your units. To go ahead, {add_back}.",
                label=label, unit=unit))
        decimals = unit_decimals(unit, unit_map)
        if decimals is None or not _finer_than(qty, decimals):
            continue
        places = _places(qty)
        shown = plain_number(float(qty))
        way_out = f"set {unit} back to {places} decimal places in Global Config, Inventory, Units"
        if template:
            raise HTTPException(status_code=422, detail=refusal(
                "units.template_finer_than_unit",
                f"Subscription {template} lists {label} at {shown} {unit}, but {unit} now allows only "
                f"{decimals} decimal places. To go ahead, {way_out}, or cancel this subscription and set up "
                f"a new one with a quantity {unit} allows.",
                template=template, label=label, qty=shown, unit=unit, decimals=decimals, places=places))
        raise HTTPException(status_code=422, detail=refusal(
            "units.moving_finer_than_unit",
            f"{label} holds {shown} {unit}, but {unit} now allows only {decimals} decimal places. "
            f"To go ahead, {way_out}.",
            label=label, qty=shown, unit=unit, decimals=decimals, places=places))


def _partly_received(entity_type: str, state: dict) -> bool:
    """A purchase order or bill that received some of its goods and still expects the rest. It
    cannot be voided, closed or edited while it holds received goods, so a refusal it is named in
    gives it the ways out that work (_PARTLY_RECEIVED)."""
    return entity_type == "doc" and state.get("doc_type") in ("purchase_order", "bill") and any(
        float(line.get("quantity_received") or 0) > 0
        for line in state.get("line_items") or [] if isinstance(line, dict))


# How a partly received purchase order or bill is finished, in every refusal it blocks.
_PARTLY_RECEIVED = ("A purchase order or bill that received only part of its goods is finished in one of two "
                    "ways. While what arrived is still in stock, send it back with Return Goods, void the "
                    "document, and issue it again for what arrived. Otherwise, receive the rest and send that "
                    "back with Return Goods.")


def _unit_type(unit: dict) -> str:
    return unit.get("unit_type") or "quantity"


def _holder_label(entity_id: str, entity_type: str, state: dict) -> tuple[str | None, bool]:
    """A document, list or manufacturing run as the user knows it, and whether it is a
    subscription template."""
    if entity_type == "mfg_order":
        return run_name(state), False
    if entity_type == "doc" and state.get("doc_type") in TEMPLATE_DOC_TYPES:
        return template_label(state, entity_id), True
    return state.get("doc_number") or state.get("ref_id") or state.get("name"), False


async def check_units_change(session, company_id, old_units: list[dict], new_units: list[dict]) -> None:
    """A change to the company's units that would change what stored quantities mean is refused
    with 422, naming a few of the items, open documents and subscriptions that hold them, with the
    way out. Checked in this order, under the caller's company lock:
    - removing a unit (renaming one removes the old name), or changing its type, while an item is
      sold by it or weighed in it, or a line that can still move is in it: the scan, splitting,
      quantity checks and display all read the unit;
    - fewer decimal places for a unit that still holds finer quantities, naming apart the
      subscriptions, since an active or paused subscription's lines cannot be edited: it is
      cancelled and set up again.
    Every item counts, whatever its status, since any item can come back into stock, except one
    written off or sent back to the supplier: that is history, and what Undo write-off or voiding
    the supplier credit note brings back is held to the units of that day. A document, list or run
    counts what it can still move (_still_moving); what a document received or shipped is history
    and never blocks, and a document, list or run that later moves again is held to the units of
    that day by require_moving_fits_units. A new label and more decimal places always pass. A
    unit missing from the old list (deleted, then added back or re-seeded) had no precision to
    compare with, so it is checked against what is stored in it. A line with no unit of its own
    is in its item's unit, found by item id or SKU."""
    from sqlalchemy import or_, select

    from celerp.models.projections import Projection
    from celerp.services.line_measures import FULL, stored_sell_qty

    old = {u["name"]: u for u in old_units}
    new = {u["name"]: u for u in new_units}
    gone = [name for name in old if name not in new]
    retyped = [name for name in old if name in new and _unit_type(new[name]) != _unit_type(old[name])]
    lowered = {name: int(u["decimals"]) for name, u in new.items()
               if name not in old or int(u["decimals"]) < int(old[name].get("decimals") or 0)}
    if not (gone or retyped or lowered):
        return
    names = [*gone, *retyped, *lowered]
    status = Projection.state["status"].as_string()
    rows = (await session.execute(select(Projection.entity_id, Projection.entity_type, Projection.state).where(
        Projection.company_id == company_id,
        or_((Projection.entity_type == "item") & or_(status.is_(None), status != "disposed")
            & or_(Projection.state["sell_by"].as_string().in_(names),
                  Projection.state["weight_unit"].as_string().in_(names)),
            Projection.entity_type.in_(("doc", "list")) & or_(status.is_(None), status != "void"),
            Projection.entity_type == "mfg_order"),
    ))).all()
    items = {entity_id: state for entity_id, entity_type, state in rows if entity_type == "item"}
    item_unit = _item_units(items)
    rows = [(entity_id, entity_type, state,
             None if entity_type == "item" else _still_moving(entity_id, entity_type, state, items))
            for entity_id, entity_type, state in rows]

    def holding(name: str, item_holds, line_holds) -> tuple[list[str], list[str], list, bool]:
        """Who holds ``name``: the items, documents, lists and runs, apart the subscriptions, the
        quantities they hold it with, and whether a partly received document is among them.
        ``item_holds(state)`` gives an item's quantities that hold it, ``line_holds(qty)`` tells
        whether a moving line's quantity does."""
        holders: list[str] = []
        templates: list[str] = []
        held: list = []
        partly_received = False
        for entity_id, entity_type, state, lines in rows:
            if entity_type == "item":
                quantities = item_holds(state)
                label, template = state.get("sku") or state.get("name"), False
            else:
                quantities = [qty for line, qty in lines if _line_unit(line, item_unit) == name and line_holds(qty)]
                label, template = _holder_label(entity_id, entity_type, state)
            if quantities:
                (templates if template else holders).append(str(label or "-"))
                held.extend(quantities)
                partly_received = partly_received or _partly_received(entity_type, state)
        return holders, templates, held, partly_received

    def first_three(labels: list[str]) -> str:
        # Split pieces share their parent's SKU, so a name is given once, in the order found.
        return ", ".join(list(dict.fromkeys(labels))[:3])

    for name in [*gone, *retyped]:
        holders, templates, _, partly_received = holding(
            name, lambda state, name=name: [state.get("quantity")] if name in (
                state.get("sell_by"), state.get("weight_unit")) else [], _positive)
        if not (holders or templates):
            continue
        examples = first_three([*holders, *templates])
        lead = f"items, open documents or subscriptions still use it ({examples})"
        way_out = "Give those items another unit, and finish those documents or cancel those subscriptions first"
        if name in gone and partly_received:
            detail = refusal(
                "units.unit_removed_under_partly_received",
                f"{name} cannot be removed: {lead}. {way_out}. {_PARTLY_RECEIVED} Or keep {name}.",
                unit=name, examples=examples)
        elif name in gone:
            detail = refusal(
                "units.unit_removed_in_use",
                f"{name} cannot be removed: {lead}. {way_out}, or keep {name}.",
                unit=name, examples=examples)
        elif partly_received:
            detail = refusal(
                "units.unit_type_changed_under_partly_received",
                f"{name} cannot change its type: {lead}. {way_out}. {_PARTLY_RECEIVED} Or keep {name} as it is.",
                unit=name, examples=examples)
        else:
            detail = refusal(
                "units.unit_type_changed_in_use",
                f"{name} cannot change its type: {lead}. {way_out}, or keep {name} as it is.",
                unit=name, examples=examples)
        raise HTTPException(status_code=422, detail=detail)

    for name, decimals in lowered.items():
        def finer_in_item(state: dict, name=name, decimals=decimals) -> list:
            if state.get("sell_by") != name:
                return []
            sell_qty = stored_sell_qty(state.get("default_sell_qty"))
            return [q for q in (state.get("quantity"), *([] if sell_qty in (None, FULL) else [sell_qty]))
                    if _finer_than(q, decimals)]

        holders, templates, finer, partly_received = holding(
            name, finer_in_item, lambda qty, decimals=decimals: _finer_than(qty, decimals))
        if not (holders or templates):
            continue
        examples, named = first_three(holders), first_three(templates)
        current = int(old[name].get("decimals") or 0) if name in old else max(decimals, *map(_places, finer))
        lead = f"{name} cannot go to {decimals} decimal places"
        change = "Change those quantities or finish those documents"
        cancel = f"set up new ones with quantities {name} allows"
        if not templates and partly_received:
            detail = refusal(
                "units.precision_lowered_under_partly_received",
                f"{lead}: items or open documents still hold quantities with more ({examples}). {change} first. "
                f"{_PARTLY_RECEIVED} Or keep {current} decimal places.",
                unit=name, decimals=decimals, examples=examples, current=current)
        elif not templates:
            detail = refusal(
                "units.precision_lowered_under_quantities",
                f"{lead}: items or open documents still hold quantities with more ({examples}). {change} first, "
                f"or keep {current} decimal places.",
                unit=name, decimals=decimals, examples=examples, current=current)
        elif not holders:
            detail = refusal(
                "units.precision_lowered_under_templates",
                f"{lead}: subscriptions still list quantities with more ({named}). Cancel them and {cancel}, "
                f"or keep {current} decimal places.",
                unit=name, decimals=decimals, examples=named, current=current)
        else:
            both = (f"{lead}: items or open documents ({examples}) and subscriptions ({named}) still hold quantities "
                    f"with more. {change}, and cancel those subscriptions and {cancel}.")
            params = dict(unit=name, decimals=decimals, examples=examples, templates=named, current=current)
            if partly_received:
                detail = refusal("units.precision_lowered_under_partly_received_and_templates",
                                 f"{both} {_PARTLY_RECEIVED} Or keep {current} decimal places.", **params)
            else:
                detail = refusal("units.precision_lowered_under_quantities_and_templates",
                                 f"{both} Or keep {current} decimal places.", **params)
        raise HTTPException(status_code=422, detail=detail)


def validate_positive(qty: float, *, label: str = "Quantity") -> None:
    """Raise HTTP 422 if *qty* is not strictly positive."""
    if qty <= 0:
        raise HTTPException(
            status_code=422,
            detail=catalog_refusal("error.qty_positive", label=label),
        )


def validate_line_quantity(
    qty: float,
    sell_by: str | None,
    unit_map: dict[str, dict],
    *,
    label: str = "Quantity",
    require_positive: bool = True,
) -> None:
    """Validate a single line quantity against its sell_by unit.

    - Skips all validation when sell_by is absent, unknown, or a service type
      (legacy lines and free-text items are not constrained).
    - Enforces positive value when sell_by is a known stocked unit, unless
      require_positive is False (an audit list records a real zero on-hand count).
    - Enforces decimal precision according to the unit config.
    """
    decimals = unit_decimals(sell_by, unit_map)
    if decimals is None:
        return
    if require_positive:
        validate_positive(qty, label=label)
    validate_quantity(qty, decimals, label=label)


def plain_number(quantity: float | Decimal | int) -> str:
    """A number with every digit it holds and no trailing zeros, never rounded to a few
    significant digits or written in exponent form (12345.678 stays 12345.678, 7.0 is 7).
    A Decimal or whole number is written exactly as it is; a float is rounded to 10 places
    first, the precision quantity writers round to, so a float sum such as 0.1 + 0.2 reads 0.3."""
    exact = isinstance(quantity, (Decimal, int)) and not isinstance(quantity, bool)
    d = Decimal(quantity) if exact else Decimal(str(round(quantity, 10) + 0.0))
    text = format(d, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if d == 0 else text


def format_qty(value, unit_name: str | None, unit_map: dict[str, dict]) -> str:
    """Format a quantity value according to its unit's decimal precision.

    Returns a string with exactly `decimals` decimal places for known units,
    or every digit of the value without trailing zeros for unknown/absent units.
    Falls back to str() if value is not numeric.
    """
    if value is None or value == "":
        return ""
    try:
        qty = to_float(value)
    except (ValueError, TypeError):
        return str(value)
    if unit_name and unit_name in unit_map:
        decimals = unit_map[unit_name].get("decimals", None)
        if decimals is not None:
            return f"{qty:.{decimals}f}"
    # Unknown unit: no precision to apply, so show the value as stored.
    return plain_number(qty)
