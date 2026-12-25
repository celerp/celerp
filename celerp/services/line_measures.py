# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Shared rendering of a doc line's pieces/weight measures.

A document line carries an invoiced quantity plus, for splittable inventory, a
pieces and/or weight breakdown. Three render paths (the finalized on-screen
table, the HTML print view, and the reportlab PDF) show that breakdown the same
way, so the rules live here:

- the value comes from the line, falling back to the parcel item for legacy
  lines that predate the pieces/weight fields;
- the measure that the quantity already *is* (a piece-sold item's pieces, a
  weight-sold item's weight) is skipped to avoid repeating the qty column.
"""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal, InvalidOperation

from fastapi import HTTPException

from celerp.accounting_roles import refusal
from celerp.services.money import to_decimal, to_float, typed_float
from celerp.services.units import exceeds_precision, is_non_stock_line, is_pieces_unit, is_weight_unit, item_net_weight, net_weight_in_other_unit, validate_quantity
from ui.i18n import t


def splitting_allowed(state: dict) -> bool:
    """Whether a parcel/item may be split, resolving a possibly-unset default.

    Unset or None allow_splitting means splittable; only an explicit False
    blocks. Single source of truth for the split default across every consumer.
    """
    return state.get("allow_splitting") is not False


# Default Sell Qty: how much one scan places on a goods-out record. ``FULL`` is everything
# left in what the code stands for; a number is that amount per scan.
FULL = "full"


def stored_sell_qty(value) -> Decimal | str | None:
    """A stored Default Sell Qty read as FULL, a positive finite Decimal, or None (unset).
    Anything else (text that is no money number, zero, a negative, a boolean) reads as unset."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and value.strip().lower() == FULL:
        return FULL
    qty = to_decimal(value, tolerant=True)
    return qty if qty is not None and qty > 0 else None


def floor_to_unit(qty: Decimal, unit_name: str | None, unit_map: dict) -> Decimal:
    """``qty`` rounded down to the decimals the named unit allows; unchanged for a unit
    the company does not define. Rounding down never places more than is there."""
    unit = unit_map.get(unit_name or "")
    if unit is None:
        return qty
    return qty.quantize(Decimal(10) ** -int(unit.get("decimals") or 0), rounding=ROUND_DOWN)


def proposed_sell_qty(state: dict, unit_map: dict) -> Decimal | str:
    """What one scan of this lot proposes: FULL or a positive amount. A whole piece is
    always FULL; then the item's Default Sell Qty, rounded down to its unit; unset, a
    piece unit (or a unit the company does not define) proposes 1 and any other unit FULL."""
    if not splitting_allowed(state):
        return FULL
    sell_by = state.get("sell_by")
    stored = stored_sell_qty(state.get("default_sell_qty"))
    if stored == FULL:
        return FULL
    if stored is not None:
        try:
            qty = floor_to_unit(stored, sell_by, unit_map)
        except InvalidOperation:
            qty = Decimal(0)
        if qty > 0:
            return qty
    unit = unit_map.get(sell_by or "")
    if unit is None or unit.get("unit_type") == "pieces":
        return Decimal(1)
    return FULL


def validate_default_sell_qty(value, sell_by: str | None, unit_map: dict) -> str | float | None:
    """The Default Sell Qty to store: None for unset or blank, FULL in any case, or a
    positive number the item's unit allows that the stored float keeps exactly (typed_float,
    judged before the unit). Anything else is refused with 422."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    stored = stored_sell_qty(value)
    if stored is None:
        raise HTTPException(status_code=422, detail=refusal(
            "item.default_sell_qty_invalid", "Default Sell Qty must be Full or a number above 0."))
    if stored == FULL:
        return FULL
    qty = typed_float(stored)
    unit = unit_map.get(sell_by or "")
    if unit is not None:
        validate_quantity(qty, int(unit.get("decimals") or 0), label=t("field.label.default_sell_qty"))
    return qty


# What a user was doing when a lot that may not be split stood in the way, as the verb
# the refusal names (each a translated phrase of its own).
_SPLIT_ACTIONS = {
    "return": refusal("lots.split_action.return", "return"),
    "ship": refusal("lots.split_action.ship", "ship"),
    "reserve": refusal("lots.split_action.reserve", "reserve"),
    "take_back": refusal("lots.split_action.take_back", "take back"),
    "write_off": refusal("lots.split_action.write_off", "write off"),
    "invoice": refusal("lots.split_action.invoice", "invoice"),
    "transfer": refusal("lots.split_action.transfer", "move"),
}


def splitting_off(sku: str, action: str) -> dict:
    """The one refusal for moving part of a lot whose Allow Splitting is off. ``action``
    is a key of _SPLIT_ACTIONS; the whole parcel can always move."""
    verb = _SPLIT_ACTIONS[action]
    return refusal(
        "lots.splitting_off",
        f"Allow Splitting is off for {sku}. To {verb['message']} part of it, turn on Allow "
        f"Splitting for the item, or {verb['message']} the whole parcel.",
        sku=sku, action=verb)


def _g(value) -> str:
    """Format a measure number without trailing zeros (3.0 -> '3', 4.5 -> '4.5')."""
    return f"{to_float(value):g}"


def shared_unit_total(measures) -> tuple[float, str] | None:
    """The sum of per-line ``(value, unit)`` measures and their unit, or None unless EVERY line
    carries a value in one shared, named unit. A partial sum would understate the total and a
    mixed one (kg plus carats) means nothing, so incomplete or mixed data has no total."""
    quantities, units = [], set()
    for value, unit in measures:
        if value in (None, "", 0) or not unit:
            return None
        quantities.append(to_float(value))
        units.add(unit)
    if len(units) != 1:
        return None
    return sum(quantities), units.pop()


def item_measure_meta(item: dict, unit_map: dict) -> dict:
    """Project a (flattened) inventory item to the measure-meta a doc line needs.

    Single source for both the doc page's item_meta_map and the line-item picker.
    """
    sell_by = item.get("sell_by")
    weight, weight_unit = item_net_weight(item, unit_map)
    return {
        "sell_by": sell_by,
        "allow_splitting": splitting_allowed(item),
        "quantity": item.get("quantity"),
        "weight": weight,
        "weight_unit": weight_unit,
        # flatten_item lifts attributes.* to the top level, so pieces is here.
        "pieces": item.get("pieces"),
        "qty_is_weight": is_weight_unit(sell_by, unit_map),
        "qty_is_pieces": is_pieces_unit(sell_by, unit_map),
        "non_stock": is_non_stock_line(item.get("inventory_type"), sell_by),
        # A weight the item records in another weight unit than the one it is sold by (2 gram on
        # an item sold by the carat) is a measurement of its own, shown beside the quantity.
        "recorded_weight": (item.get("weight"), item.get("weight_unit")) if net_weight_in_other_unit(item, unit_map) else None,
    }


def in_lot_unit(line: dict, lot: dict) -> bool:
    """Whether a line's quantity is counted in its lot's sell unit: the line names no unit of
    its own (read in the lot's) or names that one. A quantity in another unit (a purchase unit,
    an alternative selling unit) is never compared with the lot's quantity nor multiplied by its
    per-unit figures: units carry no conversion between them."""
    unit = line.get("unit") or line.get("sell_by")
    return not unit or unit == lot.get("sell_by")


def _classify(line: dict, unit_map: dict | None, meta: dict) -> tuple[bool, bool]:
    """Return (qty_is_pieces, qty_is_weight) for the line's own unit: the lot's precomputed
    flags classify it only when the line is counted in the lot's unit (in_lot_unit), else the
    line's unit is classified against unit_map."""
    if meta and "qty_is_pieces" in meta and in_lot_unit(line, meta):
        return bool(meta["qty_is_pieces"]), bool(meta["qty_is_weight"])
    unit = line.get("unit") or line.get("sell_by") or ""
    return is_pieces_unit(unit, unit_map or {}), is_weight_unit(unit, unit_map or {})


def resolve_line_measures(line: dict, *, unit_map: dict | None = None, item_meta: dict | None = None):
    """Resolve the displayable (pieces, weight, weight_unit, qty_is_pieces,
    qty_is_weight) for a line, falling back to the parcel item when the line
    itself has no stored measure and is for the whole parcel."""
    meta = item_meta or {}
    qty_is_pieces, qty_is_weight = _classify(line, unit_map, meta)
    # For the measure the quantity IS, the value is the line's own quantity (the
    # invoiced amount). The other measure falls back to the parcel item only when the
    # line takes all of it, counted in the lot's unit: what a part of a parcel measures is
    # unknown, never the whole's, and an equal number in another unit is not the whole.
    line_qty = line.get("quantity")
    lot_qty = meta.get("quantity")
    whole_lot = (in_lot_unit(line, meta) and line_qty is not None and lot_qty is not None
                 and abs(float(line_qty) - float(lot_qty)) <= 1e-9)
    pieces = line.get("pieces")
    if pieces is None:
        pieces = line_qty if qty_is_pieces else (meta.get("pieces") if whole_lot else None)
    # A weight and its unit are one measurement: one the line records with its unit is
    # kept as recorded; only a line with no unit of its own takes one from what it weighs.
    weight, weight_unit = line.get("weight"), line.get("weight_unit")
    if weight is not None and weight_unit:
        return pieces, weight, weight_unit, qty_is_pieces, qty_is_weight
    if qty_is_weight and weight is None and whole_lot and meta.get("recorded_weight"):
        # The whole lot also records its weight in another unit: that measurement is shown.
        weight, weight_unit = meta["recorded_weight"]
    elif qty_is_weight:
        # A weight-sold line weighs its quantity, so its unit IS the line's unit.
        weight = line_qty if weight is None else weight
        weight_unit = (line.get("unit") or line.get("sell_by") or meta.get("sell_by")
                       or weight_unit or meta.get("weight_unit") or "")
    elif weight is None:
        # The whole lot's weight comes with the lot's unit.
        weight, weight_unit = (meta.get("weight"), meta.get("weight_unit") or "") if whole_lot else (None, weight_unit or "")
    else:
        weight_unit = meta.get("weight_unit") or ""
    return pieces, weight, weight_unit, qty_is_pieces, qty_is_weight


def measure_sublines(line: dict, *, unit_map: dict | None = None, item_meta: dict | None = None) -> list[str]:
    """Dash-prefixed measure lines for a line's description cell, e.g.
    ``["- 3 pcs.", "- 4.5 carat"]``. The measure the quantity already is gets
    skipped (a weight recorded in another unit than the quantity's is not that measure);
    absent measures are omitted."""
    pieces, weight, weight_unit, qty_is_pieces, qty_is_weight = resolve_line_measures(
        line, unit_map=unit_map, item_meta=item_meta
    )
    quantity_unit = line.get("unit") or line.get("sell_by") or (item_meta or {}).get("sell_by")
    out: list[str] = []
    if pieces is not None and not qty_is_pieces:
        out.append(f"- {_g(pieces)} pcs.")
    if weight is not None and not (qty_is_weight and weight_unit == quantity_unit):
        out.append(f"- {_g(weight)} {weight_unit}".rstrip())
    return out


def qty_label(line: dict) -> str:
    """The quantity with its unit, e.g. "2 carat" — clearer than a bare number."""
    qty = line.get("quantity")
    if qty is None:
        qty = line.get("qty")
    if qty is None:
        return ""
    unit = line.get("unit") or line.get("sell_by") or ""
    return f"{_g(qty)} {unit}".strip()


def line_label(line: dict) -> str:
    """What to call a document line in a single cell.

    The SKU first, because that is the identifier a catalogue line is filed
    under. A service line has none, and a line posted through the API may carry
    only a name, so both of those are tried before the line goes unnamed.
    Anything that names a line elsewhere (an event brief, a report) names it
    from here, so the same line never appears under two different labels.
    """
    return str(line.get("sku") or line.get("description") or line.get("name") or "")


def line_name(number: int, label: str) -> str:
    """A line as a message names it: its number and, when it has one, its label in quotes."""
    return f'{number} "{label}"' if label else str(number)


LINE_IDENTIFIER_MODES: tuple[str, ...] = ("sku", "barcode", "barcode_sku")


def line_identifier(line: dict, mode: str) -> tuple[str, str | None]:
    """(primary, secondary) identifier text for a doc line under the company's
    line_item_identifier mode.

    - "sku": the SKU alone (default; the historical rendering)
    - "barcode": the line's barcode, falling back to SKU when it has none
    - "barcode_sku": barcode stacked over SKU; collapses to the SKU alone
      when the line has no barcode

    The barcode is never truncated by any renderer: it is a verification
    artifact (barcode carries physical-lot identity; SKU may repeat).
    """
    sku = str(line.get("sku") or "")
    barcode = str(line.get("barcode") or "")
    if mode == "barcode":
        return (barcode or sku, None)
    if mode == "barcode_sku" and barcode:
        return (barcode, sku or None)
    return (sku, None)


def identifier_backfill(line: dict, item_state: dict) -> None:
    """Fill a line's barcode from its catalog item when the line lacks it.

    Lines saved before barcodes were stamped at add time carry none; the
    linked item is the only source. Never overwrites a stamped value, so a
    finalized document keeps showing the barcode that was actually scanned.
    Same shape as customs_backfill (celerp.services.shipping).
    """
    if not line.get("barcode"):
        v = item_state.get("barcode")
        if v:
            line["barcode"] = str(v)


def measure_locks(meta: dict, *, allow_split: bool | None = None) -> dict:
    """Editability of the draft PCS / WEIGHT / QTY cells for a parcel.

    A cell is locked when the parcel doesn't track that measure, when the
    quantity already IS that measure, or when splitting is disallowed.
    """
    allow = allow_split if allow_split is not None else splitting_allowed(meta)
    return {
        "pcs_locked": meta.get("pieces") is None or bool(meta.get("qty_is_pieces")) or not allow,
        "weight_locked": meta.get("weight") is None or bool(meta.get("qty_is_weight")) or not allow,
        "qty_locked": not allow,
    }


def sell_qty_misfit(stored, sell_by: str | None, unit_map: dict) -> float | None:
    """The stored Default Sell Qty number when the unit *sell_by* cannot hold it, else None."""
    qty = stored_sell_qty(stored)
    unit = unit_map.get(sell_by or "")
    if qty in (None, FULL) or unit is None or not exceeds_precision(float(qty), int(unit.get("decimals") or 0)):
        return None
    return float(qty)


def check_sell_qty_fits_unit(stored, sell_by: str | None, unit_map: dict) -> None:
    """A unit change under a stored Default Sell Qty number: refused with 422 when the new
    unit cannot hold it, naming what to change first. Never rounded to fit."""
    qty = sell_qty_misfit(stored, sell_by, unit_map)
    if qty is None:
        return
    raise HTTPException(status_code=422, detail=refusal(
        "item.default_sell_qty_unit_change",
        f"This unit cannot hold the Default Sell Qty of {qty:g}. Change Default Sell Qty to Full or a number "
        "the unit allows, then change the unit.", qty=f"{qty:g}"))
