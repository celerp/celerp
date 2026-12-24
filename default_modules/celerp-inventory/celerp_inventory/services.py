# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

import functools
import hashlib
import inspect
import json
import logging
import math
import re
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import Select, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import LOT_ACCOUNT_FIELD, SCHEMA_KEY, AccountRole, Refused, catalog_refusal, refusal
from celerp.connectors.ownership import PRODUCT_CHANNEL_PLATFORMS
from celerp.services.currencies import KNOWN_CURRENCY_CODES
from celerp.events.engine import emit_event, find_event_by_idempotency, request_fingerprint
from celerp.importers.results import BatchImportResult as _BatchImportResult, ImportOutcome, record_refused
from celerp.importers.schema import IMPORT_ITEM_STATUSES
from celerp.inventory_codes import (
    PHYSICAL_CODE_RESOLVE_EXCLUDED_STATUSES,
    normalize_rfid_epc,
    validate_barcode,
    validate_gtin,
    validate_rfid_epc,
    validate_sku,
)
from celerp.models.company import Company, Location
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from celerp.services.account_roles import current_settings, is_consigned, lot_account, sold_lot_account, sold_lot_key
from celerp.services.business_time import business_date_at
from celerp.services.fulfill import returned_from
from celerp.services.demo import delete_untouched_demo_items
from celerp.services.goods_cost import (GOODS_COST_UNKNOWN, clears_goods_cost, event_goods_costs, lot_label,
                                       negative_cost_error, writes_goods_cost)
from celerp.services.cost_visibility import COST_ITEM_KEYS
from celerp.services.money import (SIDES, Booked, allocate_pro_rata, booked_shares, currency_dp, figure_text, money_display, money_number, money_net, money_total, received_share, round_basis, round_money, to_decimal, to_float,
                                   to_stored_float, unit_price_from_total, unstorable_refusal)
from celerp.services.company_lock import holds_company_lock, lock_company, lock_projections, locked_company
from celerp.services.physical_codes import code_in_use, lock_item_code_namespace
from celerp.services.lot_origin import (
    CONFIRM_VALUE_JUMP,
    DELETED,
    book_lot_value,
    held_value,
    is_deleted,
    is_value_jump,
    jump_confirmed,
    place_company_stock,
    recognize_opening_lots,
    recorded_value,
    self_booked,
    value_jump_refusal,
)
from celerp.importers.tabular import SYSTEM_SKIP_COLS, CsvImportSpec, cell_error_code, finite_float, unread_number_code
from celerp.services.item_erasure import erased_from_connector
from celerp.services.field_schema import AMOUNT_ITEM_KEYS, COST_SCHEMA_KEYS, reject_system_item_fields
from celerp.services.peer_import import SourceRevision
from celerp.services.line_measures import check_sell_qty_fits_unit, validate_default_sell_qty
from celerp.services.permissions import role_has_permission
from celerp.services.vertical_presets import category_item_defaults
from celerp.services.pricing import (
    derived_price_keys, get_price_config, is_cost_list_name, is_cost_price_type, is_derived, price_key,
    price_keys_in, PRICE_SUFFIXES, resolve_price, stored_price,
)
from celerp.services.units import (
    SERVICE_SELL_BY,
    WEIGHT_FIELDS,
    build_unit_map,
    exceeds_precision,
    get_company_units,
    is_pieces_unit,
    is_weight_unit,
    net_weight_conflict,
    net_weight_fields,
    net_weight_in_other_unit,
    net_weight_refusal,
    plain_number,
    quantity_in_unit,
    sell_unit_needs_quantity,
    unit_decimals,
    validate_quantity,
)
from celerp_inventory.projections import is_core_item_key
from ui.i18n import category_label_everywhere, t

if TYPE_CHECKING:  # a protected class, imported where it is used
    from celerp.connectors.base import ExternalImportRecord

logger = logging.getLogger(__name__)

# Internally assigned SKUs/barcodes are short zero-padded sequences; imported
# EAN-13/GTIN-14 barcodes (13-14 digits) are excluded from the sequence scan so
# they are never re-used as the next internal code.
_MAX_SEQ_DIGITS = 9
_SEQ_WIDTH = 6


# Fields that must NOT be inherited from parent in split/transform (child gets fresh values).
# Everything else in parent.state is inherited automatically (copy-all-then-override).
_CHILD_RESET_FIELDS: frozenset[str] = frozenset({
    # Identity - always overridden explicitly
    "sku",
    "barcode",      # recalculated: new entity needs a new unique barcode
    "rfid_epc",     # physical RFID/EPC tag: bound to one physical unit, never inherited by a new one
    "idempotency_key", # connector identity belongs to the catalog/product anchor
    "external_links",  # external channel identity must never be cloned onto a physical child
    "_catalog_sku_aliases",  # internal catalog-anchor SKU history never belongs on a lot
    # Quantity / cost - set by split math or pricing events
    "quantity",
    "weight",
    "pieces",
    "cost_total",
    "cost_price",
    "cost_base",
    "cost_landed",
    "landed_costs",
    GOODS_COST_UNKNOWN,
    # Status - children start as available regardless of parent's terminal status, so
    # they never carry the parent's document or line pairing either
    "status",
    "status_doc_id",
    "status_doc_number",
    "status_line_entity_id",
    # Timestamps - set fresh
    "created_at",
    "updated_at",
    # Relationship - set by split/transform logic. A lot's lineage is its own: a part split
    # off it records split_from, a transform's product records transformed_from, and neither
    # inherits the lot's own.
    "parent_id",
    "parent_sku",
    "split_from",
    "transformed_from",
    "transformed_into",
})


def lot_fields(parent_state: dict) -> dict:
    """The fields a new lot of an item inherits from it: everything but identity, quantity,
    cost, status, timestamps and lineage, which each new lot sets for itself. A part of
    a lot keeps the lot's inventory account, recorded or not, so it never takes today's."""
    return {**{k: v for k, v in parent_state.items() if k not in _CHILD_RESET_FIELDS},
            LOT_ACCOUNT_FIELD: parent_state.get(LOT_ACCOUNT_FIELD)}


async def _next_seq(session: AsyncSession, company_id) -> int:
    """Return the next integer in the shared SKU/barcode sequence for a company.

    Scans integer-valued SKUs and barcodes together so the two namespaces never
    collide (a barcode assigned during a split is never re-used as a SKU on the
    next create). Only barcodes with <= _MAX_SEQ_DIGITS digits count, excluding
    imported EAN-13/GTIN-14 barcodes while covering every internally assigned one.
    """
    sku_vals = (await session.execute(
        select(Projection.state["sku"].as_string()).where(
            Projection.company_id == company_id,
            Projection.entity_type == "item",
        )
    )).scalars().all()
    barcode_vals = (await session.execute(
        select(Projection.state["barcode"].as_string()).where(
            Projection.company_id == company_id,
            Projection.entity_type == "item",
        )
    )).scalars().all()
    all_vals = list(sku_vals) + [v for v in barcode_vals if v and len(v) <= _MAX_SEQ_DIGITS]
    return max((int(v) for v in all_vals if v and str(v).isdigit()), default=0) + 1


async def allocate_internal_codes(session: AsyncSession, company_id, count: int = 1) -> list[str]:
    """Lock the company's code namespace and return ``count`` fresh codes, each free.

    The lock makes the scan-then-mint atomic against concurrent allocators. Codes are
    zero-padded to the standard internal width and are guaranteed distinct within the
    returned batch. Starting from the next sequential value, any candidate already held
    as a barcode OR an rfid_epc is skipped: the two fields share one physical-code
    namespace, and the sequence scan counts integer SKUs and barcodes only, so a numeric
    EPC can equal the next sequential code. Skipping here is the single guard every
    internal-mint path inherits, so no caller re-implements the availability check.
    """
    await lock_item_code_namespace(session, company_id)
    codes: list[str] = []
    candidate = await _next_seq(session, company_id)
    while len(codes) < count:
        code = str(candidate).zfill(_SEQ_WIDTH)
        if not await code_in_use(session, company_id, code):
            codes.append(code)
        candidate += 1
    return codes


class CostRestatementConflict(Refused):
    """A cost change whose downstream consequences cannot be reconciled exactly."""


def _lineage_missing(label: str) -> CostRestatementConflict:
    return CostRestatementConflict("inventory.err_restate_lineage_missing",
                                   f"{label} is merged, but its merge lineage is not recorded", lot=label)


def _history_refusal(label: str, movement: str, remaining: bool) -> CostRestatementConflict:
    """The refusal of a correction that cannot be carried exactly through ``movement`` in
    the history of the lot ``label``. ``remaining``: the lot holds stock whose value can be
    set on its own instead (the cost editor's remaining-stock scope)."""
    if remaining:
        return CostRestatementConflict(
            "inventory.err_restate_history_held",
            f"{label}'s cost cannot be traced exactly through {movement}, so the correction cannot be "
            "carried into its history automatically. You can revalue only the stock it still holds "
            "instead; its earlier accounts may then need a separate review",
            lot=label, movement=movement, remaining=True)
    return CostRestatementConflict(
        "inventory.err_restate_history",
        f"{label}'s cost cannot be traced exactly through {movement}, so the correction cannot be "
        "carried into its history automatically. Its earlier accounts may need a separate review, and a journal "
        "entry can correct them", lot=label, movement=movement, remaining=False)


# History that takes stock out of a lot to somewhere no correction can follow exactly.
UNTRACEABLE_COST_EVENTS = frozenset(("item.transform", "item.consumed", "item.returned_to_supplier"))


def goods_basis(state: dict) -> float | None:
    """The lot's goods cost (before landed cost), or None when it has no cost."""
    basis = state.get("cost_base")
    if basis is None:
        basis = state.get("cost_total")
    return None if basis is None else round_basis(basis)


def replaced_price(state: dict, price_type: str) -> float | None:
    """The value an item.pricing.set of ``price_type`` replaces, in the unit of its
    new_price, or None when the item has none: the goods basis for cost_total, the
    goods unit cost for cost_price (neither when the goods cost is not known), a cost
    list's own key, else the item's price on that list."""
    if price_type in COST_ITEM_KEYS and not goods_cost_known(state):
        return None
    if price_type == "cost_total":
        return goods_basis(state)
    if price_type == "cost_price":
        unit = to_float(state.get("cost_price"), tolerant=True)
        if unit is not None:
            return unit
        basis, qty = goods_basis(state), to_float(state.get("quantity"), tolerant=True) or 0
        return round(basis / qty, 10) if basis is not None and qty > 0 else None
    if is_cost_price_type(price_type):
        return to_float(state.get(price_type), tolerant=True)
    return stored_price(state, price_type)


def goods_cost_known(state: dict) -> bool:
    """Whether the lot carries a known goods cost: a goods basis, or the unit cost an empty
    lot keeps for stock to come, and no GOODS_COST_UNKNOWN. Margins, unit costs, Cost-based
    prices and merges read this, never the value alone."""
    if state.get(GOODS_COST_UNKNOWN):
        return False
    return goods_basis(state) is not None or (
        state.get("cost_price") is not None and float(state.get("quantity") or 0) <= 0)


def line_rate(item: dict, price_list: str) -> float | None:
    """The unit rate a document line takes from a flattened item on a price list, or None
    when the list is a cost list and the item's goods cost is not known: the line is left
    unpriced rather than priced at a cost no one knows."""
    if is_cost_list_name(price_list) and not goods_cost_known(item):
        return None
    return resolve_price(item, price_list)


def goods_cost_empty(state: dict) -> bool:
    """A lot holding no units and no goods value (its value is landed cost only, or nothing).
    It neither makes a merge or a receipt into it of unknown goods cost nor of known."""
    if float(state.get("quantity") or 0) != 0:
        return False
    landed = money_total((state.get("landed_costs") or {}).values())
    return round_basis(to_decimal(recorded_value(state)) - landed, refuse=False) == 0


class CostRefused(Refused):
    """A cost a door refuses to write."""


class CostTotalBelowLanded(CostRefused):
    """A cost total entered below the landed cost the lot carries."""

    def __init__(self, landed: float):
        super().__init__("inventory.cost_total_below_landed",
                         f"The cost total can't be less than the landed cost of {money_display(landed, None)} this item carries.",
                         landed=money_display(landed, None))


class CostTextInvalid(CostRefused):
    """Text that is not a cost: not a number, negative, an exponent, or a decimal comma."""

    def __init__(self):
        super().__init__("inventory.cost_text_invalid",
                         "Enter the cost as a number, with a dot for decimals (for example 1234.56).")


class CostNeedsQuantity(CostRefused):
    """A unit cost typed on a lot holding no units."""

    def __init__(self):
        super().__init__("inventory.cost_unit_needs_quantity",
                         "Set the quantity first: a unit cost needs units to apply to.")


class CostVersionStale(CostRefused):
    """A cost saved from an item version that has moved since its editor opened. It names no
    value: a writer who may set costs without seeing them learns none from it."""

    def __init__(self):
        super().__init__("inventory.cost_version_stale",
                         "This item changed since you opened it, so the cost was not saved. Open it again to see it as it is now.")


COST_PLACEHOLDER = "--"


def parse_cost(text: str) -> Decimal | None:
    """A cost typed or shown at any door, read as money text (money.money_number) after an
    optional currency symbol. Empty text and the "--" an empty cell shows read as no cost (None).
    Text that is no money number ("12,35", an exponent, nan or inf) and a negative are refused
    (CostTextInvalid), never read as some other number."""
    if not isinstance(text, str):
        raise TypeError("a cost is read from the text the door shows or the user typed")
    s = text.strip()
    if s in ("", COST_PLACEHOLDER):
        return None
    s = s.lstrip("".join(c for c in s if unicodedata.category(c) == "Sc")).strip()
    number = None if s.startswith("-") else money_number(s)
    if number is None:
        raise CostTextInvalid()
    return number


def cost_written_back(state: dict, typed: str, *, opened: str, now: str, per_unit: bool = False) -> dict | None:
    """The goods-cost change (``fields_changed`` of an item.updated) a cost written back at a
    door means, or None when it changes nothing. Every door (inventory cells, the Pricing tab,
    the transform page, the item import) hands over the text the user sent (``typed``), the
    text its editor opened with (``opened``), and the text it shows for the lot now (``now``),
    both of those from the one formatter that renders the door. No precision is involved.

    The text the editor opened with sent back is no change, and so is the text the door shows
    now (a second Enter). A lot changed since its editor opened is refused by the writer, which
    checks the item version the door sent under the item's lock (CostVersionStale). Else the
    typed value is applied exactly: the lot's whole value, landed cost included, or with ``per_unit`` that
    value per unit (typed x quantity, in Decimal). Its goods cost is the total less the landed
    cost the lot carries; an empty text clears it. A lot whose goods cost is not known opens its
    editors empty, so any number sent there is a deliberate set and confirms it.

    Raises TypeError for a value that is not text, CostTextInvalid for text that is not a cost,
    CostNeedsQuantity for a unit cost on a lot without units, CostTotalBelowLanded for a total
    below the landed cost."""
    value, was, shown = parse_cost(typed), parse_cost(opened), parse_cost(now)
    if value == was or value == shown:
        return None
    if value is None:
        return {"cost_total": {"new": None}}
    qty = float(state.get("quantity") or 0)
    if per_unit and not qty:
        raise CostNeedsQuantity()
    total = round_basis(value * Decimal(repr(qty)) if per_unit else value)
    landed = money_total((state.get("landed_costs") or {}).values())
    if total < landed:
        raise CostTotalBelowLanded(round_basis(landed))
    return {"cost_total": {"new": round_basis(to_decimal(total) - landed)}}


def recipe_standard_unit_cost(state: dict) -> float | None:
    """The rolled standard unit cost of a recipe-backed (manufactured) item, else None.

    For a manufactured item the recipe's rolled ``unit_cost`` is the SINGLE source of truth for
    cost — read at standard, never at a lingering build-lot ``cost_total``. Read ``recipe.unit_cost``
    (not the ``cost_price`` field, which ``_recompute_cost`` can pop) so it is robust and stays
    consistent with the manufacturing cost roll-up. Only a recipe with components carries a cost.
    """
    recipe = state.get("recipe") or {}
    unit_cost = recipe.get("unit_cost") if recipe.get("components") else None
    return to_float(unit_cost) if unit_cost is not None else None


def shown_cost(state: dict) -> tuple[float | None, float | None]:
    """A lot's cost as it is listed, shown and exported: (whole value, unit cost). A recipe-backed
    item is costed at its rolled standard; a unit cost exists only where the goods cost is known
    and there are units to divide by, or for an empty lot the cost its next units wait at."""
    qty = float(state.get("quantity") or 0)
    recipe_unit = recipe_standard_unit_cost(state)
    if recipe_unit is not None:
        # Never let a lingering build-lot cost_total silently override the standard.
        return (round_basis(recipe_unit * qty, refuse=False) if qty else 0.0), recipe_unit
    total = state.get("cost_total")
    if total is not None:
        return total, (round_basis(to_decimal(total) / to_decimal(qty), refuse=False) if qty and not state.get(GOODS_COST_UNKNOWN) else None)
    if state.get(GOODS_COST_UNKNOWN) or state.get("cost_price") is None:
        return None, None
    return round_basis(to_decimal(state["cost_price"]) * to_decimal(qty), refuse=False), state["cost_price"]


def exported_cost_text(state: dict, per_unit: bool = False) -> str:
    """The item file's cost cell for a lot: its whole value, or its unit cost, as shown_cost
    gives it ("" for none). The export writes it and the import reads a row against it, so a
    cell saved back as exported is no change."""
    value = shown_cost(state)[1 if per_unit else 0]
    return "" if value is None else figure_text(value)


def topped_up_cost(state: dict, added: float) -> dict:
    """The cost data of an item.quantity.adjusted adding goods worth ``added`` to a lot: its
    goods basis grows by ``added``, and its goods cost turns unknown when it held goods of
    unknown cost, or known when it held none. A lot without cost taking goods without cost
    stays without cost."""
    basis = goods_basis(state)
    if basis is None and not added:
        return {}
    out: dict = {"cost_base": round_basis(money_total([basis, added]))}
    if goods_cost_empty(state):
        if state.get(GOODS_COST_UNKNOWN):
            out[GOODS_COST_UNKNOWN] = False
    elif not goods_cost_known(state):
        out[GOODS_COST_UNKNOWN] = True
    return out


@dataclass(frozen=True)
class CostCarve:
    """A lot's cost divided between a part leaving it and what the lot keeps: goods cost
    (None when the lot has none), each landed pool ("<source_bill_id>::<kind>"), and
    whether the goods cost is known (goods_cost_known), which the part keeps."""

    part_goods: float | None
    part_landed: dict[str, float]
    rest_goods: float | None
    rest_landed: dict[str, float]
    known: bool

    @property
    def part_cost(self) -> dict:
        """The part's goods cost as the data of its cost item.pricing.set."""
        return {"price_type": "cost_total", "new_price": self.part_goods,
                **({} if self.known else {GOODS_COST_UNKNOWN: True})}


def carve_cost(state: dict, part_qty: float, currency: str, part_goods: float | None = None,
               landed_of: str | None = None, landed_part: dict[str, float] | None = None,
               named_units: tuple[Decimal, Decimal] | None = None) -> CostCarve:
    """The one division of a lot's cost when ``part_qty`` of it becomes a lot of its own (a
    split, a return to the supplier, a count). The lot keeps its quantity share of the goods
    cost (unless ``part_goods`` names the part's) and of every landed pool, each to the cent in
    ``currency`` (allocate_pro_rata), and the part takes the difference. The books carry
    every lot to the cent, so the part and the lot round back to exactly what the whole
    carried. When the whole lot divides by quantity, its whole cost is rounded once: the lot
    keeps the cent share of goods and pools together, the share an invoice costs the same
    units at, and its goods take what its rounded pools leave of that share. Goods going back to the supplier of bill ``landed_of`` take a share of that
    bill's landed pools only: another bill's pool changes only with that bill. A pool named in
    ``landed_part`` gives the part the amount named, never more than the pool holds, in place
    of its quantity share: goods a bill added to a lot carry that bill's landed cost per unit
    of its own goods, not per unit of the whole lot. ``named_units`` is (units, cost) of the lot that
    carry their own booked cost, outside the part: the part takes its quantity share of what the
    lot carries beyond them, signed, as a running share of the other units (received_share), so
    parts going back one after another sum to exactly that remainder."""
    # The units the lot keeps, subtracted exactly: 1 - 0.7 in floating point is not 0.3.
    qty, part_q = to_decimal(state.get("quantity") or 0), to_decimal(part_qty)

    def kept(amount: float) -> float:
        if qty <= 0:
            return 0.0
        rest, _part = allocate_pro_rata(amount, [qty - part_q, part_q], currency)
        if rest > to_decimal(amount):
            # A cost under a cent rounded up: the lot keeps a cent less, never more than it
            # holds, so the part takes what is left and neither side goes below zero.
            rest -= Decimal(1).scaleb(-currency_dp(currency))
        return to_stored_float(rest)

    pools = {k: to_float(v or 0) for k, v in (state.get("landed_costs") or {}).items()}
    divided = {k for k in pools if landed_of is None or k.partition("::")[0] == landed_of}
    named = landed_part or {}
    rest_landed = {k: (round_basis(to_decimal(v) - min(to_decimal(v), max(to_decimal(named[k]), Decimal(0))))
                       if k in named else kept(v))
                   if k in divided else v for k, v in pools.items()}
    part_landed = {k: round_basis(money_net(v, rest_landed[k])) for k, v in pools.items() if k in divided}
    basis, known = goods_basis(state), goods_cost_known(state)
    if basis is None:
        return CostCarve(None, part_landed, None, rest_landed, known)
    if named_units is not None:
        units, cost = named_units
        others = qty - units
        part_goods = received_share(money_net(basis, cost), 0, min(part_q, others), others,
                                    currency) if others > 0 else Decimal(0)
    if part_goods is not None:
        part = round_basis(part_goods)
        return CostCarve(part, part_landed, round_basis(money_net(basis, part)), rest_landed, known)
    rest = kept(basis)
    if landed_of is None and not named and basis > 0:
        once = round_basis(to_decimal(kept(money_total([basis, *pools.values()]))) - money_total(rest_landed.values()))
        if 0 <= once <= basis:
            rest = once
    return CostCarve(round_basis(money_net(basis, rest)), part_landed, rest, rest_landed, known)


def restated_return(raised: Decimal, lowered: Decimal, value: Decimal, done_value: Decimal, done_gain: Decimal,
                    whole: bool, currency: str) -> tuple[Decimal, Decimal]:
    """(back, loss): what goods going back to the supplier take back of the corrections to their
    lot's cost (auto_je.lot_restatements: ``raised`` booked to stock gains or retained earnings,
    ``lowered`` to stock shrinkage or retained earnings). ``value`` is the difference this return leaves between what the lot gives up and
    what the document charged; ``done_value`` and ``done_gain`` are what earlier returns of the lot
    took back. Gains come back in the share of the net correction the returns reach so far, never
    past what was raised, and what that leaves beyond ``value`` comes off shrinkage, never past
    what was lowered. A lot whose corrections cancel out gives back its gains only when it goes
    back whole. The share is booked_shares over the two corrections, shrinkage booked the other way;
    while the returns so far run against the net correction, no gains come back."""
    if not (raised or lowered):
        return Decimal(0), Decimal(0)
    if raised != lowered:
        side = 1 if raised > lowered else -1
        back = Decimal(0)
        if side * (done_value + value) >= 0:
            parts = [Booked(side * raised, 1, side * done_gain), Booked(-side * lowered, 1, side * (done_value - done_gain))]
            share = booked_shares(parts, side * value, currency)[0]
            back = share if side > 0 else -share
    else:
        back = raised - done_gain if whole else Decimal(0)
    back = min(max(back, value, Decimal(0)), max(raised - done_gain, Decimal(0)))
    loss = min(max(back - value, Decimal(0)), max(lowered - (done_gain - done_value), Decimal(0)))
    return back, loss


def cost_kept(state: dict, new_qty: float, currency: str) -> dict:
    """The cost a lot with landed pools keeps when it falls to ``new_qty`` with no part
    becoming a lot of its own (a count, a manual adjustment, a consumption), to the cent
    (carve_cost), as the ``landed_costs`` and ``cost_base`` of the event that moves it; empty
    when the lot rises, keeps its quantity, empties or has no pools. A lot that rises keeps
    its pools as they are (units found bring no freight), and an emptied lot keeps its whole
    unit cost for stock that comes back."""
    old = float(state.get("quantity") or 0)
    if not state.get("landed_costs") or old <= 0 or not 0 < float(new_qty) < old:
        return {}
    carve = carve_cost(state, to_decimal(state.get("quantity") or 0) - to_decimal(new_qty), currency)
    out: dict = {"landed_costs": carve.rest_landed}
    if carve.rest_goods is not None:
        out["cost_base"] = carve.rest_goods
    return out


def _basis_or_conflict(state: dict, label: str) -> float:
    """A lot's goods cost, 0 when it carries no cost at all. A unit cost with no
    total has no basis a correction can move, so it is refused."""
    basis = goods_basis(state)
    if basis is not None:
        return basis
    if state.get("cost_price") not in (None, ""):
        raise CostRestatementConflict(
            "inventory.err_restate_unit_cost_only",
            f"{label} has a unit cost but no total cost, so a correction cannot be carried "
            "from it automatically; correct it with a journal entry instead", lot=label)
    return 0.0


@dataclass(frozen=True)
class _Part:
    """A part split off a lot, as its split recorded it: the part's lot, the quantity the
    lot held just before the part left it, and the part's quantity."""
    lot: str
    held: float
    qty: float


@dataclass(frozen=True)
class _Shortage:
    """Units a lot lost to a stock count or a manual decrease that still stands: the
    movement (the count's list, or the decrease's ledger entry id), its kind ("audit" or
    "manual"), the identifier a user knows it by, and the quantity it took."""
    kind: str
    ref: str
    label: str
    qty: float


@dataclass(frozen=True)
class _Lineage:
    """What survives of a lot's history (_lineage): the parts split off it, in order; the
    shortages it was counted or adjusted down by, in the order they happened; the first surviving movement
    no correction can be traced through exactly, as the identifier a user knows it by
    (None when there is none); and whether a lot a split made had its goods cost set on
    its own since."""
    parts: tuple[_Part, ...] = ()
    blocked: str | None = None
    edited: bool = False
    shortages: tuple[_Shortage, ...] = ()

    @property
    def moved(self) -> bool:
        """Whether stock left the lot in a movement that still stands."""
        return bool(self.parts) or bool(self.shortages) or self.blocked is not None


async def _split_origins(session: AsyncSession, company_id, parent_id: str, child_ids: set[str]) -> dict:
    """For each part a split of ``parent_id`` names, what the part's own record says of its
    origin: the parent its creation names, its item.split_from events (event id -> parent
    and quantity) and the goods cost the split gave it. Read in one query, scoped to the
    company and to item records."""
    origins: dict[str, SimpleNamespace] = {}
    if not child_ids:
        return origins
    for event_id, child, event_type, data, metadata in (await session.execute(
        select(LedgerEntry.id, LedgerEntry.entity_id, LedgerEntry.event_type, LedgerEntry.data,
               LedgerEntry.metadata_)
        .where(LedgerEntry.company_id == company_id, LedgerEntry.entity_type == "item",
               LedgerEntry.entity_id.in_(child_ids),
               LedgerEntry.event_type.in_(("item.created", "item.split_from", "item.pricing.set")))
        .order_by(LedgerEntry.id)
    )).all():
        data, metadata = data or {}, metadata or {}
        origin = origins.setdefault(child, SimpleNamespace(parent=None, label=child, split_from={}, goods=None))
        if event_type == "item.created" and origin.parent is None:
            origin.parent, origin.label = metadata.get("parent_id"), lot_label(data, child)
        elif event_type == "item.split_from":
            origin.split_from[event_id] = (data.get("parent_id"), data.get("qty"))
        elif (metadata.get("reason") == "from_split" and data.get("price_type") == "cost_total"
              and origin.goods is None):
            origin.goods = data.get("new_price")
    return origins


def _split_parts(entity_id: str, held_state: dict, new_qty, data: dict, origins: dict,
                 currency: str) -> list[_Part] | str:
    """The parts one item.split of ``entity_id`` made, each checked against the part's own
    record: named by the split's child ids, created from this lot, its item.split_from
    (the split's origin_event_id) naming this lot and the part's quantity, the quantities
    chaining from what the lot held (``held_state``, before the split's own reduction to
    ``new_qty``) down to that reduction, and the part's goods cost the division by
    quantity carve_cost makes. Anything else is the label of the part (or lot) whose
    record contradicts the split."""
    detail = data.get("children_detail") or []
    if not detail or [d.get("child_id") for d in detail] != list(data.get("child_ids") or []):
        return lot_label(held_state, entity_id)
    held = float(held_state.get("quantity") or 0)
    running = {"quantity": held, "cost_base": goods_basis(held_state),
               "landed_costs": dict(held_state.get("landed_costs") or {})}
    parts: list[_Part] = []
    for d in detail:
        origin = origins.get(d.get("child_id"))
        if origin is None:
            return lot_label(held_state, entity_id)
        try:
            before, after = float(d["qty_before"]), float(d["qty_after"])
            parent, qty = origin.split_from.get(d.get("origin_event_id"), (None, None))
            qty_ok = qty is not None and abs(float(qty) - (before - after)) < 1e-9
        except (KeyError, TypeError, ValueError):
            return origin.label
        if (origin.parent != entity_id or parent != entity_id or not qty_ok
                or abs(before - held) > 1e-9 or not 0 <= after < before):
            return origin.label
        carve = carve_cost(running, before - after, currency)
        if carve.part_goods is not None and (
                origin.goods is None or abs(money_net(origin.goods, carve.part_goods)) > Decimal("1e-9")):
            return origin.label
        parts.append(_Part(d["child_id"], before, before - after))
        held = after
        running = {"quantity": held, "cost_base": carve.rest_goods, "landed_costs": carve.rest_landed}
    try:
        reconciles = abs(held - float(new_qty)) < 1e-9
    except (TypeError, ValueError):
        reconciles = False
    return parts if reconciles else lot_label(held_state, entity_id)


async def _lineage(session: AsyncSession, company_id, entity_id: str, currency: str) -> _Lineage:
    """The one reading of a lot's history that cost corrections share: its eligibility
    (_cost_is_traceable) and the planning of their consequences (_restatement).

    Replays the lot's events in order and judges each by its effect, failing closed:
    - a split whose every part reconciles with the part's own record (_split_parts) is a
      part the correction can follow; its reduction of the lot is the split's, never a
      shortage of its own;
    - an audit that was later undone left nothing behind, so it and its undo cancel out;
    - a count that still stands below what the lot held, or a decrease typed by hand, is
      a shortage the correction follows to where its value went;
    - a transform, a consumption, a return to the supplier, a split that does not
      reconcile, and any other reduction of the lot's quantity block the correction;
    - stock added after the lot had held some mixes acquisitions, which blocks once
      anything has also left the lot;
    - a goods cost set while a movement stands, other than one carried into the lot or a
      correction of its whole history, means the lot's units no longer share one cost.
    History that cannot be replayed blocks too."""
    from celerp_inventory.projections import apply_item_event

    rows = (await session.execute(
        select(LedgerEntry.id, LedgerEntry.event_type, LedgerEntry.data, LedgerEntry.metadata_)
        .where(LedgerEntry.company_id == company_id, LedgerEntry.entity_type == "item",
               LedgerEntry.entity_id == entity_id)
        .order_by(LedgerEntry.id)
    )).all()
    origins = await _split_origins(session, company_id, entity_id, {
        child for _, event_type, data, _ in rows if event_type == "item.split"
        for child in (data or {}).get("child_ids") or []})
    state: dict = {}
    parts: list[_Part] = []
    blocked: str | None = None
    edited = split_born = held_any = False
    grown: str | None = None
    # Standing counts and manual decreases, in the order they happened: (kind, list or
    # ledger entry id) -> the shortage it left (None: a count that took nothing).
    standing: dict[tuple[str, str], _Shortage | None] = {}
    splitting: tuple[dict, object] | None = None  # the lot before a split's own reduction, and its new quantity
    for entry_id, event_type, data, metadata in rows:
        data, metadata = data or {}, metadata or {}
        before = state
        try:
            state = apply_item_event(state, event_type, data)
            qty_before, qty_after = float(before.get("quantity") or 0), float(state.get("quantity") or 0)
        except (KeyError, TypeError, ValueError):
            return _Lineage(tuple(parts), blocked or lot_label(before, entity_id), edited)
        label = lot_label(state, entity_id)
        list_id = data.get("source_list_id")
        if event_type == "item.split_from":
            split_born = True
        elif event_type == "item.split":
            made = (_split_parts(entity_id, splitting[0], splitting[1], data, origins, currency)
                    if splitting is not None else label)
            if isinstance(made, str):
                blocked = blocked or made
            else:
                parts.extend(made)
            splitting = None
        elif event_type == "item.quantity.adjusted" and metadata.get("reason") == "split_parent":
            if splitting is not None:
                blocked = blocked or label
            splitting = (before, data.get("new_qty"))
        elif (event_type == "item.quantity.adjusted" and data.get("reason") == "audit_undo"
              and ("audit", list_id) in standing):
            del standing[("audit", list_id)]
        elif event_type == "item.quantity.adjusted" and data.get("reason") == "audit" and list_id:
            standing.pop(("audit", list_id), None)
            standing[("audit", list_id)] = (_Shortage("audit", list_id, str(data.get("doc_number") or list_id),
                                                      qty_before - qty_after) if qty_after < qty_before else None)
        elif (event_type == "item.quantity.adjusted" and qty_after < qty_before and not metadata
              and not data.get("reason")):
            standing[("manual", str(entry_id))] = _Shortage("manual", str(entry_id), label, qty_before - qty_after)
        elif event_type in UNTRACEABLE_COST_EVENTS or qty_after < qty_before:
            blocked = blocked or label
        elif qty_after > qty_before and held_any:
            grown = grown or label
        held_any = held_any or qty_after > 0
        moved = bool(parts) or blocked is not None or any(standing.values())
        if (event_type not in ("item.created", "item.snapshot", "item.quantity.adjusted", "item.consumed")
                and writes_goods_cost(event_type, data)
                and not (metadata.get("restated_from") or metadata.get("reason") in ("from_split", "from_merge"))):
            edited = edited or split_born
            if moved and metadata.get("cost_scope") != "retrospective":
                blocked = blocked or label
    if splitting is not None:
        blocked = blocked or lot_label(state, entity_id)
    shortages = tuple(s for s in standing.values() if s is not None)
    if grown and (parts or shortages or blocked):
        blocked = blocked or grown
    return _Lineage(tuple(parts), blocked, edited, shortages)


async def _cost_is_traceable(session: AsyncSession, company_id, entity_id: str) -> bool:
    """Whether all of the lot's cost is still on the lot (or went into a merge or sale):
    no movement of stock out of it still stands (_lineage)."""
    from celerp.services.auto_je import company_currency

    lineage = await _lineage(session, company_id, entity_id, await company_currency(session, company_id))
    return not lineage.moved


async def _merge_parts(session: AsyncSession, company_id, entity_id: str) -> list[str] | None:
    """The lots a merge result was made from, while its cost is still the merge's own; else None."""
    return (await _merge_parts_of(session, company_id, [entity_id])).get(entity_id)


async def _merge_parts_of(session: AsyncSession, company_id, entity_ids: list[str] | Select) -> dict[str, list[str]]:
    """The lots each of ``entity_ids`` (a list, or a query selecting them) was made from by a
    merge, for those whose cost is still the merge's own (no cost was set on it since), read
    in one query. A correction
    carried into it from a part (restated_from) and a merge's own cost write (reason
    from_merge) are the merge's."""
    history: dict[str, list] = {}
    for entity_id, event_type, data, metadata in (await session.execute(
        select(LedgerEntry.entity_id, LedgerEntry.event_type, LedgerEntry.data, LedgerEntry.metadata_)
        .where(LedgerEntry.company_id == company_id, LedgerEntry.entity_id.in_(entity_ids))
        .order_by(LedgerEntry.entity_id, LedgerEntry.id)
    )).all():
        history.setdefault(entity_id, []).append((event_type, data or {}, metadata or {}))
    out: dict[str, list[str]] = {}
    for entity_id, rows in history.items():
        if rows[0][0] != "item.created" or any(
                writes_goods_cost(event_type, data) for event_type, data, metadata in rows[1:]
                if not (metadata.get("restated_from") or metadata.get("reason") == "from_merge")):
            continue
        parts = rows[0][2].get("merged_from")
        if isinstance(parts, list) and parts:
            out[entity_id] = list(parts)
    return out


def _landed_only(state: dict) -> bool:
    """A lot holding units whose whole value is landed cost: no goods value under its freight."""
    return (float(state.get("quantity") or 0) != 0
            and any(to_float(v or 0) for v in (state.get("landed_costs") or {}).values())
            and goods_cost_empty({**state, "quantity": 0}))


COST_REVIEW_FILTER = "cost_review"
"""The item list's filter value for the lots cost_review_ids returns."""


async def cost_review_ids(session: AsyncSession, company_id) -> set[str]:
    """The company's lots whose goods cost an owner should check: those whose goods cost
    is unknown, those holding units whose value is landed cost only (a goods cost cleared
    while the lot carried freight), and merge results whose cost is still the merge's own
    although a lot they were made from had no goods cost. Lots costed before goods costs
    could be unknown keep their value; this lists them instead of revaluing them. Backs the
    item list's ``filter=cost_review``.

    Selected by company in SQL, never by a list of ids, so the statements and their
    parameters stay the same whatever the number of lots."""
    states = {eid: state or {} for eid, state in (await session.execute(
        select(Projection.entity_id, Projection.state).where(
            Projection.company_id == company_id, Projection.entity_type == "item",
        ))).all()}
    review = {eid for eid, state in states.items() if not goods_cost_known(state) or _landed_only(state)}
    merged = select(LedgerEntry.entity_id).where(
        LedgerEntry.company_id == company_id, LedgerEntry.event_type == "item.created",
        LedgerEntry.metadata_["merged_from"].is_not(None),
    )
    parts_of = await _merge_parts_of(session, company_id, merged)
    review.update(eid for eid, parts in parts_of.items() if eid in states and any(
        p in states and not goods_cost_known(states[p]) and not goods_cost_empty(states[p]) for p in parts))
    return review


@dataclass
class _Sale:
    """Where a sold lot's cost went: the invoice whose cost of goods sold carries it,
    and its line when the invoice keeps a per-line allocation; no invoice when the lot
    was marked sold by hand."""
    doc_id: str | None = None
    cycle: str | None = None
    line: int | None = None
    doc_number: str = ""
    allocated: bool = False                  # carried by the invoice's finalize allocation


async def _return_after(session: AsyncSession, company_id, sku: str, after_id: int) -> str | None:
    """The number of the first credit note still holding returned stock of this SKU received
    after ledger entry after_id, or None: the note a refusal names once returned_from shows
    units of the lot back."""
    if not sku:
        return None
    rows = (await session.execute(
        select(LedgerEntry.entity_id).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.event_type == "doc.return_received",
            LedgerEntry.id > after_id,
        ).order_by(LedgerEntry.id)
    )).scalars().all()
    for cn_id in dict.fromkeys(rows):
        cn = await session.get(Projection, {"company_id": company_id, "entity_id": cn_id})
        cn_state = (cn.state or {}) if cn is not None else {}
        if any(str(r.get("sku") or "") == sku for r in cn_state.get("return_received_items") or []):
            return cn_state.get("doc_number") or cn_state.get("ref_id") or cn_id
    return None


async def cost_can_be_restated(session: AsyncSession, company_id, entity_id: str, state: dict) -> bool:
    """Whether a later change to the lot's cost can still be carried (restate_item_cost): all
    of its cost is on it or went whole into a merge or a sale, it was not written off, and a
    sale is one whose cost of goods sold the change can adjust (_sale_of_lot)."""
    status = str(state.get("status") or "").lower()
    if status == "disposed" or not await _cost_is_traceable(session, company_id, entity_id):
        return False
    if status == "sold":
        try:
            await _sale_of_lot(session, company_id, entity_id, state)
        except CostRestatementConflict:
            return False
    return True

async def _sale_of_lot(session: AsyncSession, company_id, entity_id: str, state: dict) -> _Sale:
    """How a sold lot's cost reached cost of goods sold, or CostRestatementConflict.

    A lot fulfilled on one line of an invoice that keeps its allocation is adjusted on
    that line. A lot fulfilled on an invoice issued before invoices kept allocations is
    adjusted by the change in its cost of sale, provided that invoice's cost of goods
    sold is posted or the one-time posting has passed it by. A lot an invoice sold
    without fulfilling it (a converted memo) is adjusted through that invoice's
    allocation when it covers the whole lot. A lot marked sold by hand has no sale
    entry, so nothing is adjusted."""
    from celerp.services import auto_je
    from celerp.services.cogs_backfill import legacy_cogs_refusal

    label = lot_label(state, entity_id)
    sale = (await session.execute(
        select(LedgerEntry).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.entity_id == entity_id,
            LedgerEntry.event_type.in_(("item.fulfilled", "item.status.set")),
        ).order_by(LedgerEntry.id.desc()).limit(1)
    )).scalars().first()
    data = (sale.data or {}) if sale is not None else {}
    doc_id = data.get("source_doc_id")
    back = (await returned_from(session, company_id, [entity_id])).get(entity_id)
    returned = back and back[0] > 0 and (
        await _return_after(session, company_id, str(state.get("sku") or ""), sale.id if sale is not None else 0)
        or str(state.get("sku") or ""))
    if returned:
        raise CostRestatementConflict(
            "inventory.err_restate_returned",
            f"{label} is sold, and {state.get('sku')} was later returned on {returned}, so a correction "
            "cannot be carried into the returned stock automatically; correct it with a journal entry instead",
            lot=label, sku=str(state.get("sku") or ""), doc=returned)
    if sale is not None and sale.event_type == "item.status.set" and not doc_id and not state.get("status_doc_id"):
        return _Sale()
    cannot = CostRestatementConflict(
        "inventory.err_restate_sale_untraced",
        f"{label} is sold, but its sale cannot be traced to one invoice line, so its cost "
        "of goods sold cannot be adjusted automatically; correct it with a journal entry instead", lot=label)
    if not doc_id or state.get("status_doc_id") != doc_id:
        raise cannot
    doc = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
    doc_state = (doc.state or {}) if doc is not None else {}
    doc_number = data.get("doc_number") or doc_state.get("doc_number") or doc_state.get("ref_id") or doc_id
    if sale.event_type == "item.status.set":
        if doc_state.get("doc_type") != "invoice" or await auto_je.recognized_cogs(session, company_id, doc_id) is None:
            raise cannot
        return _Sale(doc_id=doc_id, doc_number=doc_number, allocated=True)
    line_index = (sale.metadata_ or {}).get("line_index")
    if data.get("doc_type") != "invoice" or not isinstance(line_index, int) or isinstance(line_index, bool):
        raise cannot
    recognized = await auto_je.recognized_cogs(session, company_id, doc_id)
    if recognized is not None:
        return _Sale(doc_id=doc_id, cycle=recognized.cycle, line=line_index, doc_number=doc_number)
    reason = await legacy_cogs_refusal(session, company_id, doc_id, doc_state, lot=label, doc=doc_number)
    if reason:
        raise CostRestatementConflict.of(reason)
    return _Sale(doc_id=doc_id, doc_number=doc_number)


@dataclass(frozen=True)
class _ShortageMove:
    """A standing shortage's share of a correction (_Shortage kind and ref) and where it
    goes: the lot's inventory account it is booked onto first (origin), then moved off on
    the shortage's own entry's inventory line to that entry's shrinkage line, each a copy
    of the original line without its amounts. Lines are None when nothing was booked for
    the shortage: Accounting off, or a lot whose stock is not on the books (consigned in).
    ``count_lines``: for the count the lot's latest shortage came from, its lines with the
    lot's own carrying the corrected cost, so Undo adjustment puts back the corrected
    cost (None: the count is left as it is)."""
    kind: str
    ref: str
    origin: str | None
    delta: Decimal
    destination: dict | None
    inventory: dict | None
    count_lines: list[dict] | None = None


async def _shortage_moves(session: AsyncSession, company_id, entity_id: str, state: dict, holds: bool,
                          shortages: tuple[_Shortage, ...], shares: list[Decimal]) -> list[_ShortageMove]:
    """Each of a lot's standing shortages with its share of a correction and the lines of
    the entry that booked it: a manual decrease's own value change, or the count's posted
    adjustment. With Accounting on, a shortage of stock on the books whose entry or lines
    cannot be found is refused (_history_refusal), never guessed. ``holds``: whether the
    lot holds stock on the books."""
    from celerp.services.account_roles import split_party_key
    from celerp.services.ledger_sources import record_entry_ids

    booked = holds and SCHEMA_KEY in await current_settings(session, company_id)
    origin = lot_account(state) if booked and shortages else None
    moves = []
    for shortage, share in zip(shortages, shares):
        destination = inventory = None
        if booked and share:
            je_ids = ([f"je:auto:{entity_id}:value-changed:{shortage.ref}"] if shortage.kind == "manual"
                      else await record_entry_ids(session, company_id, shortage.ref, trigger="audit.adjusted"))
            rows = (await session.execute(select(Projection).where(
                Projection.company_id == company_id, Projection.entity_id.in_(je_ids)))).scalars().all()
            entries = [e for row in rows if (row.state or {}).get("status") == "posted"
                       for e in row.state.get("entries") or []]
            code = split_party_key(origin)[0]
            debits = [e for e in entries if to_decimal(e.get("debit")) > 0
                      and AccountRole.STOCK_SHRINKAGE.value in (e.get("account_roles") or [])]
            credits = [e for e in entries if to_decimal(e.get("credit")) > 0 and e.get("account") == code]
            if not debits or not credits:
                raise _history_refusal(lot_label(state, entity_id), shortage.label, holds)
            destination, inventory = ({k: v for k, v in line.items() if k not in SIDES}
                                      for line in (debits[0], credits[0]))
        moves.append(_ShortageMove(shortage.kind, shortage.ref, origin, share, destination, inventory))
    return moves


@dataclass
class _Restatement:
    label: str
    successors: list[tuple[str, dict]]       # (entity_id, its item.cost_adjusted data)
    repriced: dict[str, list[dict]]          # lot id -> per-invoice-line COGS changes
    lots: list[str]                          # the item and every lot its cost reached (parts, merge results)
    docs: list[str]                          # the invoices it adjusts
    resold: dict[str, dict[str, Decimal]]    # invoice without allocations -> COGS change per inventory account
    unposted: list[str]                      # lots sold by hand, whose cost no entry carries
    sold: list[tuple[str, str, float]]       # (lot id, inventory account, change in its cost of sale)
    writeoffs: list[tuple[str, str, str, str, float]]  # (lot, list, destination, origin, delta)
    shortages: list[_ShortageMove]           # the lot's standing shortages and their share of the change
    lists: list[str]                        # write-off and count lists the correction reads
    changed: list[dict]                      # {label, before, after}: each lot whose value moves


async def _restatement(session: AsyncSession, company_id, entity_id: str, event_type: str, data: dict,
                       locked: dict[str, Projection], scope: str | None = None) -> _Restatement:
    """Work out a goods-cost change and its consequences without writing anything.

    Reads each lot from locked when it is there, else as currently committed. ``scope`` is
    the one restate_item_cost was given (CostScope). Raises CostRestatementConflict when
    the change cannot be carried."""
    from celerp.services import auto_je
    from celerp_inventory.projections import apply_item_event

    async def _read(eid: str) -> Projection | None:
        if eid in locked:
            return locked[eid]
        return (await session.execute(
            select(Projection).where(Projection.company_id == company_id, Projection.entity_id == eid)
            .execution_options(populate_existing=True)
        )).scalars().first()

    root = await _read(entity_id)
    if root is None or root.entity_type != "item":
        raise CostRestatementConflict("inventory.err_item_not_found")
    old = root.state or {}
    new = apply_item_event(old, event_type, data)
    old_basis, new_basis = goods_basis(old), goods_basis(new)
    label = lot_label(old, entity_id)
    status = str(old.get("status") or "").lower()
    cost_changed = old_basis != new_basis
    # The written values too, not only the basis: a unit cost on a lot with no stock
    # leaves no basis at all.
    cost_refusal = negative_cost_error(label, *event_goods_costs(event_type, data), new_basis)
    if cost_refusal:
        raise CostRestatementConflict.of(cost_refusal)
    currency = await auto_je.company_currency(session, company_id)
    lineage = await _lineage(session, company_id, entity_id, currency)
    root_qty = float(old.get("quantity") or 0)
    holds = held_value(root) is not None and root_qty > 0
    if scope == "remaining":
        # Revaluing what the lot holds leaves its history as it is, so only a lot holding
        # stock on the books has a value to set.
        if not holds:
            raise CostRestatementConflict(
                "inventory.err_revalue_not_held",
                f"{label} holds no stock on the books, so there is no remaining stock to revalue", lot=label)
    elif scope is None:
        if cost_changed and lineage.moved:
            raise CostRestatementConflict(
                "inventory.err_restate_cost_used",
                f"{label}'s cost was already split, transformed, or used, so the correction "
                "cannot be carried automatically", lot=label)
    elif cost_changed and (lineage.blocked is not None or (lineage.shortages and root_qty <= 0)):
        # Shortages take the change per unit the lot still holds, so a lot counted or
        # adjusted down to nothing has no unit to take it from.
        raise _history_refusal(label, lineage.blocked or lineage.shortages[0].label, holds)

    successors: list[tuple[str, dict]] = []
    restated: list[tuple[str, dict, dict]] = [(entity_id, old, new)]   # (entity_id, before, after)
    shortages: list[_ShortageMove] = []
    lists: list[str] = []
    lots = [entity_id]
    # A merge result's known-ness follows its parts' (P3), so a part whose goods cost turns
    # known or unknown at the same value is walked like a value change, with no delta.
    if scope != "remaining" and (cost_changed or goods_cost_known(old) != goods_cost_known(new)) and (
            status == "merged" or lineage.parts or lineage.shortages):
        # A sold or written-off lot with nothing split off it carries its change through its
        # own sale or write-off below. A lot that left with no cost left at cost 0, so
        # adding or clearing a cost moves everything downstream by the whole amount.
        delta = round_basis(money_net(new_basis, _basis_or_conflict(old, label)))
        if status == "merged" and new_basis is None:
            raise CostRestatementConflict(
                "inventory.err_restate_merged_part",
                f"{label} was merged, and a merge result's cost is the sum of its parts, so clearing "
                "the cost of one part cannot be carried automatically; correct the merge result's cost instead",
                lot=label)
        if status == "merged" and not old.get("merged_into"):
            raise _lineage_missing(label)
        if (lineage.parts or lineage.shortages) and delta and (
                root_qty <= 0 or old_basis is None or new_basis is None or not goods_cost_known(old)):
            # Parts and shortages take the change per unit the lot holds, which needs a
            # known cost on held units.
            first = await _read(lineage.parts[0].lot) if lineage.parts else None
            raise _history_refusal(label, lot_label(first.state or {}, first.entity_id) if first is not None
                                   else lineage.shortages[0].label if lineage.shortages else label, holds)

        def _onward(state: dict, lin: _Lineage | None) -> list[str]:
            merged = str(state.get("status") or "").lower() == "merged" and state.get("merged_into")
            return [p.lot for p in (lin.parts if lin else ())] + ([merged] if merged else [])

        # Every lot the cost reached, read once: the parts split off a lot and the result
        # it was merged into, generation after generation.
        rows: dict[str, Projection | None] = {}
        lineages: dict[str, _Lineage] = {}
        onward: dict[str, list[str]] = {entity_id: _onward(old, lineage)}
        pending = list(onward[entity_id])
        while pending:
            eid = pending.pop()
            if eid in onward:
                continue
            rows[eid] = row = await _read(eid)
            if row is None or row.entity_type != "item":
                onward[eid] = []
                continue
            lineages[eid] = await _lineage(session, company_id, eid, currency)
            onward[eid] = _onward(row.state or {}, lineages[eid])
            pending.extend(onward[eid])
        # Each lot is planned after every lot whose cost flows into it, so lots that
        # converge on one merge result change it once.
        waiting = {eid: 0 for eid in onward}
        for eid, outs in onward.items():
            for out in outs:
                if out == entity_id:
                    raise CostRestatementConflict(
                        "inventory.err_restate_lineage_loop",
                        f"{label}: the merge lineage loops back on itself at {out}", lot=label, item=out)
                waiting[out] += 1
        order, ready = [], [entity_id]
        while ready:
            eid = ready.pop(0)
            order.append(eid)
            for out in onward[eid]:
                waiting[out] -= 1
                if not waiting[out]:
                    ready.append(out)
        if len(order) != len(onward):
            stuck = next(eid for eid in onward if eid not in order)
            raise CostRestatementConflict(
                "inventory.err_restate_lineage_loop",
                f"{label}: the merge lineage loops back on itself at {stuck}", lot=label, item=stuck)
        lots += [eid for eid in order[1:] if rows[eid] is not None]

        # The parts split off the lot and the units counted or adjusted out of it take the
        # change per unit it holds, rounded once over all of them (allocate_pro_rata); the
        # lot itself keeps the cost typed.
        inflow: dict[str, float] = {}
        if (lineage.parts or lineage.shortages) and delta:
            qtys = [to_decimal(p.qty) for p in (*lineage.parts, *lineage.shortages)]
            total = round_money(to_decimal(delta) / to_decimal(root_qty) * sum(qtys, Decimal(0)), currency)
            shares = allocate_pro_rata(total, qtys, currency)
            for part, share in zip(lineage.parts, shares):
                inflow[part.lot] = round_basis(money_total([inflow.get(part.lot), share]))
            shortages = await _shortage_moves(session, company_id, entity_id, old, holds, lineage.shortages,
                                              shares[len(lineage.parts):])
            lists += [s.ref for s in shortages if s.kind == "audit"]
            last = shortages[-1] if shortages else None
            row = await _read(last.ref) if last is not None and last.kind == "audit" else None
            lines = [dict(line) for line in ((row.state or {}).get("line_items") or [])] if row is not None else []
            counted = [line for line in lines if line.get("item_id") == entity_id and line.get("adjusted")]
            if len(counted) == 1 and isinstance((counted[0].get("prior_cost") or {}).get("cost_base"), (int, float)):
                # Undo adjustment puts the lot back as it was before the count, which now
                # includes this correction: the change on what it holds and on what the
                # count took out.
                line = counted[0]
                line["prior_cost"] = {**line["prior_cost"], "cost_base": round_basis(
                    money_total([line["prior_cost"]["cost_base"], delta, last.delta]))}
                line["adjustment_unit_cost"] = round_basis(auto_je.lot_unit_cost(new), refuse=False)
                shortages[-1] = replace(last, count_lines=lines)
        if status == "merged":
            inflow[old["merged_into"]] = round_basis(money_total([inflow.get(old["merged_into"]), delta]))
        planned: dict[str, dict] = {entity_id: new}
        via = {out: label for out in onward[entity_id]}
        for eid in order[1:]:
            if eid not in via:
                continue  # nothing that changed reaches it
            row, d = rows[eid], round_basis(inflow.get(eid, 0.0))
            if row is None or row.entity_type != "item":
                raise CostRestatementConflict(
                    "inventory.err_restate_lineage_broken",
                    f"{via[eid]} was merged into {eid}, which is not an item; the merge lineage is broken",
                    lot=via[eid], item=eid)
            state, lin = row.state or {}, lineages[eid]
            current = lot_label(state, eid)
            eligible = (await cost_can_be_restated(session, company_id, eid, state) if scope is None
                        else lin.blocked is None and not lin.edited and not lin.shortages)
            if not eligible:
                if not d:
                    continue  # no value to carry; past an untraceable lot its goods cost stays as it is
                if scope is None:
                    raise CostRestatementConflict(
                        "inventory.err_restate_successor_used",
                        f"{label}'s cost went into {current}, which was later split, transformed, used, or "
                        "written off, so the correction cannot be carried through it automatically",
                        lot=label, successor=current)
                raise _history_refusal(label, lin.blocked or current, holds)
            # A lot's own splits divide what reaches it as they divided its cost (carve_cost).
            running = d
            for part in lin.parts:
                share = carve_cost({"quantity": part.held, "cost_base": running}, part.qty, currency).part_goods or 0.0
                inflow[part.lot] = round_basis(money_total([inflow.get(part.lot), share]))
                running = round_basis(money_net(running, share))
            basis = _basis_or_conflict(state, current)
            if money_total([basis, running]) < 0:
                raise CostRestatementConflict(
                    "inventory.err_restate_successor_negative",
                    f"{label}'s cost went into {current}, whose cost cannot absorb a change of {running:g}",
                    lot=label, successor=current, change=f"{running:g}")
            # While a merge result's cost is still the merge's own, its goods cost is known
            # when every part that holds units or goods value is known; once a cost was set
            # on it, its own stands.
            adjusted: dict = {"cost_total": round_basis(money_total([basis, running]))}
            parts = await _merge_parts(session, company_id, eid)
            if parts is not None:
                known = True
                for part in parts:
                    if part in planned:
                        st = planned[part]
                    else:
                        part_row = await _read(part)
                        st = (part_row.state or {}) if part_row is not None else None
                    known = known and st is not None and (goods_cost_empty(st) or goods_cost_known(st))
                adjusted[GOODS_COST_UNKNOWN] = not known
            if not d and (parts is None or adjusted[GOODS_COST_UNKNOWN] == (not goods_cost_known(state))):
                continue  # neither its value nor its known-ness moves, so nothing further down does
            planned[eid] = apply_item_event(state, "item.cost_adjusted", adjusted)
            successors.append((eid, adjusted))
            restated.append((eid, state, planned[eid]))
            if str(state.get("status") or "").lower() == "merged":
                if not state.get("merged_into"):
                    raise _lineage_missing(current)
                inflow[state["merged_into"]] = round_basis(money_total([inflow.get(state["merged_into"]), running]))
            for out in onward[eid]:
                via.setdefault(out, current)

    # What each invoice recognizes for these lots changes with their cost: the invoice
    # that shipped a sold lot by the change in its cost of sale, and every invoice that
    # allocated a lot to a line it has not shipped by the allocated quantity times the
    # change in its unit cost. Two invoices can both allocate one lot before either
    # ships it, so a sold lot can still be allocated on another invoice.
    repriced: dict[str, list[dict]] = {}
    resold: dict[str, dict[str, Decimal]] = {}
    unposted: list[str] = []
    sold: list[tuple[str, str, float]] = []
    writeoffs: list[tuple[str, str, str, str, float]] = []
    if cost_changed:
        currency = await auto_je.company_currency(session, company_id)
        for lot_id, before, after in restated:
            lot_status = str(before.get("status") or "").lower()
            if lot_status in ("merged", "memo_out"):
                continue
            records: list[dict] = []
            sale = _Sale()
            # Each lot is on the books to the cent, so its change is the change in its cent.
            change = (auto_je.round_money(auto_je.lot_cost_of_sale(after), currency)
                      - auto_je.round_money(auto_je.lot_cost_of_sale(before), currency))
            if lot_status == "disposed":
                # Only a still-closed write-off of this exact lot has a known
                # destination account and can be reversed by Undo write-off.
                list_id = before.get("status_doc_id")
                row = await _read(list_id) if isinstance(list_id, str) and list_id else None
                ls = (row.state or {}) if row is not None and row.entity_type == "list" else {}
                matches = [line for line in ls.get("line_items") or []
                           if line.get("adjusted") and line.get("disposed_entity_id") == lot_id]
                if (ls.get("list_type") != "writeoff" or ls.get("status") != "closed"
                        or ls.get("result") != "written_off" or len(matches) != 1
                        or not isinstance(matches[0].get("account"), str)
                        or not matches[0]["account"]):
                    raise CostRestatementConflict("inventory.err_cost_disposed_no_writeoff",
                                                  label=lot_label(before, lot_id))
                origin = lot_account(before)
                writeoffs.append((lot_id, list_id, matches[0]["account"], origin, change))
                lists.append(list_id)
            if lot_status == "sold":
                sale = await _sale_of_lot(session, company_id, lot_id, before)
                if sale.line is not None:
                    records.append({"doc_id": sale.doc_id, "cycle": sale.cycle, "line": sale.line,
                                    "amount": str(change)})
                elif sale.doc_id is None:
                    unposted.append(lot_label(before, lot_id))
                elif not sale.allocated and change:
                    by_account, account = resold.setdefault(sale.doc_id, {}), await sold_lot_key(
                        session, company_id, lot_id, before)
                    by_account[account] = money_total((by_account.get(account, Decimal(0)), change))
                # A consigned lot was never on the books: its cost is what is owed to the
                # consignor, so the true-up alone moves cost of sales against that payable.
                if sale.doc_id is not None and change and not is_consigned(before):
                    sold.append((lot_id, sold_lot_account(before), change))
            unit_delta = auto_je.lot_unit_cost(after) - auto_je.lot_unit_cost(before)
            allocations = await auto_je.allocations_naming_lot(session, company_id, lot_id)
            if sale.allocated:
                covered = sum(qty for (doc_id, _, _), qty in allocations.items() if doc_id == sale.doc_id)
                if abs(covered - float(before.get("quantity") or 0)) > 1e-9:
                    raise CostRestatementConflict(
                        "inventory.err_restate_lot_partly_priced",
                        f"{lot_label(before, lot_id)} was sold on {sale.doc_number}, but that invoice does "
                        "not price the whole lot, so its cost of goods sold cannot be adjusted "
                        "automatically; correct it with a journal entry instead",
                        lot=lot_label(before, lot_id), doc=sale.doc_number)
            for (doc_id, cycle, line_index), qty in sorted(allocations.items()):
                if sale.line is None or doc_id != sale.doc_id:
                    records.append({"doc_id": doc_id, "cycle": cycle, "line": line_index,
                                    "amount": str(to_decimal(qty) * unit_delta)})
            # A change is recorded exactly, as its decimal text: the reader (auto_je) sums
            # them with to_decimal and rounds once for the invoice.
            records = [r for r in records if to_decimal(r["amount"])]
            if records:
                repriced[lot_id] = records
    return _Restatement(
        label=label, successors=successors, repriced=repriced,
        lots=lots,
        docs=sorted({r["doc_id"] for records in repriced.values() for r in records} | set(resold)),
        resold=resold, unposted=unposted, sold=sold,
        writeoffs=writeoffs, shortages=shortages, lists=sorted(set(lists)),
        changed=[{"label": lot_label(before, lot_id), "before": before.get("cost_total"),
                  "after": after.get("cost_total")}
                 for lot_id, before, after in restated if before.get("cost_total") != after.get("cost_total")],
    )


def final_cost_event(event_type: str, data: dict, state: dict) -> dict:
    """The goods-cost event as it is written to a lot in ``state``. Clearing the goods cost
    of a lot that keeps freight leaves value the books carry: its goods part is unknown,
    not a known 0. Every restatement reads this one event, from its plan to what it writes."""
    if clears_goods_cost(event_type, data) and state.get("landed_costs"):
        return {**data, GOODS_COST_UNKNOWN: True}
    return data


# How far a correction typed in the cost editor reaches: "retrospective" carries it
# through the lot's history, "remaining" revalues only the stock the lot holds. Every
# other writer passes no scope: its change is carried only while all of the lot's cost
# is still traceable, as it always was.
CostScope = Literal["retrospective", "remaining"]


def cost_request_digest(entity_id: str, event_type: str, request: dict) -> str:
    """The identity of a cost change as it was asked for, bound to its idempotency key in
    the event's metadata, so a key already used is never answered for a different change."""
    return request_fingerprint([entity_id, event_type, request])


async def restate_item_cost(
    session: AsyncSession,
    company_id,
    entity_id: str,
    *,
    event_type: str,
    data: dict,
    actor_id,
    source: str,
    idempotency_key: str,
    day: str | None = None,
    expected_version: int | None = None,
    scope: str | None = None,
    request: dict | None = None,
    confirmed: bool = False,
) -> LedgerEntry:
    """Apply a goods-cost change to an item and carry its consequences.

    A late correction changes a lot's historical cost by a delta. The delta
    follows the cost into each merge result (merged_into, generation after
    generation), restated with item.cost_adjusted, so later adjustments made
    to a result are kept. Every invoice that recognizes one of these lots - sold
    on one of its lines, or allocated to a line not yet shipped - has the change
    recorded against that line and its COGS trued up by one adjustment JE dated
    ``day``, the business day of the operation making the change, or today,
    leaving the invoice's own entries untouched. A sold lot is no longer in stock, so
    its change in cost is first booked onto its inventory account against stock gains
    or shrinkage (lot_origin.book_lot_value) and the true-up relieves it from there:
    the account nets to nothing and cost of sales moves against the source leg. A
    writer that books the value itself (lot_origin.self_booked, a production run) is
    left to its own entries. Every check runs before
    the first event is written: the change lands with all of its consequences in
    the caller's transaction, or raises CostRestatementConflict. With
    ``expected_version``, the version of the item its editor opened, a lot whose version
    has moved since is refused under its lock with CostVersionStale, before anything is
    written; a replay of a written change is answered first, so a retry stays one write.
    ``scope`` is the reach the cost editor chose (CostScope). ``request`` is the change
    as the caller received it (default: the data, scope and version given); a key already
    used for a different request is refused.
    """
    from celerp.services import auto_je

    asked_for = cost_request_digest(entity_id, event_type, request if request is not None else
                                    {"data": data, "scope": scope, "expected_version": expected_version})
    replay = await find_event_by_idempotency(session, company_id, idempotency_key)
    if replay is not None:
        if (replay.event_type != event_type or replay.entity_id != entity_id
                or (replay.metadata_ or {}).get("request") != asked_for):
            raise CostRestatementConflict("inventory.err_cost_idempotency_reused")
        return replay

    # Company, then the invoices the change adjusts, then the lots: the order every
    # invoice lifecycle action takes. The event is made final once, before the first
    # reading; that reading names the invoices and lots, and the second repeats it under
    # their locks and must name no others and make the same event.
    await lock_company(session, company_id)
    asked = data
    root = (await session.execute(
        select(Projection).where(Projection.company_id == company_id, Projection.entity_id == entity_id)
        .execution_options(populate_existing=True)
    )).scalars().first()
    data = final_cost_event(event_type, asked, (root.state or {}) if root is not None else {})
    unlocked = await _restatement(session, company_id, entity_id, event_type, data, {}, scope)
    await lock_projections(session, company_id, [*unlocked.docs, *unlocked.lists])
    lots = await lock_projections(session, company_id, unlocked.lots)
    if expected_version is not None and lots[entity_id].version != expected_version:
        raise CostVersionStale()
    plan = await _restatement(session, company_id, entity_id, event_type, data, lots, scope)
    if (not set(plan.docs) <= set(unlocked.docs) or not set(plan.lots) <= set(unlocked.lots)
            or not set(plan.lists) <= set(unlocked.lists)
            or final_cost_event(event_type, asked, lots[entity_id].state or {}) != data):
        raise CostRestatementConflict(
            "inventory.err_restate_changed_meanwhile",
            f"{plan.label} changed while the correction was being applied; try again", lot=plan.label)
    successors, repriced, label = plan.successors, plan.repriced, plan.label

    def _metadata(lot_id: str, base: dict) -> dict:
        return {**base, "cogs_repriced": repriced[lot_id]} if lot_id in repriced else base

    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="item",
        event_type=event_type, data=data, actor_id=actor_id, location_id=None,
        source=source, idempotency_key=idempotency_key,
        metadata_=_metadata(entity_id, {"request": asked_for, **({"cost_scope": scope} if scope else {}),
                                        **jump_confirmed(confirmed),
                                        "lots_restated": plan.changed,
                                        **({"cogs_unposted": plan.unposted} if plan.unposted else {})}),
    )
    identity = hashlib.sha256(idempotency_key.encode()).hexdigest()[:24]
    # A production run's completion entry books the re-cost of every lot it produced,
    # merged or not, so the change carried into a merge result names the run too.
    lineage = {"restated_from": entity_id, **jump_confirmed(confirmed)}
    if data.get("manufacturing_order_id"):
        lineage["manufacturing_order_id"] = data["manufacturing_order_id"]
    for succ_id, adjusted in successors:
        await emit_event(
            session, company_id=company_id, entity_id=succ_id, entity_type="item",
            event_type="item.cost_adjusted", data=adjusted,
            actor_id=actor_id, location_id=None, source=source,
            idempotency_key=f"cost-restate:{identity}:{succ_id}",
            metadata_=_metadata(succ_id, lineage),
        )
    if plan.docs or plan.writeoffs or plan.shortages:
        if day is None:
            company = await session.get(Company, company_id)
            day = business_date_at(datetime.now(timezone.utc), ((company.settings if company else None) or {}).get("timezone"))
        for lot_id, account, change in ([] if self_booked(entry) else plan.sold):
            await book_lot_value(
                session, company_id, actor_id, account, to_decimal(change), corrected=Decimal(0), lot_id=lot_id,
                je_id=f"je:auto:{lot_id}:cost-restated:{identity}", idem=f"cost-restate-value:{identity}:{lot_id}",
                day=day, metadata={"trigger": "item.cost_restated", "item_id": entity_id, "restatement": identity})
        for lot_id, list_id, destination, origin, change in plan.writeoffs:
            delta = to_decimal(change)
            if not delta:
                continue
            amount = to_stored_float(abs(delta))
            settings = await current_settings(session, company_id)
            # Re-value the source inventory, then carry that value out to the
            # write-off's original destination. Undo reverses only the latter;
            # the restored lot retains its corrected cost on its original account.
            if not self_booked(entry):
                await book_lot_value(
                    session, company_id, actor_id, origin, to_decimal(delta), corrected=Decimal(0), lot_id=lot_id,
                    je_id=f"je:auto:{lot_id}:cost-restated:{identity}",
                    idem=f"cost-restate-value:{identity}:{lot_id}", day=day,
                    metadata={"trigger": "item.cost_restated", "item_id": entity_id,
                              "writeoff_id": list_id, "restatement": identity})
            inventory = auto_je._lot_line(settings, origin,
                                          credit=amount if delta > 0 else 0.0,
                                          debit=amount if delta < 0 else 0.0)
            expense = {"account": destination,
                       "debit": amount if delta > 0 else 0.0,
                       "credit": amount if delta < 0 else 0.0}
            await auto_je.create_for_line_adjustment(
                session, company_id=company_id, user_id=actor_id,
                list_id=list_id, scope=f"{list_id}:cost:{identity}:{lot_id}", kind="writeoff_cost",
                entries=[expense, inventory], recorded=day)
        for move in plan.shortages:
            if move.count_lines is not None:
                await emit_event(
                    session, company_id=company_id, entity_id=move.ref, entity_type="list",
                    event_type="list.patched", data={"line_items": move.count_lines},
                    actor_id=actor_id, location_id=None, source=source,
                    idempotency_key=f"cost-restate-count:{identity}:{move.ref}", metadata_=lineage)
            # The units a count or a manual decrease took out carry their share as a
            # write-off does: booked onto the lot's account, then moved on to the
            # shortage's own shrinkage line, on copies of its original lines.
            if move.destination is None:
                continue
            delta = auto_je.round_money(move.delta, await auto_je.company_currency(session, company_id))
            if not delta:
                continue
            amount = to_stored_float(abs(delta))
            if not self_booked(entry):
                await book_lot_value(
                    session, company_id, actor_id, move.origin, delta, corrected=Decimal(0),
                    lot_id=entity_id, je_id=f"je:auto:{entity_id}:shortage-restated:{identity}:{move.ref}",
                    idem=f"cost-restate-shortage:{identity}:{move.ref}", day=day,
                    metadata={"trigger": "item.cost_restated", "item_id": entity_id,
                              "shortage": move.ref, "restatement": identity})
            lines = [{**move.destination, "debit": amount if delta > 0 else 0.0, "credit": amount if delta < 0 else 0.0},
                     {**move.inventory, "debit": amount if delta < 0 else 0.0, "credit": amount if delta > 0 else 0.0}]
            if move.kind == "audit":
                await auto_je.create_for_line_adjustment(
                    session, company_id=company_id, user_id=actor_id, list_id=move.ref,
                    scope=f"{move.ref}:cost:{identity}:{entity_id}", kind="audit_cost", entries=lines, recorded=day)
            else:
                await auto_je._emit_auto_posted_je(
                    session, company_id=company_id, user_id=actor_id,
                    je_id=f"je:auto:{entity_id}:shortage-moved:{identity}:{move.ref}", record_id=None,
                    idem_create=f"cost-restate-shortage-moved:{identity}:{move.ref}:c",
                    idem_posted=f"cost-restate-shortage-moved:{identity}:{move.ref}:p",
                    memo=f"Stock decrease cost correction: {label}", entries=lines,
                    metadata_={"trigger": "item.cost_restated", "item_id": entity_id,
                               "shortage": move.ref, "restatement": identity},
                    ts=day)
        for doc_id in plan.docs:
            adjustment = dict(
                session=session, company_id=company_id, user_id=actor_id, doc_id=doc_id,
                cycle_tag=f"restate-{hashlib.sha256(f'{identity}:{doc_id}'.encode()).hexdigest()[:16]}",
                ts=day, trigger="item.cost_restated",
                memo=f"COGS adjustment: cost of {label} corrected",
                context={"item_id": entity_id, "restatement": identity},
            )
            if doc_id in plan.resold:
                # An invoice issued before invoices kept allocations books the lot's
                # cost of sale as it was; the change in it is the whole adjustment.
                doc = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
                doc_state = (doc.state or {}) if doc is not None else {}
                await auto_je.create_for_doc_cogs_adjustment(
                    delta=plan.resold[doc_id],
                    doc_number=doc_state.get("doc_number") or doc_state.get("ref_id") or doc_id, **adjustment)
                continue
            try:
                await auto_je.reconcile_doc_cogs(**adjustment)
            except Refused as exc:
                raise CostRestatementConflict.of(exc.detail) from exc
    return entry


async def cost_correction_notice(session: AsyncSession, company_id, entry: LedgerEntry, show_costs: bool) -> dict:
    """What a cost change posted, for the person who made it: each lot whose value it
    moved ({label, before, after}; the values only with ``show_costs``, the person's
    view_inventory_costs), every cost of goods sold adjustment it made ({doc_number,
    amount}) and the lots sold by hand whose cost no entry carries."""
    identity = hashlib.sha256((entry.idempotency_key or "").encode()).hexdigest()[:24]
    rows = (await session.execute(
        select(LedgerEntry.metadata_).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.event_type == "acc.journal_entry.created",
            LedgerEntry.metadata_["restatement"].as_string() == identity,
        ).order_by(LedgerEntry.id)
    )).scalars().all()
    adjusted = []
    for metadata_ in rows:
        if "cogs_delta" not in metadata_:
            continue   # the sold lot's own value change, booked before its invoice is adjusted
        doc = await session.get(Projection, {"company_id": company_id, "entity_id": metadata_.get("doc_id")})
        doc_state = (doc.state or {}) if doc is not None else {}
        adjusted.append({"doc_number": doc_state.get("doc_number") or doc_state.get("ref_id") or metadata_.get("doc_id"),
                         "amount": metadata_.get("cogs_delta")})
    lots = [lot if show_costs else {"label": lot["label"]}
            for lot in (entry.metadata_ or {}).get("lots_restated") or []]
    return {"lots": lots, "cogs_adjusted": adjusted,
            "cogs_unposted": list((entry.metadata_ or {}).get("cogs_unposted") or [])}


_CHANNEL_KEY_PREFIXES = tuple(f"{p}:" for p in PRODUCT_CHANNEL_PLATFORMS)


def _external_ids(platform: str, state: dict) -> dict:
    """Flatten one normalized link into connector adapter field names."""
    from celerp.connectors.product_links import external_link_for_state
    link = external_link_for_state(state, platform)
    if not link:
        return {}
    if platform == "shopify":
        return {
            "shopify_product_id": str(link.get("product_id") or ""),
            "shopify_variant_id": str(link.get("variant_id") or ""),
        }
    if platform == "woocommerce":
        out = {"woocommerce_product_id": str(link.get("product_id") or "")}
        if link.get("variation_id") not in (None, ""):
            out["woocommerce_variation_id"] = str(link["variation_id"])
        return out
    return {}


def normalize_sku(value) -> str:
    """Canonical SKU comparison key."""
    return str(value or "").strip().casefold()


class ExternalLinkConflictError(ValueError):
    """External product identity changed or is already claimed."""


async def lock_external_identity_namespace(
    session: AsyncSession, company_id, platform: str
) -> None:
    """The company lock comes first (lock order: companies, then the external-link and
    external-product namespaces, then item rows), so no caller can take it after."""
    await lock_company(session, company_id)
    if session.get_bind().dialect.name == "sqlite":
        return
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"external-link:{company_id}:{platform}"},
    )


def _external_identity_candidates(cid: uuid.UUID, platform: str, product_id: str):
    """Rows that may carry one external product identity: an explicit link or
    a legacy connector idempotency key. Callers decide with the exact Python
    identity check; this only keeps the scan off the whole catalog."""
    idem = Projection.state["idempotency_key"].as_string()
    prefix = f"{platform}:{product_id}"
    return select(Projection).where(
        Projection.company_id == cid,
        Projection.entity_type == "item",
        or_(
            Projection.state.op("->")("external_links").op("->")(platform)
            .op("->>")("product_id") == product_id,
            idem == prefix,
            idem.startswith(f"{prefix}:", autoescape=True),
        ),
    )


async def _assert_external_identity_available(
    session: AsyncSession,
    company_id,
    platform: str,
    link: dict,
    *,
    exclude_entity_id: str | None = None,
) -> None:
    from celerp.connectors.product_links import external_link_for_state, variant_key
    product_id = str(link.get("product_id") or "")
    if not product_id:
        raise ExternalLinkConflictError(t("inventory.err_store_product_unknown"))
    variation_id = link.get(variant_key(platform))
    rows = (await session.execute(
        _external_identity_candidates(uuid.UUID(str(company_id)), platform, product_id)
    )).scalars().all()
    for candidate in rows:
        if candidate.entity_id == exclude_entity_id:
            continue
        if _same_external_identity(
            platform,
            external_link_for_state(candidate.state or {}, platform),
            product_id,
            str(variation_id) if variation_id not in (None, "") else None,
        ):
            raise ExternalLinkConflictError(t("inventory.err_store_product_taken", platform=platform))


def _is_structural_product_anchor_state(state: dict) -> bool:
    """True when a row is structurally a product root, independent of physical codes."""
    return (
        str(state.get("status") or "").lower() != "merged"
        and not any((
            state.get("catalog_item_id"),
            state.get("lot"),
            state.get("parent_item_id"),
            state.get("split_from"),
            state.get("transformed_from"),
        ))
    )


def product_of_stock(entity_id: str, state: dict) -> str | None:
    """The product that stock taken from this item is stock of, as the item records it: the
    item itself when it is a product, else the product it links to; None when it records
    none (units split off under another SKU, say). Never inferred from a SKU."""
    if _is_structural_product_anchor_state(state):
        return entity_id
    return state.get("catalog_item_id") or state.get("parent_item_id") or None


def _is_product_anchor_state(state: dict) -> bool:
    """Infer a product root only when historical state is unambiguous."""
    if not _is_structural_product_anchor_state(state):
        return False
    links = state.get("external_links") or {}
    if isinstance(links, dict) and any(
        isinstance(link, dict) and link.get("product_id") not in (None, "")
        for link in links.values()
    ):
        return True
    idem = str(state.get("idempotency_key") or "")
    if idem.startswith(_CHANNEL_KEY_PREFIXES):
        return True
    return not bool(state.get("barcode") or state.get("rfid_epc"))


def _same_external_identity(
    platform: str, link: dict, product_id: str, variation_id: str | None
) -> bool:
    from celerp.connectors.product_links import variant_key
    if str(link.get("product_id") or "") != str(product_id):
        return False
    actual = link.get(variant_key(platform))
    return (str(actual) if actual not in (None, "") else None) == (
        str(variation_id) if variation_id not in (None, "") else None
    )


def _select_external_anchor(rows: list[Projection], platform: str, product_id: str,
                            variation_id: str | None) -> Projection | None:
    from celerp.connectors.product_links import external_link_for_state
    matches = [
        r for r in rows
        if _same_external_identity(
            platform, external_link_for_state(r.state or {}, platform),
            product_id, variation_id,
        )
    ]
    if not matches:
        return None
    roots = [r for r in matches if _is_product_anchor_state(r.state or {})]
    if len(roots) == 1:
        return roots[0]
    if len(roots) > 1:
        explicit = [
            r for r in roots
            if isinstance(((r.state or {}).get("external_links") or {}).get(platform), dict)
        ]
        if len(explicit) == 1:
            return explicit[0]
        raise ValueError(
            f"Multiple catalog items claim {platform} product {product_id}"
            + (f" variation {variation_id}" if variation_id else "")
        )
    if len(matches) == 1:
        return matches[0]
    raise ValueError(
        f"Multiple inventory rows claim {platform} product {product_id}"
        + (f" variation {variation_id}" if variation_id else "")
    )


async def resolve_external_product(
    session: AsyncSession,
    company_id,
    platform: str,
    product_id: str,
    variation_id: str | None = None,
    sku: str | None = None,
) -> Projection | None:
    """Resolve external identity first, then one unambiguous catalog SKU."""
    from celerp.connectors.product_links import external_link_for_state
    cid = uuid.UUID(str(company_id))
    product_id = str(product_id)
    linked_rows = (await session.execute(
        _external_identity_candidates(cid, platform, product_id)
    )).scalars().all()
    linked = _select_external_anchor(linked_rows, platform, product_id, variation_id)
    if linked is not None:
        return linked

    norm_sku = normalize_sku(sku)
    if not norm_sku:
        return None
    sku_query = select(Projection).where(
        Projection.company_id == cid,
        Projection.entity_type == "item",
    )
    narrowing = _sku_narrowing({norm_sku})
    if narrowing is not None:
        sku_query = sku_query.where(or_(*narrowing))
    sku_rows = (await session.execute(sku_query)).scalars().all()
    candidates = [
        r for r in sku_rows
        if _is_product_anchor_state(r.state or {})
        and normalize_sku((r.state or {}).get("sku")) == norm_sku
    ]
    if len(candidates) == 1:
        candidate = candidates[0]
        existing_link = external_link_for_state(candidate.state or {}, platform)
        if (
            existing_link
            and not _same_external_identity(
                platform, existing_link, str(product_id), variation_id
            )
            and not deleted_external_link_may_relink(existing_link)
        ):
            raise ValueError(
                f"SKU {sku!r} is already linked to a different {platform} product"
            )
        return candidate
    if len(candidates) > 1:
        raise ValueError(f"SKU {sku!r} matches multiple catalog products")
    return None


def _connector_event_idem(prefix: str, payload: dict) -> str:
    content = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return f"{prefix}:{hashlib.sha1(content.encode()).hexdigest()[:16]}"


def deleted_external_link_may_relink(link: dict | None) -> bool:
    """Only remote deletion, never an intentional user disable, permits identity replacement."""
    return bool(link and link.get("remote_deleted") is True)


def external_link_intentionally_disabled(link: dict | None) -> bool:
    """A user-disabled live link blocks product-side inbound mutation."""
    return bool(
        link
        and link.get("sync_enabled") is False
        and link.get("remote_deleted") is not True
    )


def relinked_external_sync_enabled(link: dict | None) -> bool:
    """Replacing a dead remote identity preserves the user's prior sync preference."""
    if not link:
        return True
    return bool(link.get("sync_enabled", True))


# upsert_external_product's expected_entity when no reviewed preview binds the product.
ANY_ITEM = "*"


async def upsert_external_product(
    company_id: str,
    *,
    platform: str,
    product_id: str,
    variation_id: str | None,
    sku: str,
    name: str,
    description: str | None = None,
    sale_price: float | None = None,
    quantity: float | None = None,
    seed_quantity: bool = False,
    link_fields: dict | None = None,
    inventory_type: str | None = None,
    sell_by: str | None = None,
    link_only: bool = True,
    create: bool = True,
    record: "ExternalImportRecord | None" = None,
    opening_operation: str | None = None,
    expected_entity: str | None = ANY_ITEM,
) -> tuple[str, str | None]:
    """Create or link one external product without making the connector an inventory engine.

    An item already linked to this product takes a field from the store only when the
    store changed it since the link last agreed on it (celerp.services.field_fingerprints);
    when Celerp changed it too, Celerp keeps its value and the conflict goes on
    ``record``. An existing item matched by SKU is linked keeping its own values
    (``link_only``), or taking the store's. With ``create`` False a product with no
    match is left alone ("skipped"). ``opening_operation`` names the operation that
    books a created item's opening stock (a first sync's import batch).
    ``expected_entity`` is the item a reviewed preview showed the product resolving to
    (None: created); when the product now resolves otherwise nothing is written
    ("unreviewed")."""
    from celerp.connectors.product_links import external_link_for_state, link_takes_store_changes, variant_key
    from celerp.db import SessionLocal as AsyncSessionLocal
    from celerp.services.field_fingerprints import LINK_KEY, fingerprint

    price_keys_in({"sale_price": sale_price})  # the one gate every item writer passes
    cid = uuid.UUID(str(company_id))
    product_id = str(product_id)
    variation_id = str(variation_id) if variation_id not in (None, "") else None
    identity = f"{platform}:{product_id}" + (f":{variation_id}" if variation_id else "")
    sku_lock = str(sku or "").strip().casefold()
    lock_key = f"external-product:{cid}:{platform}:{sku_lock or identity}"

    async with AsyncSessionLocal() as session:
        if record is not None:
            await record.hold(session)
        await lock_external_identity_namespace(session, cid, platform)
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": lock_key},
        )
        row = await resolve_external_product(
            session, cid, platform, product_id, variation_id, sku=sku
        )
        resolved = row.entity_id if row is not None else None
        # Shown as new and now the item this first sync created before a stop: as reviewed.
        if expected_entity != ANY_ITEM and resolved != expected_entity and not (
                expected_entity is None and record is not None and await record.created_here(session, resolved)):
            return "unreviewed", None
        selected_by_identity = bool(
            row is not None
            and _same_external_identity(
                platform,
                external_link_for_state(row.state or {}, platform),
                product_id,
                variation_id,
            )
        )
        legacy_row = None
        legacy_cleaned = False
        if row is not None and not _is_product_anchor_state(row.state or {}):
            legacy_row = row
            row = await resolve_catalog_anchor_for_item(
                session, cid, legacy_row.entity_id
            )
            selected_by_identity = False
        if row is not None:
            row = await session.get(
                Projection,
                {"company_id": cid, "entity_id": row.entity_id},
                with_for_update=True,
                populate_existing=True,
            )
            if (
                not selected_by_identity
                and normalize_sku((row.state or {}).get("sku")) != normalize_sku(sku)
            ):
                raise ExternalLinkConflictError(t("inventory.err_sku_changed_while_running"))

        incoming_link = {
            "product_id": product_id,
            "sync_enabled": True,
            "remote_deleted": False,
            **(link_fields or {}),
        }
        if variation_id:
            incoming_link[variant_key(platform)] = variation_id
        remote_fields: dict = {"sku": sku, "name": name}
        if description is not None:
            remote_fields["description"] = description
        if sale_price is not None:
            remote_fields["sale_price"] = sale_price
        agreed = {key: fingerprint(value) for key, value in remote_fields.items()}

        if row is None and not create:
            return "skipped", None
        if row is None:
            incoming_link[LINK_KEY] = agreed
            await _assert_external_identity_available(
                session, cid, platform, incoming_link
            )
            entity_id = f"item:{identity}"
            data: dict = {
                "sku": sku,
                "name": name,
                "sell_by": sell_by or "piece",
                "external_links": {platform: incoming_link},
                "idempotency_key": identity,
            }
            if inventory_type is not None:
                data["inventory_type"] = inventory_type
            if description is not None:
                data["description"] = description
            if sale_price is not None:
                data["sale_price"] = sale_price
                data["retail_price"] = sale_price
            if seed_quantity and quantity is not None:
                data["quantity"] = float(quantity)
            event_idem = _connector_event_idem(f"{identity}:create", data)
            entry = await emit_event(
                session, company_id=cid, entity_id=entity_id, entity_type="item",
                event_type="item.created", data=data, actor_id=None, location_id=None,
                source="connector", idempotency_key=event_idem, metadata_={},
            )
            # A store product is stock held here: it records the opening inventory account,
            # and any value it carries is booked as opening stock.
            await recognize_opening_lots(
                session, cid, [entity_id], None, opening_operation or f"connector:{identity}"
            )
            deduped = getattr(entry, "was_deduped", False)
            if record is not None and not deduped:
                await record.attribute(session, created=(entity_id, event_idem))
            await session.commit()
            return ("noop" if deduped else "created"), entity_id

        entity_id = row.entity_id
        state = dict(row.state or {})

        if legacy_row is not None and legacy_row.entity_id != entity_id:
            legacy_state = dict(legacy_row.state or {})
            legacy_changes: dict = {}
            if str(legacy_state.get("idempotency_key") or "") == identity:
                legacy_changes["idempotency_key"] = {
                    "old": legacy_state.get("idempotency_key"), "new": None,
                }
            legacy_links = dict(legacy_state.get("external_links") or {})
            if platform in legacy_links:
                cleaned_links = dict(legacy_links)
                cleaned_links.pop(platform, None)
                legacy_changes["external_links"] = {
                    "old": legacy_links, "new": cleaned_links,
                }
            if legacy_changes:
                cleanup_data = {"fields_changed": legacy_changes}
                await emit_event(
                    session,
                    company_id=cid,
                    entity_id=legacy_row.entity_id,
                    entity_type="item",
                    event_type="item.updated",
                    data=cleanup_data,
                    actor_id=None,
                    location_id=None,
                    source="connector",
                    idempotency_key=_connector_event_idem(
                        f"{identity}:legacy-clean:{legacy_row.entity_id}:v{legacy_row.version}",
                        cleanup_data,
                    ),
                    metadata_={},
                )
                legacy_cleaned = True
        await _assert_external_identity_available(
            session, cid, platform, incoming_link, exclude_entity_id=entity_id
        )
        explicit = ((state.get("external_links") or {}).get(platform)
                    if isinstance(state.get("external_links"), dict) else None)
        if external_link_intentionally_disabled(explicit):
            if legacy_cleaned:
                await session.commit()
            return "disabled", entity_id

        links = dict(state.get("external_links") or {})
        previous_link = external_link_for_state(state, platform)
        identity_only = bool(
            previous_link
            and previous_link.get("remote_deleted") is True
            and previous_link.get("sync_enabled") is False
        )
        fingerprints = dict(previous_link.get(LINK_KEY) or {})
        apply: dict = {}
        conflict: list[tuple[str, object, object]] = []  # (field, Celerp's value, the store's)
        if identity_only:
            pass
        elif selected_by_identity:
            # A field the store changed since the link last agreed on it comes in; one
            # Celerp changed too stays Celerp's and waits on a person.
            for key, remote in remote_fields.items():
                last = fingerprints.get(key)
                if last == agreed[key]:
                    continue
                mine = state.get(key)
                if last is not None and fingerprint(mine) not in (last, agreed[key]):
                    conflict.append((key, mine, remote))
                    continue
                apply[key] = remote
                fingerprints[key] = agreed[key]
        else:
            # A new link by SKU: the item keeps its own values unless the store's are taken.
            fingerprints = dict(agreed)
            if not link_only:
                apply = dict(remote_fields)
            if record is not None:
                applied = dict(apply)
                if "sale_price" in apply:
                    applied["retail_price"] = apply["sale_price"]
                restore = {key: state.get(key) for key in applied}
                remote = {"product_id": product_id}
                if variation_id:
                    remote[variant_key(platform)] = variation_id
                await record.attribute(session, linked={
                    "entity_id": entity_id, "remote": remote, "restore": restore or None, "applied": applied or None})
        links[platform] = {
            **previous_link,
            **incoming_link,
            LINK_KEY: fingerprints,
            "sync_enabled": relinked_external_sync_enabled(previous_link),
        }
        desired = {"external_links": links}
        if apply:
            if "sku" in apply and normalize_sku(state.get("sku")) != normalize_sku(sku):
                await stamp_catalog_family_members(
                    session, cid, entity_id, source="connector"
                )
                state = dict(row.state or {})
            desired.update(apply)
            if "sale_price" in apply:
                desired["retail_price"] = apply["sale_price"]
        if selected_by_identity and not identity_only:
            store_unit = {key: value for key, value in (("inventory_type", inventory_type), ("sell_by", sell_by))
                          if value is not None}
            # The item keeps its sell unit when a person kept it against this store value
            # (the link agrees on it), and when the move needs the item's quantity in the new
            # unit, which no store holds: that waits on a person.
            if sell_by not in (None, state.get("sell_by")) and (
                    fingerprints.get("sell_by") == fingerprint(sell_by) or sell_unit_needs_quantity(
                        {}, state, {"sell_by": sell_by}, build_unit_map(await get_company_units(session, cid)))):
                if fingerprints.get("sell_by") != fingerprint(sell_by):
                    conflict.append(("sell_by", state.get("sell_by"), sell_by))
                store_unit = {}
            desired.update(store_unit)
        if conflict and record is not None:
            record.conflicts.append({"entity_id": entity_id, "fields": {
                key: {"celerp": mine, "remote": remote} for key, mine, remote in conflict}})

        fields_changed = {
            key: {"old": state.get(key), "new": value}
            for key, value in desired.items() if state.get(key) != value
        }
        if not fields_changed:
            if legacy_cleaned:
                await session.commit()
            return "noop", entity_id

        event_data = {"fields_changed": fields_changed}
        entry = await emit_event(
            session, company_id=cid, entity_id=entity_id, entity_type="item",
            event_type="item.updated", data=event_data, actor_id=None, location_id=None,
            source="connector",
            idempotency_key=_connector_event_idem(
                f"{identity}:update:{entity_id}:v{row.version}", event_data
            ),
            metadata_={},
        )
        await session.commit()
        if not link_takes_store_changes(links[platform]):
            # Identity repair for a remotely deleted product is allowed even when the
            # user intentionally left product sync disabled, but callers must not
            # continue with product-side mutation such as media pulls.
            return "disabled", entity_id
        return ("noop" if getattr(entry, "was_deduped", False) else "updated", entity_id)


async def set_external_link_state(
    session: AsyncSession, company_id, entity_id: str, platform: str, *,
    sync_enabled: bool | None = None, remote_deleted: bool | None = None,
    link_updates: dict | None = None, expected_identity: tuple[str, str | None] | None = None,
    actor_id=None, source: str = "connector",
) -> dict:
    """Patch one external link while preserving every other channel identity."""
    from celerp.connectors.product_links import external_link_for_state
    cid = uuid.UUID(str(company_id))
    await lock_external_identity_namespace(session, cid, platform)
    row = await session.get(
        Projection, {"company_id": cid, "entity_id": entity_id},
        with_for_update=True, populate_existing=True,
    )
    if row is None or row.entity_type != "item":
        raise Refused("inventory.err_items_not_found")
    current = external_link_for_state(row.state or {}, platform)
    if not current:
        raise Refused("inventory.err_store_not_linked", platform=platform)
    if expected_identity is not None and external_identity_key(platform, current) != expected_identity:
        raise ExternalLinkConflictError(t("inventory.err_store_product_changed"))
    updated = dict(current)
    if sync_enabled is not None:
        updated["sync_enabled"] = bool(sync_enabled)
    if remote_deleted is not None:
        updated["remote_deleted"] = bool(remote_deleted)
    if link_updates:
        updated.update(link_updates)
    return await set_external_link(
        session, cid, entity_id, platform, updated,
        actor_id=actor_id, source=source,
    )


async def set_external_link(
    session: AsyncSession, company_id, entity_id: str, platform: str, link: dict,
    *, expected_sku: str | None = None,
    expected_identity: tuple[str, str | None] | None = None,
    require_unlinked: bool = False,
    actor_id=None, source: str = "connector",
) -> dict:
    """Create or replace one channel link without touching any other channel."""
    from celerp.connectors.product_links import external_link_for_state, variant_key
    cid = uuid.UUID(str(company_id))
    await lock_external_identity_namespace(session, cid, platform)
    row = await session.get(
        Projection, {"company_id": cid, "entity_id": entity_id},
        with_for_update=True, populate_existing=True,
    )
    if row is None or row.entity_type != "item":
        raise Refused("inventory.err_items_not_found")
    state = dict(row.state or {})
    if expected_sku is not None and normalize_sku(state.get("sku")) != normalize_sku(expected_sku):
        raise ExternalLinkConflictError(t("inventory.err_sku_changed_while_running"))
    current = external_link_for_state(state, platform)
    if require_unlinked and current:
        raise ExternalLinkConflictError(t("inventory.err_store_product_changed"))
    if expected_identity is not None and (
        not current or external_identity_key(platform, current) != expected_identity
    ):
        raise ExternalLinkConflictError(t("inventory.err_store_product_changed"))
    links = dict(state.get("external_links") or {})
    normalized = dict(link)
    normalized["product_id"] = str(normalized["product_id"])
    variant = variant_key(platform)
    if normalized.get(variant) not in (None, ""):
        normalized[variant] = str(normalized[variant])
    links[platform] = normalized
    if links == (state.get("external_links") or {}):
        return normalized
    await _assert_external_identity_available(
        session, cid, platform, normalized, exclude_entity_id=entity_id
    )
    data = {
        "fields_changed": {
            "external_links": {
                "old": state.get("external_links") or {},
                "new": links,
            }
        }
    }
    await emit_event(
        session, company_id=cid, entity_id=entity_id, entity_type="item",
        event_type="item.updated", data=data, actor_id=actor_id, location_id=None,
        source=source,
        idempotency_key=_connector_event_idem(
            f"external-link:{platform}:{entity_id}:v{row.version}", data
        ),
        metadata_={},
    )
    return normalized


async def detach_external_link(
    session: AsyncSession, company_id, entity_id: str, platform: str, *,
    actor_id=None, source: str = "connector_ui",
) -> bool:
    """Detach one platform identity while preserving local item and other channels."""
    from celerp.connectors.product_links import external_link_for_state
    cid = uuid.UUID(str(company_id))
    await lock_external_identity_namespace(session, cid, platform)
    row = await session.get(
        Projection, {"company_id": cid, "entity_id": entity_id}, with_for_update=True
    )
    if row is None or row.entity_type != "item":
        return False
    state = dict(row.state or {})
    links = dict(state.get("external_links") or {})
    raw = links.get(platform) if isinstance(links, dict) else None
    if isinstance(raw, dict) and raw.get("detached") is True:
        return False
    if not external_link_for_state(state, platform):
        return False
    links[platform] = {"detached": True}
    data = {
        "fields_changed": {
            "external_links": {
                "old": state.get("external_links") or {},
                "new": links,
            }
        }
    }
    await emit_event(
        session, company_id=cid, entity_id=entity_id, entity_type="item",
        event_type="item.updated", data=data, actor_id=actor_id, location_id=None,
        source=source,
        idempotency_key=_connector_event_idem(
            f"external-detach:{platform}:{entity_id}:v{row.version}", data
        ),
        metadata_={},
    )
    return True


async def undo_external_link(
    session: AsyncSession, company_id, platform: str, link: dict, *, role: str, settings: dict | None,
    actor_id=None, source: str = "connector_ui",
) -> dict:
    """Reverse one link a connector's import made to an item Celerp had (its undo record:
    ExternalImportRecord.linked), in the caller's transaction, as far as it is still the
    import's: the link is detached when the item still holds the product it was linked to,
    each field the store's value replaced comes back unless the item changed it since, and
    each file pulled onto the item is removed unless changed since. What is kept is
    returned with both values, so a later edit is never overwritten. A restored price needs
    set_inventory_prices and an amount edit_inventory_amounts, as for any item edit (403).

    Returns {"outcome", "kept", "files"}: outcome "undone", "relinked" (the item now holds
    another product: nothing is changed, and every store value and pulled file still on the
    item is returned as kept) or "gone" (the item no longer exists)."""
    from celerp.connectors.product_links import external_link_for_state, variant_key
    from celerp.services.field_fingerprints import fingerprint
    from celerp.services.field_schema import AMOUNT_EDIT_GATED_KEYS
    from celerp.services.permissions import missing_permission, reject_price_change
    from celerp.services.pricing import is_price_item_key

    cid = uuid.UUID(str(company_id))
    entity_id = link["entity_id"]
    await lock_external_identity_namespace(session, cid, platform)
    row = await session.get(Projection, {"company_id": cid, "entity_id": entity_id},
                            with_for_update=True, populate_existing=True)
    if row is None or row.entity_type != "item" or is_deleted(row.state or {}):
        return {"outcome": "gone", "kept": {}, "files": []}
    state = dict(row.state or {})
    current = external_link_for_state(state, platform)
    remote = link.get("remote") or {}
    if current and not _same_external_identity(
            platform, current, remote.get("product_id"), remote.get(variant_key(platform))):
        # Nothing is changed, so every store value and pulled file still on the item stays
        # and is reported for the person to edit.
        applied = link.get("applied") or {}
        on_item = {f.get("id") for f in state.get("files") or []}
        return {"outcome": "relinked",
                "kept": {key: {"before": before, "current": state.get(key)}
                         for key, before in (link.get("restore") or {}).items()
                         if key in applied and fingerprint(state.get(key)) == fingerprint(applied[key])},
                "files": [file_id for file_id in link.get("files") or [] if file_id in on_item]}

    applied = link.get("applied") or {}
    restore, kept = {}, {}
    for key, before in (link.get("restore") or {}).items():
        if key in applied and fingerprint(state.get(key)) == fingerprint(applied[key]):
            restore[key] = before
        elif fingerprint(state.get(key)) != fingerprint(before):
            kept[key] = {"before": before, "current": state.get(key)}
    price_lists, _base, _ = await get_price_config(session, cid)
    reject_price_change({key for key in restore if is_price_item_key(key, price_lists)}, role, settings)
    if AMOUNT_EDIT_GATED_KEYS & set(restore) and not role_has_permission(settings, role, "edit_inventory_amounts"):
        raise missing_permission("edit_inventory_amounts")

    if current:
        await detach_external_link(session, cid, entity_id, platform, actor_id=actor_id, source=source)
    if restore:
        row = await session.get(Projection, {"company_id": cid, "entity_id": entity_id}, populate_existing=True)
        state = dict(row.state or {})
        if "sku" in restore and normalize_sku(state.get("sku")) != normalize_sku(restore["sku"]):
            await stamp_catalog_family_members(session, cid, entity_id, source=source)
        await emit_event(
            session, company_id=cid, entity_id=entity_id, entity_type="item", event_type="item.updated",
            data={"fields_changed": {key: {"old": state.get(key), "new": value} for key, value in restore.items()}},
            actor_id=actor_id, location_id=None, source=source,
            idempotency_key=f"external-link-undo:{platform}:{entity_id}:v{row.version}", metadata_={},
        )

    kept_files = []
    on_item = {f.get("id") for f in (await session.get(Projection, {"company_id": cid, "entity_id": entity_id},
                                                        populate_existing=True)).state.get("files") or []}
    for file_id in link.get("files") or []:
        if file_id not in on_item:
            continue
        changed = await session.scalar(select(LedgerEntry.id).where(
            LedgerEntry.company_id == cid, LedgerEntry.entity_id == entity_id,
            LedgerEntry.event_type != "item.file.attached",
            LedgerEntry.data["file_id"].as_string() == file_id).limit(1))
        if changed:
            kept_files.append(file_id)
            continue
        filename = next((f.get("filename") for f in state.get("files") or [] if f.get("id") == file_id), None)
        await emit_event(
            session, company_id=cid, entity_id=entity_id, entity_type="item", event_type="item.file.deleted",
            data={"entity_id": entity_id, "entity_type": "item", "file_id": file_id, "filename": filename},
            actor_id=actor_id, location_id=None, source=source,
            idempotency_key=f"external-link-undo-file:{platform}:{entity_id}:{file_id}", metadata_={},
        )
    return {"outcome": "undone", "kept": kept, "files": kept_files}


async def detach_external_links_for_platform(
    session: AsyncSession, company_id, platform: str, *, actor_id=None
) -> int:
    """Detach every item identity for one platform in the caller's transaction."""
    cid = uuid.UUID(str(company_id))
    entity_ids = (await session.execute(
        select(Projection.entity_id).where(
            Projection.company_id == cid,
            Projection.entity_type == "item",
        )
    )).scalars().all()
    detached = 0
    for entity_id in entity_ids:
        if await detach_external_link(
            session, cid, entity_id, platform, actor_id=actor_id
        ):
            detached += 1
    return detached


async def catalog_product_rows(session: AsyncSession, company_id) -> list[Projection]:
    """Every catalog product of the company: the items a store product links to."""
    cid = uuid.UUID(str(company_id))
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == cid, Projection.entity_type == "item",
    ))).scalars().all()
    return [row for row in rows if _is_product_anchor_state(row.state or {})]


async def resolve_catalog_anchor_for_item(session: AsyncSession, company_id, entity_id: str) -> Projection:
    """Resolve a selected catalog or lot row to one unambiguous product anchor."""
    cid = uuid.UUID(str(company_id))
    row = await session.get(Projection, {"company_id": cid, "entity_id": entity_id})
    if row is None or row.entity_type != "item":
        raise Refused("inventory.err_items_not_found")
    state = row.state or {}

    catalog_item_id = state.get("catalog_item_id")
    if catalog_item_id:
        parent = await session.get(
            Projection, {"company_id": cid, "entity_id": str(catalog_item_id)}
        )
        if (
            parent is None
            or parent.entity_type != "item"
            or not _is_structural_product_anchor_state(parent.state or {})
        ):
            raise Refused("inventory.err_product_link_missing")
        return parent

    parent_item_id = state.get("parent_item_id")
    if parent_item_id:
        parent = await session.get(
            Projection, {"company_id": cid, "entity_id": str(parent_item_id)}
        )
        if (
            parent is not None
            and parent.entity_type == "item"
            and _is_structural_product_anchor_state(parent.state or {})
        ):
            return parent

    rows = (await session.execute(select(Projection).where(
        Projection.company_id == cid,
        Projection.entity_type == "item",
    ))).scalars().all()
    key = _family_keys(rows).get(row.entity_id)
    if key and key[0] == "anchor":
        anchor = next(
            (candidate for candidate in rows if candidate.entity_id == key[1]),
            None,
        )
        if (
            anchor is not None
            and _is_structural_product_anchor_state(anchor.state or {})
        ):
            return anchor

    sku = normalize_sku(state.get("sku"))
    if not sku:
        raise Refused("inventory.err_no_sku_for_product")
    raise Refused("inventory.err_sku_not_one_product", sku=state.get("sku"))


def _is_explicit_catalog_anchor_state(state: dict) -> bool:
    """True for a structural root carrying durable catalog identity/history."""
    if not _is_structural_product_anchor_state(state):
        return False
    links = state.get("external_links") or {}
    if isinstance(links, dict) and any(
        isinstance(link, dict)
        and link.get("detached") is not True
        and link.get("product_id") not in (None, "")
        for link in links.values()
    ):
        return True
    idem = str(state.get("idempotency_key") or "")
    return bool(state.get("_catalog_sku_aliases")) or idem.startswith(
        _CHANNEL_KEY_PREFIXES
    )


def _family_keys(rows: list[Projection]) -> dict[str, tuple[str, str]]:
    """Resolve structural catalog families, using SKU only for legacy inference."""
    roots_by_sku: dict[str, list[Projection]] = {}
    explicit_by_sku: dict[str, list[Projection]] = {}

    for row in rows:
        state = row.state or {}
        sku = normalize_sku(state.get("sku"))
        if _is_product_anchor_state(state) and sku:
            roots_by_sku.setdefault(sku, []).append(row)
        if not _is_explicit_catalog_anchor_state(state):
            continue
        sku_keys = {sku}
        sku_keys.update(
            normalize_sku(value)
            for value in (state.get("_catalog_sku_aliases") or [])
        )
        for key in sku_keys:
            if key:
                explicit_by_sku.setdefault(key, []).append(row)

    keys: dict[str, tuple[str, str]] = {}
    for row in rows:
        state = row.state or {}
        catalog_item_id = state.get("catalog_item_id")
        if catalog_item_id:
            keys[row.entity_id] = ("anchor", str(catalog_item_id))
            continue

        sku = normalize_sku(state.get("sku"))
        if _is_product_anchor_state(state):
            keys[row.entity_id] = ("anchor", row.entity_id)
            continue

        roots = {
            candidate.entity_id: candidate
            for candidate in (roots_by_sku.get(sku, []) if sku else [])
        }
        explicit = {
            candidate.entity_id: candidate
            for candidate in (explicit_by_sku.get(sku, []) if sku else [])
        }
        root_ids = set(roots)
        explicit_ids = set(explicit)
        if len(root_ids) == 1 and len(explicit_ids) <= 1:
            root_id = next(iter(root_ids))
            if not explicit_ids or explicit_ids == {root_id}:
                keys[row.entity_id] = ("anchor", root_id)
                continue
        if not root_ids and len(explicit_ids) == 1:
            keys[row.entity_id] = ("anchor", next(iter(explicit_ids)))
            continue
        keys[row.entity_id] = ("sku", sku)
    return keys


def catalog_family_rows(
    rows: list[Projection], anchor: Projection
) -> list[Projection]:
    """Return rows belonging to an anchor's canonical product family."""
    keys = _family_keys(rows)
    key = keys.get(anchor.entity_id)
    if key is None:
        return []
    return [row for row in rows if keys.get(row.entity_id) == key]


_ASCII_ONLY = r"^[\x01-\x7f]*$"


def _sku_narrowing(keys: set[str]) -> list | None:
    """SQL clauses selecting every item row whose stored SKU or SKU alias can
    normalize to one of the keys, so a caller's exact Python check runs over a
    subset instead of the whole catalog. Rows holding any non-ASCII character
    are always selected: casefold() and lower() agree only on ASCII (GROSS
    with a sharp s folds to gross), so those rows are left to the exact check.
    Returns None when a key holds a quote or backslash, which JSON escapes
    inside the aliases' text; the caller then scans the whole catalog, exactly
    as before the narrowing existed."""
    from sqlalchemy import func

    if any('"' in key or "\\" in key for key in keys):
        return None
    sku_text = Projection.state.op("->>")("sku")
    aliases_text = Projection.state.op("->>")("_catalog_sku_aliases")
    clauses = [sku_text.op("!~")(_ASCII_ONLY), aliases_text.op("!~")(_ASCII_ONLY)]
    for key in sorted(keys):
        clauses.append(func.lower(sku_text).contains(key, autoescape=True))
        clauses.append(func.lower(aliases_text).contains(key, autoescape=True))
    return clauses


async def load_catalog_family_rows(
    session: AsyncSession, company_id, anchor: Projection
) -> list[Projection]:
    """catalog_family_rows over only the rows that can belong to the anchor's
    family: the anchor, rows pinned to it, rows sharing its SKU or one of its
    aliases, and rows aliasing any of those. Family inference for that set is
    identical to a whole-catalog scan because every row it consults shares one
    of those SKUs; when the SKUs cannot be narrowed in SQL the whole catalog
    is loaded."""
    return catalog_family_rows(
        await _catalog_family_candidates(session, company_id, anchor), anchor
    )


async def _catalog_family_candidates(
    session: AsyncSession, company_id, anchor: Projection
) -> list[Projection]:
    """Every row load_catalog_family_rows consults: the anchor, rows pinned to
    it, and rows sharing its SKU or an alias of it."""
    cid = uuid.UUID(str(company_id))
    state = anchor.state or {}
    skus = {normalize_sku(state.get("sku"))}
    skus.update(normalize_sku(alias) for alias in (state.get("_catalog_sku_aliases") or []))
    skus.discard("")
    query = select(Projection).where(
        Projection.company_id == cid,
        Projection.entity_type == "item",
    )
    narrowing = _sku_narrowing(skus)
    if narrowing is not None:
        query = query.where(or_(
            Projection.entity_id == anchor.entity_id,
            Projection.state.op("->>")("catalog_item_id") == anchor.entity_id,
            *narrowing,
        ))
    return list((await session.execute(query)).scalars().all())


async def stamp_catalog_family_members(
    session: AsyncSession, company_id, anchor_entity_id: str, *,
    actor_id=None, source: str = "api",
) -> int:
    """Persist currently unambiguous family membership before anchor identity changes."""
    cid = uuid.UUID(str(company_id))
    await lock_company(session, cid)
    anchor = await session.get(
        Projection, {"company_id": cid, "entity_id": anchor_entity_id},
        with_for_update=True, populate_existing=True,
    )
    if anchor is None or not _is_product_anchor_state(anchor.state or {}):
        return 0
    rows = (await session.execute(
        select(Projection).where(
            Projection.company_id == cid, Projection.entity_type == "item"
        )
    )).scalars().all()
    keys = _family_keys(rows)
    family_key = ("anchor", anchor.entity_id)
    stamped = 0
    for member in rows:
        if (
            member.entity_id == anchor.entity_id
            or keys.get(member.entity_id) != family_key
            or (member.state or {}).get("catalog_item_id")
        ):
            continue
        locked = await session.get(
            Projection, {"company_id": cid, "entity_id": member.entity_id},
            with_for_update=True, populate_existing=True,
        )
        if locked is None or (locked.state or {}).get("catalog_item_id"):
            continue
        state = dict(locked.state or {})
        data = {
            "fields_changed": {
                "catalog_item_id": {
                    "old": state.get("catalog_item_id"),
                    "new": anchor.entity_id,
                }
            }
        }
        await emit_event(
            session, company_id=cid, entity_id=locked.entity_id, entity_type="item",
            event_type="item.updated", data=data, actor_id=actor_id, location_id=None,
            source=source,
            idempotency_key=_connector_event_idem(
                f"catalog-family:{anchor.entity_id}:{locked.entity_id}:v{locked.version}",
                data,
            ),
            metadata_={},
        )
        stamped += 1
    return stamped


async def aggregate_sellable_quantity_for_anchor(
    session: AsyncSession, company_id, anchor: Projection
) -> float:
    """Aggregate currently sellable stock for one catalog product family."""
    from celerp_inventory.projections import is_item_available

    cid = uuid.UUID(str(company_id))
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == cid,
        Projection.entity_type == "item",
    ))).scalars().all()
    return sum(
        float((row.state or {}).get("quantity") or 0)
        for row in catalog_family_rows(rows, anchor)
        if is_item_available(row.state or {})
    )


async def aggregate_sellable_quantity_for_sku(
    session: AsyncSession, company_id, sku: str
) -> float:
    """Legacy SKU-family aggregate retained for callers without an anchor."""
    from celerp_inventory.projections import is_item_available

    cid = uuid.UUID(str(company_id))
    norm = normalize_sku(sku)
    if not norm:
        return 0.0
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == cid,
        Projection.entity_type == "item",
    ))).scalars().all()
    return sum(
        float((row.state or {}).get("quantity") or 0)
        for row in rows
        if normalize_sku((row.state or {}).get("sku")) == norm
        and is_item_available(row.state or {})
    )


async def connected_catalog_platforms(session: AsyncSession, company_id) -> set[str]:
    """The platforms this company is connected to; none when connector ownership cannot
    be read, so every link then shows as history rather than as live."""
    from celerp.connectors import ownership
    try:
        return await ownership.connected_connector_platforms(session, company_id)
    except ownership.ConnectorOwnershipError:
        return set()


def build_channel_states(
    rows: list[Projection], *, connected_platforms: set[str]
) -> dict[str, dict[str, dict]]:
    """Derive product-family channel state from canonical family identity.

    A link to a store this company is not connected to is history only: it is
    shown as historical and never as linked."""
    from celerp.connectors.product_links import external_link_for_state
    keys = _family_keys(rows)
    by_family: dict[tuple[str, str], list[Projection]] = {}
    for row in rows:
        key = keys.get(row.entity_id)
        if key and key[1]:
            by_family.setdefault(key, []).append(row)

    result: dict[str, dict[str, dict]] = {row.entity_id: {} for row in rows}
    for family_rows in by_family.values():
        explicit_roots = [
            row
            for row in family_rows
            if _is_explicit_catalog_anchor_state(row.state or {})
        ]
        product_roots = explicit_roots or [
            row for row in family_rows if _is_product_anchor_state(row.state or {})
        ]
        for platform in PRODUCT_CHANNEL_PLATFORMS:
            linked = [
                row for row in family_rows
                if external_link_for_state(row.state or {}, platform)
            ]
            if not linked:
                continue
            if platform not in connected_platforms:
                for row in family_rows:
                    result[row.entity_id][platform] = {
                        "linked": False, "enabled": False, "historical": True,
                    }
                continue
            if len(product_roots) > 1:
                for row in family_rows:
                    result[row.entity_id][platform] = {
                        "linked": True, "enabled": False, "ambiguous": True,
                    }
                continue
            roots = [
                row for row in linked if _is_product_anchor_state(row.state or {})
            ]
            candidates = roots or linked
            identities = {
                external_identity_key(
                    platform,
                    external_link_for_state(row.state or {}, platform),
                )
                for row in candidates
            }
            if len(identities) != 1:
                for row in family_rows:
                    result[row.entity_id][platform] = {
                        "linked": True, "enabled": False, "ambiguous": True,
                    }
                continue
            try:
                anchor = _choose_outbound_anchor(candidates, platform)
            except ValueError:
                for row in family_rows:
                    result[row.entity_id][platform] = {
                        "linked": True, "enabled": False, "ambiguous": True,
                    }
                continue
            link = external_link_for_state(anchor.state or {}, platform)
            enabled = (
                anchor.is_sync_to_shopify is True
                if platform == "shopify"
                else link.get("sync_enabled") is not False
            )
            state = {
                "linked": True,
                "enabled": bool(enabled),
                "anchor_id": anchor.entity_id,
                "remote_deleted": bool(link.get("remote_deleted")),
                # The store's own status for the product ("publish", "draft"), when
                # the platform has one; None when it was never read.
                "remote_status": link.get("remote_status"),
            }
            for row in family_rows:
                result[row.entity_id][platform] = dict(state)
    return result

def external_identity_key(platform: str, link: dict) -> tuple[str, str | None]:
    """Canonical external product identity for one platform."""
    from celerp.connectors.product_links import variant_key
    product_id = str(link.get("product_id") or "")
    variant = link.get(variant_key(platform))
    return product_id, (str(variant) if variant not in (None, "") else None)


def _choose_outbound_anchor(candidates: list[Projection], platform: str) -> Projection:
    if len(candidates) == 1:
        return candidates[0]
    roots = [r for r in candidates if _is_product_anchor_state(r.state or {})]
    explicit_roots = [
        r for r in roots
        if isinstance(((r.state or {}).get("external_links") or {}).get(platform), dict)
    ]
    if len(explicit_roots) == 1:
        return explicit_roots[0]
    if len(roots) == 1:
        return roots[0]
    raise ValueError(f"Multiple item rows claim the same {platform} product identity")


def _outbound_link(
    row: Projection, platform: str, *, require_sync_flag: bool, inventory_only: bool
) -> dict | None:
    """The row's external link when the row takes part in outbound sync."""
    from celerp.connectors.product_links import external_link_for_state
    link = external_link_for_state(row.state or {}, platform)
    if not link or link.get("product_id") in (None, "") or link.get("remote_deleted") is True:
        return None
    if inventory_only and link.get("inventory_sync_paused") is True:
        return None
    if platform == "shopify":
        if require_sync_flag and row.is_sync_to_shopify is not True:
            return None
    elif link.get("sync_enabled") is False:
        return None
    return link


def _outbound_row(
    anchor: Projection, platform: str, quantity: float, sku_anchor_count: int
) -> dict:
    from celerp.connectors.product_links import external_link_for_state
    st = anchor.state or {}
    if normalize_sku(st.get("sku")) and sku_anchor_count > 1:
        raise ValueError(
            f"SKU {st.get('sku')!r} matches multiple catalog product anchors"
        )
    return {
        "entity_id": anchor.entity_id,
        "sku": st.get("sku"),
        "name": st.get("name"),
        "description": st.get("description"),
        "sale_price": st.get("sale_price", st.get("retail_price")),
        "quantity": quantity,
        "files": st.get("files") or [],
        "inventory_type": st.get("inventory_type", "stocked"),
        "sell_by": st.get("sell_by"),
        "external_link": external_link_for_state(st, platform),
        **_external_ids(platform, st),
    }


def _outbound_totals(
    rows: list[Projection],
) -> tuple[dict[str, tuple[str, str]], dict[tuple[str, str], float], dict[str, int]]:
    """Family keys, sellable quantity per family and product anchors per SKU."""
    from celerp_inventory.projections import is_item_available

    roots_by_sku: dict[str, int] = {}
    family_keys = _family_keys(rows)
    sellable_by_family: dict[tuple[str, str], float] = {}
    for r in rows:
        st = r.state or {}
        sku_key = normalize_sku(st.get("sku"))
        if sku_key and _is_product_anchor_state(st):
            roots_by_sku[sku_key] = roots_by_sku.get(sku_key, 0) + 1
        family_key = family_keys.get(r.entity_id)
        if family_key and is_item_available(st):
            sellable_by_family[family_key] = (
                sellable_by_family.get(family_key, 0.0)
                + float(st.get("quantity") or 0)
            )
    return family_keys, sellable_by_family, roots_by_sku


async def sellable_quantities(session: AsyncSession, company_id) -> dict[str, float]:
    """Each item's sellable quantity as the stock push sends it: its catalog family's total."""
    rows = list((await session.execute(select(Projection).where(
        Projection.company_id == uuid.UUID(str(company_id)), Projection.entity_type == "item",
    ))).scalars().all())
    family_keys, sellable_by_family, _ = _outbound_totals(rows)
    return {r.entity_id: sellable_by_family.get(family_keys.get(r.entity_id), 0.0) for r in rows}


def _outbound_rows(
    rows: list[Projection], anchors: list[Projection], platform: str
) -> list[dict]:
    family_keys, sellable_by_family, roots_by_sku = _outbound_totals(rows)
    return [
        _outbound_row(
            r, platform,
            sellable_by_family.get(family_keys.get(r.entity_id), 0.0),
            roots_by_sku.get(normalize_sku((r.state or {}).get("sku")), 0),
        )
        for r in anchors
    ]


async def _items_with_external_id(
    company_id: str,
    platform: str,
    require_sync_flag: bool = False,
    *,
    inventory_only: bool = False,
) -> list[dict]:
    """Return one outbound row per linked external product identity."""
    from celerp.db import SessionLocal as AsyncSessionLocal

    cid = uuid.UUID(str(company_id))
    async with AsyncSessionLocal() as session:
        rows = (await session.execute(
            select(Projection).where(
                Projection.company_id == cid,
                Projection.entity_type == "item",
            )
        )).scalars().all()

    grouped: dict[tuple[str, str | None], list[Projection]] = {}
    for r in rows:
        link = _outbound_link(
            r, platform,
            require_sync_flag=require_sync_flag, inventory_only=inventory_only,
        )
        if link is not None:
            grouped.setdefault(external_identity_key(platform, link), []).append(r)
    anchors = [
        _choose_outbound_anchor(candidates, platform)
        for candidates in grouped.values()
    ]
    return _outbound_rows(list(rows), anchors, platform)


async def list_item_for_external_identity(
    company_id: str, platform: str, product_id: str, variation_id: str | None
) -> list[dict]:
    """The inventory outbound row for one external product identity, loading
    only the rows that carry the identity and the anchor's catalog family."""
    from celerp.connectors.product_links import external_link_for_state
    from celerp.db import SessionLocal as AsyncSessionLocal

    cid = uuid.UUID(str(company_id))
    async with AsyncSessionLocal() as session:
        candidates = [
            r for r in (await session.execute(
                _external_identity_candidates(cid, platform, str(product_id))
            )).scalars().all()
            if _outbound_link(
                r, platform,
                require_sync_flag=(platform == "shopify"), inventory_only=True,
            ) is not None
            and _same_external_identity(
                platform, external_link_for_state(r.state or {}, platform),
                str(product_id), variation_id,
            )
        ]
        if not candidates:
            return []
        anchor = _choose_outbound_anchor(candidates, platform)
        rows = await _catalog_family_candidates(session, cid, anchor)
    return _outbound_rows(rows, [anchor], platform)


async def list_items_with_external_id(company_id: str, platform: str) -> list[dict]:
    """Items currently enabled for outbound synchronization with platform."""
    return await _items_with_external_id(
        company_id, platform, require_sync_flag=(platform == "shopify"),
        inventory_only=True,
    )


async def list_items_modified_since_last_sync(company_id: str, platform: str) -> list[dict]:
    """Outbound product rows; failed idempotent writes retry on reconciliation."""
    return await _items_with_external_id(
        company_id, platform, require_sync_flag=(platform == "shopify")
    )


async def update_item_from_connector(session: AsyncSession, entity_id: str, data: dict, idempotency_key: str,
                                 *, company_id) -> bool:
    """Apply a changed connector re-import to the item it created, as an edit: only the
    fields that differ, a new SKU handled like a SKU edit, and a cost change restated
    with its consequences. An item erased meanwhile is not recreated (404). Returns
    False when nothing differs, or when the item was moved to Deleted: the sync leaves it
    there, and Restore is the one way back."""
    cid = uuid.UUID(str(company_id))
    # The company lock comes before the item's row lock, as every stock writer takes them:
    # a sync that lowers the quantity is judged against what invoices hold under it.
    row = (await lock_projections(session, cid, [entity_id])).get(entity_id)
    if row is None:
        raise HTTPException(status_code=404, detail=t("inventory.err_item_not_found_2"))
    state = row.state or {}
    if is_deleted(state):
        return False
    current = {**state, "cost_price": _connector_unit_cost(state)}
    fields_changed = {key: {"old": current.get(key), "new": value}
                      for key, value in data.items() if current.get(key) != value}
    if not fields_changed:
        return False
    if "quantity" in fields_changed and "cost_price" in data:
        # A changed quantity restates the unit cost against it.
        fields_changed["cost_price"] = {"old": current.get("cost_price"), "new": data["cost_price"]}
    if "sku" in fields_changed and normalize_sku(state.get("sku")) != normalize_sku(data["sku"]):
        await stamp_catalog_family_members(session, cid, entity_id, source="connector")
    event = dict(event_type="item.updated", data={"fields_changed": fields_changed}, actor_id=None,
                 source="connector", idempotency_key=idempotency_key)
    if COST_ITEM_KEYS & set(fields_changed):
        await restate_item_cost(session, cid, entity_id, **event)
    else:
        await emit_event(session, preserve_external_code_conflicts=True, company_id=cid, entity_id=entity_id,
                         entity_type="item", location_id=None, metadata_={}, **event)
    return True


def _reported_quantity(item) -> float | None:
    """The quantity a connector record reports, or None when it reports none. An
    ``ItemCreate`` fills an unsent quantity with 0, so on one only a quantity the platform
    actually sent counts; a reported zero is a change like any other."""
    if isinstance(item, BaseModel) and "quantity" not in item.model_fields_set:
        return None
    return item.quantity


async def upsert_from_connector(
    company_id: str, item, *, record: "ExternalImportRecord | None" = None,
    opening_operation: str | None = None,
) -> str:
    """
    Create or update an item from a connector payload. Returns the write outcome:
    "created", "updated", or "noop" (this exact content was already applied, or the user
    erased the item here or moved it to Deleted).

    `item` must have: sku, name, idempotency_key (stable per external item).
    Optional: sale_price, quantity, cost_price, description.

    Uses a fresh DB session so the connector does not need to manage
    session lifecycle. Idempotency is enforced at the ledger level. A created item is
    added to ``record``, its opening stock booked under ``opening_operation`` when given
    (a first sync's import batch).
    """
    from celerp.db import SessionLocal as AsyncSessionLocal
    from celerp.events.engine import connector_upsert

    idem_key = item.idempotency_key
    if not idem_key:
        raise ValueError("idempotency_key required for connector upserts")

    data = {
        "sku": item.sku,
        "name": item.name,
    }
    if item.sale_price is not None:
        data["sale_price"] = item.sale_price
        data["retail_price"] = item.sale_price   # canonical selling-price field
    quantity = _reported_quantity(item)
    if quantity is not None:
        data["quantity"] = quantity
    if getattr(item, "cost_price", None) is not None:
        data["cost_price"] = item.cost_price     # else margin/COGS/valuation read zero cost
    if getattr(item, "description", None):
        data["description"] = item.description
    price_keys_in(data)  # the one gate every item writer passes: each price or cost is held to money's storage check

    async with AsyncSessionLocal() as session:
        if record is not None:
            await record.hold(session)
        # An item the user erased stays erased; the platform still holding it changes nothing.
        if erased_from_connector(await current_settings(session, company_id), idem_key):
            return "noop"
        # Derived price lists are computed from the base at read time; a store-synced price
        # must not be stored under a derived key (it would be masked on every read, then
        # resurface as a stale manual price if the factor is ever removed).
        from celerp.services.pricing import derived_price_keys, get_price_config
        derived = derived_price_keys((await get_price_config(session, company_id))[0])
        for key in derived:
            data.pop(key, None)
        # An item with a cost is stock held on the accounting system's books: it arrives
        # as a draft, and making it available books its value here. Without a cost there
        # is nothing to book, so it arrives available on the opening inventory account.
        has_cost = bool(data.get("cost_price"))
        outcome = await connector_upsert(
            session, company_id=company_id, entity_type="item",
            event_type="item.created", idem_key=idem_key, data=data,
            on_create={"status": "draft" if has_cost else "available"}, origin=None,
            update=functools.partial(update_item_from_connector, company_id=company_id),
        )
        entity_id = connector_item_id(idem_key)
        if outcome == "created" and not has_cost:
            await recognize_opening_lots(session, uuid.UUID(str(company_id)), [entity_id], None,
                                         opening_operation or f"connector:{idem_key}")
        if outcome == "created" and record is not None:
            from celerp.models.ledger import LedgerEntry
            created_key = await session.scalar(select(LedgerEntry.idempotency_key).where(
                LedgerEntry.company_id == uuid.UUID(str(company_id)),
                LedgerEntry.entity_id == entity_id, LedgerEntry.event_type == "item.created"))
            await record.attribute(session, created=(entity_id, created_key))
        await session.commit()
        return outcome


def connector_item_id(idem_key: str) -> str:
    """The item a connector's record lands on, from the record's idempotency key."""
    return f"item:{idem_key}"


def _connector_unit_cost(state: dict):
    """The unit cost an item shows, as a connector reports it (stored as cost_total)."""
    qty = float(state.get("quantity") or 0)
    if state.get("cost_total") is not None and qty:
        return round_basis(to_decimal(state["cost_total"]) / to_decimal(qty), refuse=False)
    return state.get("cost_price")


# ---------------------------------------------------------------------------
# Semantic catalog import
# ---------------------------------------------------------------------------
#
# One writer, three transports: the browser CSV importer (POST /import/rows),
# the agent commit (POST /import/commit), and the raw event batch
# (POST /import/batch) all converge on write_import_batch below. The business
# transformation (location resolution, unit canonicalization, quantity/rate
# derivation, dynamic attributes, idempotency) lives in build_import_records so
# it is applied identically no matter which transport delivered the rows.


class ImportRecord(BaseModel):
    entity_id: str
    event_type: str
    data: dict
    source: str
    idempotency_key: str
    source_ts: str | None = None
    source_revision: SourceRevision = None  # a connected company's records only
    confirm_value_jump: bool = False  # the person confirmed a cost that moves the value 1,000 times


class BatchImportResult(_BatchImportResult):
    batch_id: str | None = None
    # Rows an earlier run of this same import already wrote; nothing was duplicated.
    already_imported: int = 0
    # The import's Import History entry can be undone (ImportBatch.reversible).
    reversible: bool = False


class BatchImportRequest(BaseModel):
    records: list[ImportRecord] = Field(..., max_length=500)
    filename: str | None = None
    upsert: bool = False


# Row keys the importer reads as item fields although the item model does not
# keep them top-level: ``qty`` is read as the quantity, a carat weight becomes
# the weight, and the pieces count is written through the item's own pieces handling.
_IMPORT_ROW_KEYS: frozenset[str] = frozenset({"qty", "weight_ct", "pieces"})


def is_item_field_key(key: str) -> bool:
    """True when an import row key names an item field rather than a custom attribute.

    Exactly the keys the importer reads as item fields, so it is also the set a
    custom attribute name may not take on any import transport.
    """
    return (
        is_core_item_key(key) or key in _IMPORT_ROW_KEYS
        or key.endswith(("_price" + PRICE_BASIS_SUFFIX, "_price" + PRICE_CURRENCY_SUFFIX, "_price_total" + PRICE_CURRENCY_SUFFIX))
    )

# Max distinct values before an attribute column is treated as free-text instead
# of a select field when a schema is inferred from the import.
_DROPDOWN_THRESHOLD = 30


async def company_category_keys(session: AsyncSession, company_id, company_settings: dict) -> set[str]:
    """Every category a company has: the ones in its category settings and the ones
    only its items carry."""
    category = Projection.state["category"].as_string()
    carried = (await session.execute(
        select(category).distinct().where(Projection.company_id == company_id, Projection.entity_type == "item")
    )).scalars()
    return {k.strip() for k in (*(company_settings.get("category_schemas") or {}), *carried) if k and k.strip()}


def resolve_import_category(value: str, category_keys, display_names: dict) -> tuple[str, str | None]:
    """Resolve a source category to the company's canonical category key.

    Returns ``(category, error)``. An exact key wins, then a unique case-insensitive
    key, then a unique case-insensitive display label in any UI language. Names
    compare in Unicode NFC, so a decomposed "ä" matches a composed one. Several
    candidates are an error rather than a guess; an unknown value is kept as a
    custom category.
    """
    value = unicodedata.normalize("NFC", str(value or "")).strip()
    if not value:
        return "", None
    keys = set(category_keys) | set(display_names)
    if value in keys:
        return value, None
    folded = value.casefold()
    for candidates in (
        sorted(k for k in keys if k.casefold() == folded),
        sorted(k for k in keys if any(
            unicodedata.normalize("NFC", label).strip().casefold() == folded for label in category_label_everywhere(k, display_names.get(k) or None)
        )),
    ):
        if len(candidates) == 1:
            return candidates[0], None
        if candidates:
            return value, f"Category '{value}' matches several categories: {', '.join(candidates)}"
    return value, None


# Source header words that name a weight unit, and the canonical unit they mean.
# Recognised only when the header says nothing else, so an unfamiliar header
# never invents a unit.
_WEIGHT_UNIT_WORDS: dict[str, str] = {
    "ct": "carat", "cts": "carat", "carat": "carat", "carats": "carat",
    "g": "gram", "gr": "gram", "gram": "gram", "grams": "gram",
    "kg": "kg", "kgs": "kg", "kilogram": "kg", "kilograms": "kg",
    "oz": "oz", "ounce": "oz", "ounces": "oz",
    "lb": "lb", "lbs": "lb", "pound": "lb", "pounds": "lb",
}
_BASIS_UNIT_WORDS: dict[str, str] = {
    **_WEIGHT_UNIT_WORDS,
    "pc": "piece", "pcs": "piece", "piece": "piece", "pieces": "piece", "each": "piece", "ea": "piece",
}
# Row key carrying the unit a mapped source price is quoted per, e.g.
# ``retail_price_basis``; the importer accepts the price only for items sold by it.
PRICE_BASIS_SUFFIX = "_basis"
# Row key carrying the currency a price column's header states, e.g.
# ``retail_price_currency``. A cell written with a symbol several currencies
# share (``$12``) is read in that currency only when the header proves it.
PRICE_CURRENCY_SUFFIX = "_currency"

# Unit words a file uses for a unit the company keeps under another name. Each
# resolves only to a configured unit; ``pack``, ``set`` and ``box`` are units of
# their own and are never read as pieces.
_UNIT_ALIASES: dict[str, str] = {
    **_BASIS_UNIT_WORDS,
    "ชิ้น": "piece", "อัน": "piece",
    "l": "liter", "litre": "liter", "litres": "liter", "liters": "liter",
    "m": "meter", "metre": "meter", "metres": "meter", "meters": "meter",
}


def _unit_word(value: str) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip().casefold()


def import_unit_lookup(units: list[dict]) -> dict[str, str]:
    """``{written unit: configured unit name}`` for reading units from a file.

    A configured name matches in any case; an alias matches only when the unit
    it means is configured, and never shadows a configured name. Nothing here
    converts between units.
    """
    names = {u["name"] for u in units}
    lookup = {_unit_word(alias): unit for alias, unit in _UNIT_ALIASES.items() if unit in names}
    lookup.update({_unit_word(name): name for name in names})
    return lookup


def weight_unit_from_header(header: str, target: str) -> str | None:
    """The canonical weight unit a source header names for a weight ``target``.

    ``weight_ct`` and ``Grams`` name units for ``weight``; ``Gross weight g`` names
    one for ``gross_weight``. A header with any other word names no unit.
    """
    skip = {"weight", "wt"} | ({"gross"} if target == "gross_weight" else set())
    words = [w for w in re.findall(r"[a-z]+", header.lower()) if w not in skip]
    return _WEIGHT_UNIT_WORDS.get(words[0]) if len(words) == 1 else None


# ISO codes that are also ordinary English words. In a header they mean a
# currency only when written as a code: in brackets, joined by an underscore, or
# right after price/cost. "Top price" names no currency.
_PLAIN_WORD_CURRENCIES = frozenset({
    "all", "bob", "cop", "cup", "gel", "mad", "mop", "pen", "rub", "sos", "top", "try",
})
# Currency symbols that name exactly one currency. Any other currency symbol
# ($, ¥, £, ...) is shared by several currencies and must be stated as a code.
_CURRENCY_SYMBOLS: dict[str, str] = {
    "€": "EUR", "฿": "THB", "₹": "INR", "₩": "KRW", "₫": "VND", "₱": "PHP",
    "₺": "TRY", "₽": "RUB", "₪": "ILS", "₦": "NGN", "₴": "UAH",
}
_PRICE_WORDS = frozenset({"price", "cost"})


def _header_currencies(header: str) -> list[str]:
    """Every ISO currency code a header states, in any case and anywhere in it."""
    words = re.findall(r"[A-Za-z]+", header)
    codes: list[str] = []
    for i, word in enumerate(words):
        code = word.upper()
        if len(word) != 3 or code not in KNOWN_CURRENCY_CODES:
            continue
        if word.lower() in _PLAIN_WORD_CURRENCIES and not (
            re.search(rf"[(\[]\s*{word}\s*[)\]]", header)
            or re.search(rf"(?<=_){word}(?![A-Za-z])|(?<![A-Za-z]){word}(?=_)", header)
            or (i > 0 and words[i - 1].lower() in _PRICE_WORDS)
        ):
            continue
        codes.append(code)
    return codes


def _header_currency_error(header: str, currency: str) -> tuple[str, str] | None:
    """``(code, message)`` when a price header states a currency the import cannot honour.

    An ISO code other than the company currency is a mismatch. Without a code, a
    symbol naming one currency is read as that currency, and a symbol several
    currencies share is ambiguous. The importer never converts a price.
    """
    codes = _header_currencies(header)
    if not codes:
        symbols = [ch for ch in header if unicodedata.category(ch) == "Sc"]
        shared = [ch for ch in symbols if ch not in _CURRENCY_SYMBOLS]
        if shared:
            return "price_currency_ambiguous", (
                f"Column '{header}' uses the symbol {shared[0]}, which several currencies share; "
                f"state the currency code in the header, for example ({currency})"
            )
        codes = [_CURRENCY_SYMBOLS[ch] for ch in symbols]
    foreign = next((code for code in codes if code != currency), None)
    if foreign:
        return "price_currency_mismatch", (
            f"Column '{header}' is priced in {foreign} but the company currency is {currency}"
        )
    return None


def _header_basis(header: str) -> str | None:
    """The unit a price header is quoted per, written as ``/basis`` or ``per basis``.

    Returns the canonical unit, the raw word for a basis Celerp has no unit for
    (``box``, ``dozen``, ``100g``), or None when the header states no basis
    (``per unit`` is the normal meaning). Underscores and hyphens separate words
    like spaces, so ``Price_per_box`` and ``price-per-box`` read as ``price per box``.
    """
    lower = re.sub(r"[_-]+", " ", header.lower())
    match = re.search(r"/\s*([a-z0-9.]+)", lower) or re.search(r"\bper\s+([a-z0-9.]+)", lower)
    if not match or match.group(1) == "unit":
        return None
    return _BASIS_UNIT_WORDS.get(match.group(1), match.group(1))


_WEIGHT_TARGETS = ("weight", "gross_weight")


@dataclass
class SourceSemantics:
    errors: list[dict]              # {"row": 0, "field": source column, "code", "message"}
    weight_units: dict[str, str]    # weight target -> unit its header names, when no unit column is mapped
    price_basis: dict[str, str]     # price target -> unit its source column is quoted per
    price_currency: dict[str, str]  # price target -> the company currency its header states


def source_header_semantics(mapping: dict[str, str], currency: str) -> SourceSemantics:
    """Read what source headers say that their values alone do not.

    Shared by the browser mapping step and the file preview so a header means the
    same thing on every transport. A foreign or ambiguous currency, a total mapped
    as a unit price, or a basis Celerp cannot check is an error: the importer
    never strips the annotation and imports the bare number. ``mapping`` is
    ``{column: target}``.
    """
    errors: list[dict] = []
    price_basis: dict[str, str] = {}
    price_currency: dict[str, str] = {}
    targets = set(mapping.values())

    def _error(col: str, code: str, message: str) -> None:
        errors.append({"row": 0, "field": col, "code": code, "message": message})

    for col, target in mapping.items():
        is_total = target.endswith("_price_total")
        if not (is_total or target.endswith("_price")):
            continue
        currency_error = _header_currency_error(col, currency)
        if currency_error:
            _error(col, *currency_error)
            continue
        if _header_currencies(col) or any(unicodedata.category(ch) == "Sc" for ch in col):
            price_currency[target] = currency
        basis = _header_basis(col)
        if basis and (is_total or basis not in _BASIS_UNIT_WORDS.values()):
            _error(col, "price_basis_unsupported",
                   f"Column '{col}' is priced per {basis}, which cannot be imported as {target}")
        elif basis:
            price_basis[target] = basis
        elif not is_total and "total" in re.findall(r"[a-z]+", col.lower()):
            _error(col, "price_total_as_unit",
                   f"Column '{col}' is a total; map it to {target}_total instead of {target}")

    weight_units: dict[str, str] = {}
    for target in _WEIGHT_TARGETS:
        sources = [col for col, mapped in mapping.items() if mapped == target]
        unit = weight_unit_from_header(sources[0], target) if len(sources) == 1 else None
        if unit and f"{target}_unit" not in targets:
            weight_units[target] = unit
    return SourceSemantics(errors=errors, weight_units=weight_units, price_basis=price_basis,
                           price_currency=price_currency)


def apply_source_semantics(rows: list[dict], semantics: SourceSemantics) -> list[dict]:
    """Carry header meaning onto mapped rows: each weight unit, price basis and price currency."""
    out: list[dict] = []
    for row in rows:
        row = dict(row)
        for target, unit in semantics.weight_units.items():
            if str(row.get(target) or "").strip():
                row[f"{target}_unit"] = unit
        for target, basis in semantics.price_basis.items():
            row[target + PRICE_BASIS_SUFFIX] = basis
        for target, currency in semantics.price_currency.items():
            row[target + PRICE_CURRENCY_SUFFIX] = currency
        out.append(row)
    return out


def import_price(text: str) -> float:
    """A price cell's figure read through money's one reader (money.money_number; text that is no
    money number raises ValueError), held to money's storage check (to_stored_float): a figure
    past the books' bound is refused naming it at its cell, as one no float keeps exactly is,
    never later as a worked-out amount without its row."""
    number = money_number(text)
    if number is None:
        raise ValueError(f"{text!r} is not a number")
    return to_stored_float(number, shown=text.strip())


def parse_import_money(value, currency: str, *, stated_currency: str | None = None) -> tuple[float | None, str | None]:
    """``(amount, error code)`` for a price cell, read in the company currency.

    A plain number is read as it is (``import_price``). Otherwise the cell may
    carry the company currency's code or its own symbol and comma grouping:
    ``฿65.00``, ``฿ 85`` and ``1,250 THB`` are 65, 85 and 1250 for a THB company.
    Another currency's code or symbol is ``price_currency_mismatch``; a symbol
    several currencies share (``$``) is ``price_currency_ambiguous`` unless the
    column's header states the currency (``stated_currency``). Anything else is
    ``invalid_value``. Nothing is converted. A figure no float keeps exactly or past the
    books' bound raises money's refusal naming it (``import_price``).
    """
    text = str(value if value is not None else "").strip()
    if not text:
        return None, None
    try:
        return import_price(text), None
    except ValueError:
        pass
    symbols = [ch for ch in text if unicodedata.category(ch) == "Sc"]
    codes = re.findall(r"[A-Za-z]+", text)
    number = money_number(re.sub(r"[A-Za-z]+", "", "".join(ch for ch in text if ch not in symbols)))
    if len(symbols) + len(codes) != 1 or number is None:
        return None, "invalid_value"
    if codes:
        code = codes[0].upper()
        if code not in KNOWN_CURRENCY_CODES:
            return None, "invalid_value"
    else:
        code = _CURRENCY_SYMBOLS.get(symbols[0]) or (stated_currency if stated_currency == currency else None)
        if code is None:
            return None, "price_currency_ambiguous"
    if code != currency:
        return None, "price_currency_mismatch"
    return import_price(str(number)), None


def _source_weight(row: dict, unit_canonical: dict[str, str]) -> tuple[float | None, str]:
    """The row's weight and its unit as written (canonical when known).

    ``weight_ct`` is a carat weight by name, so it carries its unit.
    """
    raw_unit = str(row.get("weight_unit", "") or "").strip()
    unit = unit_canonical.get(_unit_word(raw_unit)) or raw_unit
    weight = to_float(row.get("weight"), tolerant=True)
    if weight is None and to_float(row.get("weight_ct"), tolerant=True) is not None:
        return to_float(row.get("weight_ct"), tolerant=True), unit or "carat"
    return weight, unit


def _derive_import_qty(row: dict, sell_by: str, unit_map: dict[str, dict], unit_canonical: dict[str, str]) -> float | None:
    """The stock quantity an import row gives in ``sell_by``, the unit the item is left
    selling by, or None when the row carries no amount in that unit, so the item keeps the
    quantity it has. An explicit ``quantity`` or ``qty`` column is trusted unconditionally;
    else a piece count for a pieces unit, or for a weight unit the row's weight in that unit
    (under any alias). A weight in another unit is no amount in ``sell_by``: it reaches
    resolve_item_amounts, which refuses it unless it is the weight the lot keeps.
    """
    explicit = to_float(row.get("quantity"), tolerant=True) if "quantity" in row else to_float(row.get("qty"), tolerant=True)
    if explicit is not None:
        return explicit
    if is_pieces_unit(sell_by, unit_map):
        return to_float(row.get("pieces"), tolerant=True)
    if is_weight_unit(sell_by, unit_map):
        weight, unit = _source_weight(row, unit_canonical)
        return weight if unit == sell_by else None
    return None


# Row columns an item's amount is read from, in the order _derive_import_qty reads them.
_AMOUNT_SOURCE_KEYS = ("quantity", "qty", "pieces", "weight", "weight_ct")


def _amount_errors(row: dict, qty: float | None, sell_by: str, unit_map: dict[str, dict]) -> list[dict]:
    """The amount rules the writer enforces, as row errors: no negative amount,
    and a written quantity (``qty``) no finer than its selling unit allows."""
    errors = [
        {"field": key, "code": "negative_value", "message": f"{key} cannot be negative"}
        for key in (*_AMOUNT_SOURCE_KEYS, "gross_weight")
        if (value := to_float(row.get(key), tolerant=True)) is not None and value < 0
    ]
    if (
        errors or qty is None or not math.isfinite(qty)
        or sell_by in SERVICE_SELL_BY or sell_by not in unit_map
    ):
        return errors
    decimals = unit_map[sell_by]["decimals"]
    if exceeds_precision(qty, decimals):
        field = next((k for k in _AMOUNT_SOURCE_KEYS if to_float(row.get(k), tolerant=True) is not None), "quantity")
        errors.append({
            "field": field, "code": "quantity_precision",
            "message": f"{field} {qty:g} allows {decimals} decimal places for {sell_by}",
        })
    return errors


def _collect_category_attributes(rows: list[dict]) -> dict[str, dict[str, list[str]]]:
    """Return {category: {col: [distinct_values]}} for all attribute columns."""
    result: dict[str, dict[str, list[str]]] = {}
    for row in rows:
        cat = str(row.get("category", "") or "").strip() or "_uncategorized"
        if cat not in result:
            result[cat] = {}
        for k, v in row.items():
            if is_item_field_key(k):
                continue
            v_str = str(v).strip() if v is not None else ""
            if not v_str:
                continue
            if k not in result[cat]:
                result[cat][k] = []
            if v_str not in result[cat][k]:
                result[cat][k].append(v_str)
    return result


def _infer_category_schemas(cat_attr_values: dict[str, dict[str, list[str]]]) -> dict[str, list[dict]]:
    """Convert collected attribute values into schema field definitions."""
    schemas: dict[str, list[dict]] = {}
    for cat, cols in cat_attr_values.items():
        if cat == "_uncategorized":
            continue
        fields = []
        for key, distinct_vals in cols.items():
            if len(distinct_vals) <= _DROPDOWN_THRESHOLD:
                ftype = "select"
                options = sorted(distinct_vals)
            else:
                ftype = "text"
                options = []
            fields.append({
                "key": key,
                "label": key.replace("_", " ").title(),
                "type": ftype,
                "options": options,
            })
        if fields:
            schemas[cat] = fields
    return schemas


# Item import columns, single-sourced here for every transport (the browser
# mapping UI and the agent preview/commit routes). Price columns are dynamic:
# one unit-price column per importable price list, plus a virtual "_total"
# column that back-calculates the unit price at confirm time.
ITEM_IMPORT_BASE_COLS = ["sku", "name", "sell_by", "category", "quantity"]
ITEM_IMPORT_TAIL_COLS = [
    "weight", "weight_unit", "gross_weight", "gross_weight_unit", "pieces",
    "barcode", "hs_code", "purchase_sku", "purchase_name", "purchase_unit",
    "purchase_conversion_factor", "inventory_type", "gtin", "rfid_epc",
    "short_description", "description", "notes", "location_name", "default_sell_qty",
]
# Numeric row keys: each must hold a finite number. ``qty`` and ``weight_ct`` are
# not offered as mapping targets but are read as the quantity and the weight.
_ITEM_IMPORT_NUMBER_KEYS = ("quantity", "qty", "weight", "weight_ct", "gross_weight", "pieces", "purchase_conversion_factor")

VALID_INVENTORY_TYPES: frozenset[str] = frozenset({"stocked", "component", "non_stocked", "service", "freight"})


def inventory_type_refused() -> dict:
    """The refusal for an inventory type that is not one of VALID_INVENTORY_TYPES."""
    return refusal("inventory.err_inventory_type", "Choose what kind of item this is: stocked inventory, "
                   "non-stocked inventory, component, service or freight.")


def _unsupported_item_field_errors(spec: CsvImportSpec, row: dict) -> list[dict]:
    """An error for each item field with a value on the row that import cannot set.

    Import sets the spec's columns, the row keys it reads (``qty``, ``weight_ct``,
    ``pieces``) and the price basis of each price column. A price key naming no
    importable price list is an unknown target; any other item field is refused
    by name. Neither is written or stored as a custom attribute.
    """
    importable = {
        *spec.cols, *_IMPORT_ROW_KEYS,
        *(col + PRICE_BASIS_SUFFIX for col in spec.cols if col.endswith("_price")),
        *(col + PRICE_CURRENCY_SUFFIX for col in spec.cols if col.endswith(PRICE_SUFFIXES)),
    }
    errors = []
    for key, value in row.items():
        if not is_item_field_key(key) or key in importable or not str(value if value is not None else "").strip():
            continue
        if key.endswith(("_price", "_price_total", "_price" + PRICE_BASIS_SUFFIX, PRICE_CURRENCY_SUFFIX)):
            errors.append({"field": key, "code": "unknown_target",
                           "message": f"{key} is not a price list of this company; remove the column"})
        else:
            errors.append({"field": key, "code": "reserved_field_unsupported",
                           "message": f"{key} is an item field that import cannot set; remove the column"})
    return errors


_ITEM_CODE_CHECKS = (
    ("sku", validate_sku, "invalid_sku"),
    ("barcode", validate_barcode, "invalid_barcode"),
    ("gtin", validate_gtin, "invalid_value"),
    ("rfid_epc", validate_rfid_epc, "invalid_value"),
)


def _item_code_error(row: dict) -> dict | None:
    """The first invalid inventory type or identifier code on the row, as a row error."""
    inventory_type = str(row.get("inventory_type") or "").strip()
    if inventory_type and inventory_type not in VALID_INVENTORY_TYPES:
        return {"field": "inventory_type", "code": "invalid_value", **inventory_type_refused()}
    for field, validate, code in _ITEM_CODE_CHECKS:
        try:
            validate(str(row.get(field) or "").strip())
        except Refused as exc:
            return {"field": field, "code": code, **exc.detail}
    return None


def importable_price_lists(price_lists: list[dict]) -> list[dict]:
    """Price lists whose values can be imported. Derived lists are computed from
    the base price list at read time, so the mapper never offers their columns."""
    return [pl for pl in price_lists if pl.get("name") and not is_derived(pl)]


def build_item_import_spec(price_lists: list[dict]) -> CsvImportSpec:
    """Build the item import spec with dynamic price columns from the company's
    price lists. Shared by the browser mapper and the agent preview/commit."""
    price_cols = [price_key(pl["name"]) for pl in importable_price_lists(price_lists)]
    price_total_cols = [f"{col}_total" for col in price_cols]
    type_map = {**{col: finite_float for col in _ITEM_IMPORT_NUMBER_KEYS},
                **{col: import_price for col in (*price_cols, *price_total_cols)}}
    return CsvImportSpec(
        cols=ITEM_IMPORT_BASE_COLS + price_cols + price_total_cols + ITEM_IMPORT_TAIL_COLS,
        # sell_by may come from the category's default unit, so it is checked
        # after resolution by build_import_records, not as a mapped column.
        required={"name"},
        type_map=type_map,
        # An item's status is set by what happens to it (sold, reserved, consigned), so a
        # file's status column is skipped unless the user maps it.
        skip_cols=SYSTEM_SKIP_COLS | {"status"},
    )


def item_price_mutex_groups(price_lists: list[dict]) -> list[list[str]]:
    """Target groups a mapping may use at most one of: a price list's unit price
    and its total, which would otherwise both claim the same stored price."""
    return [[key, f"{key}_total"] for key in (price_key(pl["name"]) for pl in importable_price_lists(price_lists))]


@dataclass
class ImportBuild:
    records: list[dict]              # ImportRecord-shaped dicts ready for the committer
    record_rows: list[int]           # the 1-based input row of each record
    errors: list[dict]              # {"row", "field", "code", "message"}
    locations_to_create: list[str]
    rows: list[dict]                # input rows with each category resolved to its canonical key
    cost_refused: set[tuple[int, str]]  # (row, cost column) of each cost cell refused unread


def import_created_item_id(company_id, key: str) -> str:
    """Deterministic entity id of the item a create row makes under its retry key."""
    return f"item:{uuid.uuid5(uuid.NAMESPACE_URL, f'{company_id}:{key}')}"


async def build_import_records(
    session: AsyncSession,
    company_id,
    rows: list[dict],
    *,
    upsert: bool,
    create_missing_locations: bool = False,
    can_change_costs: bool = False,
    create_key: str | None = None,
    skip: frozenset[int] = frozenset(),
) -> ImportBuild:
    """Transform mapped business rows into semantic item import records.

    Nothing is written. Retry identity and item identity are deliberately
    separate. Create rows get a per-import row key; upserts first resolve one
    existing item by physical barcode or an unambiguous SKU, then key the patch
    by its target and canonical content.

    Missing named locations are reported in ``locations_to_create`` and are
    accepted only when the caller is authorised to create company locations; a
    row naming one keeps ``location_id`` empty until import_items creates it.
    An upsert that omits ``location_name`` preserves the target location.

    Unless ``can_change_costs``, a row that updates an existing item and gives a
    cost is refused as soon as its target is found (view_inventory_costs), and
    its (row, cost column) pairs are reported in ``cost_refused``.

    ``create_key`` is the import's operation key. Items this same import created
    are never upsert targets, so an exact retry plans every row against the state
    before the import, exactly as the first attempt did.

    Rows numbered in ``skip`` (1-based) are the ones the user excluded: they are
    neither checked nor written, and every other row keeps its own number.

    Under the company lock (an import commit) the rows the plan depends on are
    pinned until that commit, in a stable order: the company's locations FOR
    SHARE and the upsert targets FOR UPDATE. A concurrent item edit or location
    change then waits for the import and lands on top of what it wrote, instead
    of slipping in between the plan and the write.
    """
    pin = holds_company_lock(session, company_id)
    loc_query = select(Location).where(Location.company_id == company_id).order_by(Location.id)
    if pin:
        loc_query = loc_query.with_for_update(read=True).execution_options(populate_existing=True)
    loc_rows = (await session.execute(loc_query)).scalars().all()
    location_map: dict[str, str] = {loc.name: str(loc.id) for loc in loc_rows}

    default_location_id: str | None = None
    if len(loc_rows) == 1:
        default_location_id = str(loc_rows[0].id)
    else:
        for loc in loc_rows:
            if loc.is_default:
                default_location_id = str(loc.id)
                break

    loc_names_needed: list[str] = []
    for n, row in enumerate(rows, start=1):
        name = str(row.get("location_name", "") or "").strip()
        if n not in skip and name and name not in location_map and name not in loc_names_needed:
            loc_names_needed.append(name)

    company = await session.get(Company, company_id)
    company_settings = (company.settings or {}) if company else {}
    currency = company_settings.get("currency") or "USD"
    category_keys = await company_category_keys(session, company_id, company_settings)
    category_names = dict(company_settings.get("category_display_names") or {})

    units = await get_company_units(session, company_id)
    unit_canonical = import_unit_lookup(units)
    unit_map = build_unit_map(units)

    # Resolve upsert targets once for the batch. Barcode is a physical-lot
    # identity, but older data and imports can leave one barcode on several items,
    # so every resolvable holder is kept and a shared barcode never picks one
    # arbitrarily. SKU is intentionally non-unique and is usable only when exactly
    # one current item has it.
    by_barcode: dict[str, list[Projection]] = {}
    by_sku: dict[str, list[Projection]] = {}
    own_ids = {
        import_created_item_id(company_id, f"{create_key}:row:{n}") for n in range(1, len(rows) + 1)
    } if create_key else set()
    if upsert:
        barcodes = {str(r.get("barcode") or "").strip() for r in rows} - {""}
        skus = {str(r.get("sku") or "").strip() for r in rows} - {""}
        predicates = []
        if barcodes:
            predicates.append(Projection.state["barcode"].as_string().in_(barcodes))
        if skus:
            predicates.append(Projection.state["sku"].as_string().in_(skus))
        if predicates:
            match_query = select(Projection).where(
                Projection.company_id == company_id,
                Projection.entity_type == "item",
                or_(*predicates),
            ).order_by(Projection.entity_id)
            if pin:
                match_query = match_query.with_for_update().execution_options(populate_existing=True)
            matches = (await session.execute(match_query)).scalars().all()
            for proj in matches:
                if proj.entity_id in own_ids:
                    continue
                state = proj.state or {}
                barcode = str(state.get("barcode") or "").strip()
                sku = str(state.get("sku") or "").strip()
                status = str(state.get("status") or "").lower()
                if barcode and status not in PHYSICAL_CODE_RESOLVE_EXCLUDED_STATUSES:
                    by_barcode.setdefault(barcode, []).append(proj)
                if sku:
                    by_sku.setdefault(sku, []).append(proj)

    def _has_value(row: dict, key: str) -> bool:
        return key in row and str(row.get(key) or "").strip() != ""

    records: list[dict] = []
    record_rows: list[int] = []
    errors: list[dict] = []
    cost_refused: set[tuple[int, str]] = set()
    resolved_rows: list[dict] = []
    for i, row in enumerate(rows):
        if i + 1 in skip:
            resolved_rows.append(row)
            continue
        category, category_error = resolve_import_category(row.get("category"), category_keys, category_names)
        row = {**row, "category": category} if category else row
        resolved_rows.append(row)
        if category_error:
            errors.append({"row": i + 1, "field": "category", "code": "category_ambiguous", "message": category_error})
            continue
        code_error = _item_code_error(row)
        if code_error:
            errors.append({"row": i + 1, **code_error})
            continue
        sku =str(row.get("sku", "") or "").strip()
        name = str(row.get("name", "") or "").strip()
        barcode = str(row.get("barcode", "") or "").strip()
        loc_name = str(row.get("location_name", "") or "").strip()

        target: Projection | None = None
        if upsert:
            barcode_holders = by_barcode.get(barcode, []) if barcode else []
            sku_matches = by_sku.get(sku, []) if sku else []
            if len(barcode_holders) > 1:
                # A shared barcode is usable only when the row's SKU picks out exactly
                # one of its holders.
                narrowed = [
                    p for p in barcode_holders
                    if sku and str((p.state or {}).get("sku") or "").strip() == sku
                ]
                if len(narrowed) != 1:
                    errors.append({
                        "row": i + 1,
                        "field": "barcode",
                        "code": "barcode_ambiguous",
                        "message": (
                            f"Barcode '{barcode}' is shared by {len(barcode_holders)} items; "
                            "include a SKU that identifies one of them"
                        ),
                    })
                    continue
                target = narrowed[0]
            elif barcode_holders:
                barcode_target = barcode_holders[0]
                if len(sku_matches) == 1 and sku_matches[0].entity_id != barcode_target.entity_id:
                    errors.append({
                        "row": i + 1,
                        "field": "sku",
                        "code": "sku_barcode_conflict",
                        "message": "SKU and barcode resolve to different existing items",
                    })
                    continue
                target = barcode_target
            elif len(sku_matches) == 1:
                target = sku_matches[0]
            elif len(sku_matches) > 1:
                errors.append({
                    "row": i + 1,
                    "field": "sku",
                    "code": "sku_ambiguous",
                    "message": f"SKU '{sku}' matches multiple lots; include a barcode to choose one",
                })
                continue

        if target is not None and not can_change_costs and (given := _cost_cells(row, sorted(COST_SCHEMA_KEYS))):
            errors.extend({"row": i + 1, **_permission_error(col, "view_inventory_costs")} for col in given)
            cost_refused.update((i + 1, col) for col in given)
            continue

        # Location is required for a new item. Upsert without an explicit location
        # preserves the target's current location rather than inventing a default.
        if loc_name:
            location_id = location_map.get(loc_name)
            missing_named_location = loc_name in loc_names_needed
            if not location_id and not (missing_named_location and create_missing_locations):
                errors.append({
                    "row": i + 1,
                    "field": "location_name",
                    "code": "location_create_denied",
                    "message": f"Location '{loc_name}' does not exist and your role cannot create locations",
                })
                continue
        elif target is not None:
            location_id = str(target.location_id) if target.location_id else None
        else:
            location_id = default_location_id
            if not location_id:
                errors.append({
                    "row": i + 1,
                    "field": "location_name",
                    "code": "location_unresolved",
                    "message": "No location resolved: add a location_name column or set a default location",
                })
                continue

        # A new item takes its category's defaults for the fields the row leaves
        # blank, as ordinary item creation does. A default weight unit names the
        # unit of a written weight and is never a conversion. Upserts keep the
        # target's own values for blank cells.
        defaults = category_item_defaults(category)
        stored = (target.state or {}) if target is not None else {}
        if target is None:
            row = {**row, **{
                field: value for field, value in defaults.items()
                if not _has_value(row, field)
                and (field != "weight_unit" or to_float(row.get("weight"), tolerant=True) is not None)
            }}
        sell_by = (
            unit_canonical.get(_unit_word(row.get("sell_by")))
            or str(row.get("sell_by", "") or "").strip()
            # A row with no sell unit leaves an upserted item selling by its own unit; only a
            # new item takes its category's default.
            or (str(stored.get("sell_by") or "") if target is not None else defaults.get("sell_by"))
            or ""
        )
        # The committer rejects these too; reporting them here keeps preview and
        # commit in agreement on every row.
        if target is None and not sell_by:
            errors.append({
                "row": i + 1,
                "field": "sell_by",
                "code": "sell_by_unresolved",
                "message": "No selling unit: add a sell_by value or use a category that has a default unit",
            })
            continue
        if (sell_by and unit_canonical and sell_by not in unit_canonical.values()
                and (target is None or _has_value(row, "sell_by"))):
            errors.append({
                "row": i + 1,
                "field": "sell_by",
                "code": "sell_by_invalid",
                "message": (
                    f"Unit '{sell_by}' is not one of the company's units; add it in "
                    "Settings > Units, or change the cell to a unit the company has"
                ),
            })
            continue
        # A mapped quantity column left blank is a missing value, not a zero: a
        # new item needs one, or the row excluded. With no quantity column mapped
        # an item may start at zero. An upsert keeps the current quantity.
        if target is None and ("quantity" in row or "qty" in row) and not any(
            _has_value(row, k) for k in _AMOUNT_SOURCE_KEYS
        ):
            errors.append({
                "row": i + 1, "field": "quantity" if "quantity" in row else "qty", "code": "quantity_blank",
                "message": "Quantity is blank; enter the quantity on hand, or exclude the row",
            })
            continue
        # A weight-sold item's weight is in its own weight unit when the row gives none.
        if stored.get("weight_unit") and stored.get("weight_unit") == sell_by \
                and _has_value(row, "weight") and not _has_value(row, "weight_unit"):
            row = {**row, "weight_unit": sell_by}
        # The row's amount is read in the unit the item is left selling by. An upsert row
        # with no amount in that unit (a piece count for a lot sold by weight) keeps the
        # stored quantity, as an item edit does; a new item without one starts at zero.
        qty = _derive_import_qty(row, sell_by, unit_map, unit_canonical)
        by_weight = is_weight_unit(sell_by, unit_map)
        # A new item has no weight unit of its own to read a weight with no unit in.
        row_weight, row_weight_unit = _source_weight(row, unit_canonical)
        if target is None and qty is None and by_weight and row_weight is not None and not row_weight_unit:
            errors.append({"row": i + 1, "field": "weight", "code": "weight_unit_unknown",
                           "message": f"Weight has no unit; add a quantity in {sell_by}"})
            continue
        amount_source = qty is not None
        # A price quoted per some unit is the item's unit price only when the item
        # sells by that unit; anything else would need a conversion Celerp does not make.
        basis_error = next((
            {
                "row": i + 1, "field": key[: -len(PRICE_BASIS_SUFFIX)], "code": "price_basis_mismatch",
                "message": (
                    f"{key[: -len(PRICE_BASIS_SUFFIX)]} is priced per {basis} "
                    f"but the item sells by {sell_by or 'no unit'}"
                ),
            }
            for key, basis in row.items()
            if key.endswith("_price" + PRICE_BASIS_SUFFIX)
            and to_float(row.get(key[: -len(PRICE_BASIS_SUFFIX)]), tolerant=True) is not None
            and (unit_canonical.get(_unit_word(basis)) or str(basis or "").strip()) != sell_by
        ), None)
        if basis_error:
            errors.append(basis_error)
            continue
        amount_errors = _amount_errors(row, qty, sell_by, unit_map)
        if amount_errors:
            errors.extend({"row": i + 1, **e} for e in amount_errors)
            continue
        # A mapped Default Sell Qty cell is written even when blank: a blank clears it.
        sell_qty = None
        if "default_sell_qty" in row:
            try:
                sell_qty = validate_default_sell_qty(row["default_sell_qty"], sell_by, unit_map)
            except HTTPException as exc:
                errors.append({"row": i + 1, "field": "default_sell_qty", "code": "invalid_value",
                               "message": exc.detail["message"]})
                continue

        def _flt(key: str, _row: dict = row) -> float | None:
            return to_float(_row.get(key), tolerant=True)

        attrs: dict = {}
        for key, value in row.items():
            if is_item_field_key(key):
                continue
            value_s = str(value).strip() if value is not None else ""
            if value_s:
                attrs[key] = value_s

        weight, weight_unit = _source_weight(row, unit_canonical)

        def _text(key: str, _row: dict = row) -> str | None:
            return str(_row.get(key, "") or "").strip() or None

        def _unit(key: str, _row: dict = row) -> str | None:
            raw = _text(key, _row)
            return unit_canonical.get(_unit_word(raw), raw) if raw else None

        data = {
            "sku": sku,
            "name": name,
            "quantity": qty,
            "category": category or None,
            "weight": weight,
            "weight_unit": weight_unit or None,
            "gross_weight": _flt("gross_weight"),
            "gross_weight_unit": _unit("gross_weight_unit"),
            "pieces": _flt("pieces"),
            "sell_by": sell_by or None,
            "barcode": barcode or None,
            "hs_code": _text("hs_code"),
            "short_description": _text("short_description"),
            "description": _text("description"),
            "notes": _text("notes"),
            "location_id": location_id,
            "attributes": attrs,
        }
        # Written only when the row gives them, so the item model's own defaults
        # (purchase unit from the selling unit, a factor of 1, a stocked item) apply.
        data.update({key: value for key, value in (
            ("purchase_sku", _text("purchase_sku")),
            ("purchase_name", _text("purchase_name")),
            ("purchase_unit", _unit("purchase_unit")),
            ("purchase_conversion_factor", _flt("purchase_conversion_factor")),
            ("inventory_type", _text("inventory_type")),
            ("gtin", _text("gtin")),
            ("rfid_epc", validate_rfid_epc(_text("rfid_epc"))),
            ("default_sell_qty", sell_qty),
        ) if value is not None})

        # The sell unit and quantity the row leaves the item with, resolved as an item edit
        # resolves them; an item sold by weight takes its weight and weight unit from them.
        # The weight and its unit are the row's as normalized (under any alias, weight_ct
        # included); an upsert's sell unit is sent only when the row names one.
        sent = {key: data[key] for key in ("sell_by", "weight", "weight_unit")
                if data.get(key) is not None and (target is None or key != "sell_by" or _has_value(row, key))}
        if amount_source:
            sent["quantity"] = qty
        try:
            amounts = resolve_item_amounts(stored, sent, unit_map)
        except HTTPException as exc:
            code = exc.detail["message_key"].rsplit(".", 1)[-1].removeprefix("err_")
            field = "sell_by" if code.startswith("switch_needs") else (exc.detail.get("params") or {}).get("field", "weight")
            errors.append({"row": i + 1, "field": field, "code": code, **exc.detail})
            continue
        amounts = amounts_to_write(stored, sent, amounts)
        data.update(amounts)

        # A total is divided by the quantity it covers: the quantity the row leaves the item
        # with. A total with no positive quantity, or next to its own unit price, has no one meaning.
        price_qty = to_float(amounts.get("quantity", stored.get("quantity")), tolerant=True) or 0.0

        price_errors: list[dict] = []
        for col_key in row:
            if col_key.endswith("_price") and _flt(col_key) is not None:
                data[col_key] = await _row_money(col_key, lambda: import_price(str(row[col_key])), price_errors, row=i + 1)
            elif col_key.endswith("_price_total") and _flt(col_key) is not None:
                unit_key = col_key[: -len("_total")]
                total_val = await _row_money(col_key, lambda: import_price(str(row[col_key])), price_errors, row=i + 1)
                if total_val is None:
                    continue
                if _flt(unit_key) is not None:
                    price_errors.append({
                        "row": i + 1, "field": col_key, "code": "price_unit_total_conflict",
                        "message": f"{unit_key} and {col_key} are both given; keep one of them",
                    })
                elif not price_qty > 0:
                    price_errors.append({
                        "row": i + 1, "field": col_key, "code": "price_total_needs_quantity",
                        "message": f"{col_key} needs a quantity above zero to divide by",
                    })
                elif unit_key == "cost_price":
                    data["cost_total"] = total_val
                else:
                    data[unit_key] = await _row_money(col_key, lambda: to_stored_float(
                        unit_price_from_total(total_val, price_qty, currency)), price_errors, row=i + 1)
        for col_key in sorted(COST_SCHEMA_KEYS):
            cost_refusal = negative_cost_error(sku or name or f"Row {i + 1}", _flt(col_key))
            if cost_refusal:
                price_errors.append({"row": i + 1, "field": col_key, "code": "negative_value", **cost_refusal})
        if price_errors:
            errors.extend(price_errors)
            continue


        if target is None:
            if field := net_weight_conflict(data, data, unit_map):
                errors.append({"row": i + 1, "field": field, "code": "weight_is_quantity",
                               **net_weight_refusal(data, data, unit_map)})
                continue
            idem = f"row:{i + 1}"
            data["idempotency_key"] = idem
            records.append({
                "entity_id": f"item:{uuid.uuid4()}",
                "event_type": "item.created",
                "data": data,
                "source": "csv_import",
                "idempotency_key": idem,
            })
            record_rows.append(i + 1)
            continue

        current = target.state or {}
        # Blank cells are non-destructive during upsert. This keeps a narrow CSV
        # from clearing fields it never intended to manage. Explicit clearing stays
        # on the normal item edit API where validation and audit semantics exist.
        patch: dict = {"name": name}
        if sku:
            patch["sku"] = sku
        if _has_value(row, "sell_by"):
            patch["sell_by"] = sell_by
        if amount_source:
            patch["quantity"] = qty
        for key in (
            "category", "weight", "weight_unit", "gross_weight", "gross_weight_unit",
            "pieces", "barcode", "hs_code", "short_description", "description", "notes",
            "purchase_sku", "purchase_name", "purchase_unit", "purchase_conversion_factor",
            "inventory_type", "gtin", "rfid_epc",
        ):
            if key in sent or _has_value(row, key):
                value = data.get(key)
                if value is not None:
                    patch[key] = value
        patch.update(amounts)
        if "default_sell_qty" in row:
            patch["default_sell_qty"] = sell_qty
        # The stored item is the write's before: a weight it holds in another weight unit and
        # the row resends as it is stays (units.net_weight_fields), never refused; a sell unit
        # change the row makes without an amount is judged as every door judges it
        # (units.sell_unit_needs_quantity).
        if field := net_weight_conflict(patch, {**current, **patch}, unit_map, current):
            errors.append({"row": i + 1, "field": field, "code": "weight_is_quantity",
                           **net_weight_refusal(patch, {**current, **patch}, unit_map, before=current)})
            continue
        if loc_name:
            patch["location_id"] = location_id
        if attrs:
            merged_attrs = dict(current.get("attributes") or {})
            merged_attrs.update(attrs)
            patch["attributes"] = merged_attrs
        for key, value in data.items():
            if (key.endswith("_price") or key == "cost_total") and value is not None:
                patch[key] = value

        # A named location is keyed by its name, so the key is the same before
        # and after the import creates that location.
        keyed_patch = {**patch, "location_id": {"name": loc_name}} if loc_name else patch
        canonical_patch = json.dumps(keyed_patch, sort_keys=True, separators=(",", ":"), default=str)
        idem = f"csv:item:{target.entity_id}:patch:{hashlib.sha256(canonical_patch.encode()).hexdigest()}"
        records.append({
            "entity_id": target.entity_id,
            "event_type": "item.patched",
            "data": patch,
            "source": "csv_import",
            "idempotency_key": idem,
        })
        record_rows.append(i + 1)

    return ImportBuild(
        records=records, record_rows=record_rows, errors=errors,
        locations_to_create=loc_names_needed, rows=resolved_rows, cost_refused=cost_refused,
    )


def import_preview_hash(inputs: dict) -> str:
    """Stable hash of every input that can change an import's result.

    One canonical serialization for every preview and the commit that echoes it,
    so key order and whitespace never make an unchanged import look stale.
    """
    canonical = json.dumps(inputs, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


_CELL_ERROR_MESSAGES = {
    "required": "Missing {col}",
    "not_finite": "{col} must be a finite number",
    "invalid_value": "Invalid {col}",
    "amount_unstorable": "{col}: {refusal}",
}


@dataclass
class ImportPlan:
    """What an item import writes, decided before anything is written.

    The one contract every item import transport previews and commits: the
    browser review, the file and agent preview, and the commit all read it.
    """
    rows: list[dict]                 # the rows as the importer resolved them, prices canonical
    records: list[dict]              # ImportRecord-shaped dicts for the committer
    record_rows: list[int]           # the 1-based input row of each record
    errors: list[dict]               # {"row", "field", "code", "message"}; every blocker, row 0 for the whole file
    locations_to_create: list[str]
    decisions: dict                  # the canonical row decisions the plan applied
    summary_rows: list[int]          # rows named like a total, with no SKU
    duplicate_groups: list[dict]     # {"sku", "rows", "quantity", "conflict"} for each SKU on several rows
    cost_changes: list[dict]         # {"row", "sku", "old", "new"}: each lot whose cost (whole value) the rows change
    operation_key: str
    semantic_fingerprint: str        # changes whenever what the rows would write changes

    @property
    def counts(self) -> dict:
        """Rows the import creates, updates, leaves out by decision, and is blocked on."""
        return {
            "create": sum(1 for r in self.records if r["event_type"] == "item.created"),
            "update": sum(1 for r in self.records if r["event_type"] == "item.patched"),
            "excluded": len(self.decisions["exclude"]),
            "blocked": len({e["row"] for e in self.errors if e["row"]}),
        }


class ImportRejected(Exception):
    """The plan has blockers; nothing was written."""

    def __init__(self, errors: list[dict]):
        super().__init__(f"{len(errors)} import row errors")
        self.errors = errors


_DECISION_ROW_KEYS = ("exclude", "import_summary", CONFIRM_VALUE_JUMP)


def normalize_import_decisions(decisions: dict | None, row_count: int) -> tuple[dict, list[dict]]:
    """The canonical form of a user's row decisions, and an error for each that names no row.

    ``exclude`` leaves rows out; ``import_summary`` imports a row that reads as a
    total as an item; ``confirm_value_jump`` writes a row's cost that moves the item's
    value 1,000 times (is_value_jump); ``separate_lots`` keeps rows sharing a SKU as
    separate lots.
    Rows are 1-based ordinals of the mapped rows. The canonical form is sorted
    and duplicate-free, so equal decisions always hash the same.
    """
    decisions = decisions or {}
    errors: list[dict] = []
    canonical: dict = {}
    for key in _DECISION_ROW_KEYS:
        rows: set[int] = set()
        for value in decisions.get(key) or []:
            try:
                ordinal = int(value)
            except (TypeError, ValueError):
                ordinal = 0
            if 1 <= ordinal <= row_count:
                rows.add(ordinal)
            else:
                errors.append({"row": 0, "field": key, "code": "decision_row_unknown",
                               "message": f"Row {value} named in {key} is not in the import"})
        canonical[key] = sorted(rows)
    canonical["separate_lots"] = sorted(
        {str(sku).strip() for sku in decisions.get("separate_lots") or [] if str(sku).strip()}
    )
    return canonical, errors


def import_operation_key(
    idempotency_key: str | None, rows: list[dict], upsert: bool, decisions: dict | None = None,
) -> str:
    """The retry identity of one import: the caller's key together with the content.

    An exact re-submit of the same mapped rows and decisions under the same key
    (or with no key) is the same import: a no-op, or a resume where an
    interrupted attempt stopped. The same key sent with different rows or
    decisions names a different import, so those rows are never mistaken for a
    retry and dropped. Creation identity belongs to this key and the row
    ordinal, not SKU or barcode, so same-SKU and no-SKU rows stay distinct lots.
    """
    decisions, _errors = normalize_import_decisions(decisions, len(rows))
    canonical = json.dumps(
        {"key": idempotency_key, "upsert": upsert, "rows": rows, "decisions": decisions},
        sort_keys=True, separators=(",", ":"), default=str,
    )
    return f"import:{hashlib.sha256(canonical.encode()).hexdigest()}"


async def _row_money(col: str, read: Callable[[], Any], errors: list[dict], **where) -> Any:
    """The one way an import row's money check runs: ``read`` (a figure through money's storage
    check, or a step that holds one to it; awaited when it returns an awaitable). A figure the
    check refuses becomes the row's error on ``col`` (``where`` names the row), worded as the
    cell check words it, and None is returned: one figure never refuses the whole file, and no
    later rule of the row (prices, permissions, costs) reads it."""
    try:
        value = read()
        return await value if inspect.isawaitable(value) else value
    except HTTPException as exc:
        errors.append({**where, "field": col, "code": "amount_unstorable",
                       "message": _CELL_ERROR_MESSAGES["amount_unstorable"].format(col=col, refusal=exc.detail["message"])})
        return None


def _source_field(row: dict, key: str) -> str:
    """The row column a record field was read from."""
    if key in row:
        return key
    if key == "cost_total":
        return "cost_price_total"
    if key.endswith("_price"):
        return f"{key}_total"
    return next((k for k in _AMOUNT_SOURCE_KEYS if to_float(row.get(k), tolerant=True) is not None), key)


# Changing an existing item's cost through any import takes view_inventory_costs. A row or
# record that gives an existing item a cost as a role without it is refused before its cost is
# read: the refusal names the permission and the cell, never anything that depends on the
# cost the item holds or the one proposed, so no import outcome discloses that cost. These are
# the item file's cost columns, the cells an import row gives a cost in.


def _cost_cells(values: dict, keys) -> list[str]:
    """The ``keys`` that ``values`` gives a cost in, at the top level or under attributes
    (the item read model lifts those to the top level). Any text counts, so a cell is never
    read to decide whether the rule applies."""
    nested = values.get("attributes")
    scopes = [values, *([nested] if isinstance(nested, dict) else [])]
    return sorted({k for scope in scopes for k in keys if scope.get(k) not in (None, "")})


def _permission_error(field: str, permission: str) -> dict:
    return {"field": field, "code": "permission_denied", "message": f"Setting {field} requires the {permission} permission"}


def _permission_errors(
    record: dict, row: dict, price_lists: list[dict], *, can_set_prices: bool, can_edit_amounts: bool,
) -> list[dict]:
    """The permission rules the writer enforces on a record, as row errors."""
    data = record["data"]
    gated: list[tuple[str, str]] = []
    if not can_set_prices:
        gated += [
            (_source_field(row, key), "set_inventory_prices") for key in sorted(price_keys_in(data, price_lists))
        ]
    if record["event_type"] == "item.patched" and not can_edit_amounts:
        gated += [(_source_field(row, key), "edit_inventory_amounts") for key in sorted(AMOUNT_ITEM_KEYS & set(data))]
    return [_permission_error(field, permission) for field, permission in dict(gated).items()]


def _pop_cost_change(data: dict, state: dict) -> dict | None:
    """Take the goods cost out of patch data as the item page's cost edit.

    The row is read against the lot's item file cell (exported_cost_text), the text a file
    exported and imported back holds, so a cell left as exported is no change. A row's cost
    total is read first: a unit cost on that row is never read (a row giving both is refused
    when it is built), so a unit a spreadsheet rounded cannot override the total.
    Returns ``fields_changed`` for an item.updated restatement, or None when the row
    changes no cost. Raises CostRefused (CostTextInvalid, CostNeedsQuantity,
    CostTotalBelowLanded) for a cost the lot cannot take.
    """
    cost_total, cost_price = data.pop("cost_total", None), data.pop("cost_price", None)
    if cost_total not in (None, ""):
        cell, per_unit = cost_total, False
    elif cost_price not in (None, ""):
        cell, per_unit = cost_price, True
    else:
        return None
    exported = exported_cost_text(state, per_unit)
    return cost_written_back(state, cell if isinstance(cell, str) else figure_text(cell),
                             opened=exported, now=exported, per_unit=per_unit)


async def _planned_cost_change(session: AsyncSession, company_id, record: dict,
                               row: dict, *, confirmed: bool) -> tuple[dict | None, dict | None]:
    """The cost a planned patch writes, found without writing: (the writer's refusal, or None;
    the change as {"old", "new"} whole values in the item file's terms, or None).

    The writer applies the patch and then restates the cost against the patched
    item; this runs the same restatement check against the item as the patch
    would leave it, and the same value jump check unless the row is ``confirmed``. Only a role that may see costs reaches it with a cost: for any
    other the builder refused the row (view_inventory_costs).
    """
    if record["event_type"] != "item.patched" or not COST_ITEM_KEYS & set(record["data"]):
        return None, None
    from celerp_inventory.projections import apply_item_event

    data = dict(record["data"])
    entity_id = record["entity_id"]
    stored = (await session.execute(
        select(Projection).where(Projection.company_id == company_id, Projection.entity_id == entity_id)
    )).scalars().first()
    if stored is None:
        return None, None
    given = "cost_price" if data.get("cost_total") in (None, "") and data.get("cost_price") not in (None, "") else "cost_total"

    field = _source_field(row, given)
    unstorable: list[dict] = []

    def _refused(code: str, exc: Exception) -> dict:
        return {"field": field, "code": code, "message": str(exc)}

    try:
        cost_change = await _row_money(field, lambda: _pop_cost_change(data, stored.state or {}), unstorable)
    except CostRefused as exc:
        return _refused("cost_below_landed" if isinstance(exc, CostTotalBelowLanded) else "cost_not_number", exc), None
    if cost_change is None:
        return (unstorable or [None])[0], None
    landed = money_total(((stored.state or {}).get("landed_costs") or {}).values())
    value = to_decimal(cost_change["cost_total"]["new"]) + landed
    # The lot's new value is booked as a value change when the patch is written: past what the
    # books store, it is this row's error here, as the writer would refuse the row.
    if await _row_money(field, lambda: to_stored_float(value, what="field.cost_total"), unstorable) is None:
        return unstorable[0], None
    patched = SimpleNamespace(entity_type=stored.entity_type, consignment_flag=stored.consignment_flag,
                              state=apply_item_event(stored.state or {}, "item.patched", data))
    cost_event = final_cost_event("item.updated", {"fields_changed": cost_change}, patched.state)
    try:
        await _row_money(field, lambda: _restatement(
            session, company_id, entity_id, "item.updated", cost_event, {entity_id: patched}), unstorable)
    except CostRestatementConflict as exc:
        return _refused("cost_not_carried", exc), None
    if unstorable:
        return unstorable[0], None
    change = {"old": exported_cost_text(stored.state or {}), "new": figure_text(round_basis(value, refuse=False))}
    if not confirmed and is_value_jump(
            patched.state, apply_item_event(patched.state, "item.updated", cost_event)):
        return {"field": field, "code": CONFIRM_VALUE_JUMP, "message": value_jump_refusal()["message"]}, change
    return None, change


def _semantic_fingerprint(build: ImportBuild, errors: list[dict], decisions: dict) -> str:
    """Hash of what the rows would write: each record's target and data, the errors and decisions.

    Per-attempt identity (idempotency keys, generated ids of new items) is left
    out. A location the import will create is identified by its name, so the
    fingerprint is the same before and after the import creates it.
    """
    canonical = []
    for rec, row_no in zip(build.records, build.record_rows):
        data = {k: v for k, v in rec["data"].items() if k != "idempotency_key"}
        location_name = str(build.rows[row_no - 1].get("location_name") or "").strip()
        if location_name:
            data["location_id"] = {"name": location_name}
        canonical.append({
            "row": row_no,
            "event_type": rec["event_type"],
            "entity_id": rec["entity_id"] if rec["event_type"] == "item.patched" else None,
            "data": data,
        })
    return import_preview_hash({"records": canonical, "errors": errors, "decisions": decisions})


# Item names that mark a row as a total or subtotal, compared casefolded with
# colons and hyphens read as spaces.
_SUMMARY_LABELS = frozenset({
    "total", "totals", "subtotal", "sub total", "grand total", "sum",
    "รวม", "รวมทั้งหมด", "รวมทั้งสิ้น", "ยอดรวม",
})


def _summary_rows(rows: list[dict], included: list[int]) -> list[int]:
    """Included rows named like a total or subtotal that carry no SKU.

    Such a row never imports unless the user chooses to import it as an item,
    whatever its numbers add up to: subtotals of sections, grand totals and
    totals of a filtered sheet all look different arithmetically. An item that
    is merely named ``TOTAL`` has a SKU and imports as usual.
    """
    found: list[int] = []
    for n in included:
        row = rows[n - 1]
        label = " ".join(str(row.get("name") or "").casefold().replace(":", " ").replace("-", " ").split())
        if label in _SUMMARY_LABELS and not str(row.get("sku") or "").strip():
            found.append(n)
    return found


def _identity(row: dict) -> tuple:
    """What two rows must agree on to be lots of one product: category and prices.

    Lots of one SKU often carry their own names, so the name is not compared."""
    prices = sorted((k, to_float(v, tolerant=True)) for k, v in row.items() if k.endswith(PRICE_SUFFIXES))
    return (str(row.get("category") or ""), prices)


def _duplicate_sku_groups(rows: list[dict], candidates: list[int]) -> list[dict]:
    """Each SKU on more than one of ``candidates``, with its rows and combined quantity."""
    by_sku: dict[str, list[int]] = {}
    for n in candidates:
        sku = str(rows[n - 1].get("sku") or "").strip()
        if sku:
            by_sku.setdefault(sku, []).append(n)
    groups = []
    for sku, members in by_sku.items():
        if len(members) < 2:
            continue
        quantity = math.fsum(
            next((v for k in _AMOUNT_SOURCE_KEYS if (v := to_float(rows[n - 1].get(k), tolerant=True)) is not None), 0.0)
            for n in members
        )
        conflict = len({repr(_identity(rows[n - 1])) for n in members}) > 1
        groups.append({"sku": sku, "rows": members, "quantity": quantity, "conflict": conflict})
    return groups


def _canonical_money(rows: list[dict], skip: set[int], currency: str) -> tuple[list[dict], list[dict]]:
    """Rows with each price cell read as a plain number, and an error for each that cannot be.

    The canonical number is what preview and commit both see; a cell that is
    already a plain number is left exactly as written.
    """
    out: list[dict] = []
    errors: list[dict] = []
    for n, row in enumerate(rows, start=1):
        row = dict(row)
        if n not in skip:
            for key in [k for k in row if k.endswith(PRICE_SUFFIXES)]:
                text = str(row.get(key) if row.get(key) is not None else "").strip()
                if not text or money_number(text) is not None:  # a plain number: left as written
                    continue
                try:
                    amount, code = parse_import_money(text, currency, stated_currency=row.get(key + PRICE_CURRENCY_SUFFIX))
                except HTTPException as refusal:
                    errors.append({"row": n, "field": key, "code": "amount_unstorable",
                                   "message": f"{key} '{text}': {refusal.detail['message']}"})
                    continue
                if code is None:
                    row[key] = repr(amount)
                    continue
                if code == "invalid_value" and unread_number_code(text) == "not_finite":
                    errors.append({"row": n, "field": key, "code": "not_finite",
                                   "message": _CELL_ERROR_MESSAGES["not_finite"].format(col=key)})
                    continue
                message = {
                    "price_currency_mismatch": f"{key} '{text}' is not in the company currency {currency}",
                    "price_currency_ambiguous": (
                        f"{key} '{text}' uses a symbol several currencies share; "
                        f"write the amount in {currency} or state ({currency}) in the column header"
                    ),
                }.get(code, f"{key} '{text}' is not an amount")
                errors.append({"row": n, "field": key, "code": code, "message": message})
        out.append(row)
    return out, errors


async def build_import_plan(
    session: AsyncSession,
    company_id,
    role: str,
    settings: dict,
    rows: list[dict],
    *,
    upsert: bool,
    decisions: dict | None = None,
    idempotency_key: str | None = None,
) -> ImportPlan:
    """The one semantic plan of mapped item rows, with nothing written.

    Reads money in the company currency, checks each mapped cell against the
    item spec, builds the records, applies the writer's own rules (amounts,
    units, codes, permissions) to them, and finds rows that read as totals and
    SKUs shared by several rows. Every blocker is reported with its row, field
    and code; a blocker a decision can settle (a total row, lots sharing a SKU)
    stays one until ``decisions`` settles it. Every preview and every commit
    runs this over the same rows and decisions, so they cannot disagree.
    """
    decisions, errors = normalize_import_decisions(decisions, len(rows))
    operation_key = import_operation_key(idempotency_key, rows, upsert, decisions)
    excluded = set(decisions["exclude"])
    included = [n for n in range(1, len(rows) + 1) if n not in excluded]
    price_lists, _default_list, currency = await get_price_config(session, company_id)
    rows, money_errors = _canonical_money(rows, excluded, currency)
    errors.extend(money_errors)
    money_cells = {(e["row"], e["field"]) for e in money_errors}
    spec = build_item_import_spec(price_lists)
    for n in included:
        row = rows[n - 1]
        for col in dict.fromkeys([*spec.cols, *spec.type_map]):
            value = str(row.get(col, "") or "")
            code = cell_error_code(spec, col, value)
            if code and (n, col) not in money_cells:
                refusal = unstorable_refusal(value.strip()).detail["message"] if code == "amount_unstorable" else ""
                errors.append({"row": n, "field": col, "code": code,
                               "message": _CELL_ERROR_MESSAGES[code].format(col=col, refusal=refusal)})
        errors.extend({"row": n, **e} for e in _unsupported_item_field_errors(spec, row))

    summary_rows = _summary_rows(rows, included)
    for n in summary_rows:
        if n not in decisions["import_summary"]:
            errors.append({"row": n, "field": "name", "code": "summary_row", "message": (
                "This row is named like a total and has no SKU; exclude it, or import it as an item"
            )})

    build = await build_import_records(
        session, company_id, rows, upsert=upsert,
        create_missing_locations=role_has_permission(settings, role, "manage_company_settings"),
        can_change_costs=role_has_permission(settings, role, "view_inventory_costs"),
        create_key=operation_key, skip=frozenset(excluded),
    )
    # A refused cost cell is not read, so nothing the cell holds is reported about it.
    errors = [e for e in errors if (e["row"], e["field"]) not in build.cost_refused]
    errors.extend(e for e in build.errors if e not in errors)  # a cell the cell check refused is named once

    # A SKU shared by rows the import creates is either several lots of one
    # product, kept apart only on the user's say-so, or rows that disagree
    # about what the product is. Several rows updating one item are never merged.
    patch_rows = {
        n: rec["entity_id"] for rec, n in zip(build.records, build.record_rows) if rec["event_type"] == "item.patched"
    }
    duplicate_groups = _duplicate_sku_groups(build.rows, [n for n in included if n not in patch_rows])
    for group in duplicate_groups:
        if group["conflict"]:
            code, message = "duplicate_sku_conflict", (
                f"SKU '{group['sku']}' is on rows {', '.join(map(str, group['rows']))} with a different "
                "category or price; correct the rows or exclude the wrong ones"
            )
        elif group["sku"] not in decisions["separate_lots"]:
            code, message = "duplicate_sku_lots", (
                f"SKU '{group['sku']}' is on {len(group['rows'])} rows (combined quantity "
                f"{group['quantity']:g}); keep them as separate lots, or exclude rows"
            )
        else:
            continue
        errors.extend({"row": n, "field": "sku", "code": code, "message": message} for n in group["rows"])
    targets: dict[str, list[int]] = {}
    for n, entity_id in patch_rows.items():
        targets.setdefault(entity_id, []).append(n)
    for members in targets.values():
        if len(members) > 1:
            errors.extend({"row": n, "field": "sku", "code": "duplicate_upsert_target", "message": (
                f"Rows {', '.join(map(str, members))} all update the same item; keep one of them"
            )} for n in members)

    can_set_prices = role_has_permission(settings, role, "set_inventory_prices")
    can_edit_amounts = role_has_permission(settings, role, "edit_inventory_amounts")
    cost_changes: list[dict] = []
    for rec, row_no in zip(build.records, build.record_rows):
        errors.extend(
            {"row": row_no, **e} for e in _permission_errors(
                rec, rows[row_no - 1], price_lists, can_set_prices=can_set_prices, can_edit_amounts=can_edit_amounts,
            )
        )
        cost_error, cost_change = await _planned_cost_change(
            session, company_id, rec, rows[row_no - 1], confirmed=row_no in decisions[CONFIRM_VALUE_JUMP])
        if cost_error:
            errors.append({"row": row_no, **cost_error})
        if cost_change:
            cost_changes.append({"row": row_no, "sku": str(rows[row_no - 1].get("sku") or ""), **cost_change})
    errors.sort(key=lambda e: e["row"])
    return ImportPlan(
        rows=build.rows, records=build.records, record_rows=build.record_rows, errors=errors,
        locations_to_create=build.locations_to_create, decisions=decisions,
        summary_rows=summary_rows, duplicate_groups=duplicate_groups, cost_changes=cost_changes,
        operation_key=operation_key, semantic_fingerprint=_semantic_fingerprint(build, errors, decisions),
    )


async def _create_missing_locations(session: AsyncSession, company_id, names: list[str]) -> dict[str, str]:
    """Create the named locations the company does not have yet; return name -> id.

    Runs under the company lock and re-reads the names after taking it, so two
    imports naming the same new location create it once and both get its id.
    """
    await lock_company(session, company_id)
    ids = {
        loc.name: str(loc.id) for loc in (await session.execute(
            select(Location).where(Location.company_id == company_id, Location.name.in_(names))
        )).scalars().all()
    }
    for name in names:
        if name not in ids:
            location = Location(id=uuid.uuid4(), company_id=company_id, name=name, type="warehouse")
            session.add(location)
            ids[name] = str(location.id)
    await session.flush()
    return ids


# Records per write_import_batch call; one import still commits once.
IMPORT_CHUNK = 500


async def import_items(
    session: AsyncSession,
    company_id,
    actor_id,
    role: str,
    settings: dict,
    rows: list[dict],
    *,
    upsert: bool,
    filename: str | None,
    idempotency_key: str | None,
    decisions: dict | None = None,
    plan: ImportPlan | None = None,
) -> BatchImportResult:
    """Import mapped business rows through the canonical committer, in one transaction.

    Writes from exactly one plan of the rows and ``decisions``: ``plan`` when a
    bound commit has already made and checked it against its preview, otherwise
    build_import_plan run here. Any row error raises ImportRejected and nothing is
    written. A clean import then creates any missing named locations and fills
    their ids into the planned records, merges newly discovered attribute columns into
    the company's category schemas (gated on manage_company_settings), writes the
    records in chunks of IMPORT_CHUNK into one Import History entry named by the
    operation key, and commits once. Every item import transport ends
    here.

    The company lock is taken before the plan is made (the bound transports take
    it through locked_authority before they re-preview) and held until that
    one commit, so the state the plan read cannot change before it is written,
    and a failure anywhere leaves nothing written for a retry to duplicate.

    Creates use ``import-attempt + row ordinal`` identity, so equal SKUs and rows
    without SKUs remain distinct lots while an exact retry of the same attempt is a
    no-op. Upserts resolve a concrete existing entity first and use a hash of the
    resulting patch, so the same patch dedupes but a later changed patch still applies.
    """
    await locked_company(session, company_id)
    if plan is None:
        plan = await build_import_plan(
            session, company_id, role, settings, rows, upsert=upsert, decisions=decisions,
            idempotency_key=idempotency_key,
        )
    batch_key = plan.operation_key
    if plan.errors:
        raise ImportRejected(plan.errors)

    if plan.locations_to_create:
        location_ids = await _create_missing_locations(session, company_id, plan.locations_to_create)
        for rec, row_no in zip(plan.records, plan.record_rows):
            name = str(plan.rows[row_no - 1].get("location_name") or "").strip()
            if name in location_ids:
                rec["data"]["location_id"] = location_ids[name]

    for rec, row_no in zip(plan.records, plan.record_rows):
        rec[CONFIRM_VALUE_JUMP] = row_no in plan.decisions[CONFIRM_VALUE_JUMP]
        if rec["event_type"] == "item.created":
            key = f"{batch_key}:{rec['idempotency_key']}"
            rec["idempotency_key"] = rec["data"]["idempotency_key"] = key
            rec["entity_id"] = import_created_item_id(company_id, key)

    # Mutating category schemas is a settings change, so the caller's role must
    # carry manage_company_settings; without it the merge is skipped. It comes before
    # the writes, so an item may take the attributes its import adds to its category.
    schema_changed = False
    if plan.records and role_has_permission(settings, role, "manage_company_settings"):
        written = [plan.rows[n - 1] for n in plan.record_rows]
        inferred = _infer_category_schemas(_collect_category_attributes(written))
        if inferred:
            schema_changed = await _merge_category_schemas(session, company_id, inferred)

    user = SimpleNamespace(id=actor_id)
    outcome = ImportOutcome()
    batch_id: str | None = None
    for i in range(0, len(plan.records), IMPORT_CHUNK):
        body = BatchImportRequest(
            records=[ImportRecord(**r) for r in plan.records[i : i + IMPORT_CHUNK]],
            filename=filename,
            upsert=upsert,
        )
        chunk_outcome, chunk_batch_id = await write_import_batch(
            session, company_id, user, role, settings, body, operation_key=batch_key,
        )
        outcome.records.extend(chunk_outcome.records)
        outcome.lasting_effects |= chunk_outcome.lasting_effects
        batch_id = chunk_batch_id or batch_id
    await recognize_opening_lots(
        session, company_id, [r.entity_id for r in outcome.records if r.status == "created"], actor_id, batch_id)

    counts = outcome.route_counts(cap_rejections=False)
    reversible = await _record_reversible(
        session, batch_id, counts, bool(plan.locations_to_create or schema_changed or outcome.lasting_effects))
    await session.commit()

    return BatchImportResult(
        **counts, batch_id=batch_id, already_imported=outcome.count("skipped"), reversible=reversible,
    )


async def _merge_category_schemas(session: AsyncSession, company_id, incoming: dict[str, list[dict]]) -> bool:
    """Append newly discovered attribute keys to the company's category schemas; True when any was added.

    Never overwrites an existing key (user customizations are preserved). This is
    the sole path that grows category schemas from imported attribute columns; it
    stages the change on the company row and import_items commits it with the items.
    """
    company = await locked_company(session, company_id)
    if company is None:
        return False
    settings = dict(company.settings)
    cat_schemas: dict[str, list[dict]] = dict(settings.get("category_schemas") or {})
    added = False
    for cat, new_fields in incoming.items():
        existing = cat_schemas.get(cat) or []
        existing_keys = {f["key"] for f in existing}
        max_pos = max((f.get("position", 0) for f in existing), default=-1)
        appended = []
        for nf in new_fields:
            if nf["key"] not in existing_keys:
                max_pos += 1
                appended.append({**nf, "position": max_pos, "editable": True, "required": False, "visible_to_roles": [], "show_in_table": True})
                existing_keys.add(nf["key"])
        if appended:
            cat_schemas[cat] = existing + appended
            added = True
    if added:
        settings["category_schemas"] = cat_schemas
        company.settings = settings
    return added


# The only way out of Deleted.
RESTORE_ONLY = refusal("inventory.err_restore_only", "A deleted item comes back only through Restore, as a draft.")

# Why stock that has left the books cannot come back through a status edit or take a quantity
# adjustment, by the status it left them in; each names the action that undoes it, so that
# undo finds the lot as it left it.
_SOLD_LEFT_THE_BOOKS = refusal("inventory.err_left_books_sold",
                               "This item was sold; reverse its fulfilment to bring it back.")
LEFT_THE_BOOKS: dict[str, dict] = {
    "disposed": refusal("inventory.err_left_books_disposed",
                        "This stock was written off; use Undo write-off to bring it back."),
    "merged": refusal("inventory.err_left_books_merged",
                      "This item was merged into another; use Undo merge to bring it back."),
    "sold": _SOLD_LEFT_THE_BOOKS,
    "fulfilled": _SOLD_LEFT_THE_BOOKS,
    "void": refusal("inventory.err_left_books_void", "This item was deleted."),
    DELETED: RESTORE_ONLY,
}


# The item fields a write's sell unit and quantity are resolved from (resolve_item_amounts).
_AMOUNT_RESOLVE_KEYS = frozenset({"quantity", "sell_by", "weight", "weight_unit"})


def check_amount(key: str, value, label=str, *, required: bool = False) -> None:
    """An amount field (quantity, weight, pieces, gross weight) is a finite number of zero or
    more; refused naming the field (``label`` names it) otherwise. ``required``: it cannot be
    cleared either."""
    if value is None and not required:
        return
    number = to_float(value, tolerant=True)
    if number is None:
        raise HTTPException(status_code=422, detail=catalog_refusal("inventory.err_price_not_number", field=label(key)))
    if number < 0:
        raise HTTPException(status_code=422, detail=catalog_refusal("inventory.err_amount_negative", field=label(key)))


def resolve_item_amounts(stored: dict, changes: dict, unit_map: dict[str, dict], label=str) -> dict:
    """The sell unit and quantity an item write leaves the item with, and the fields that
    follow from them, as ``{field: value}`` (quantity always; weight and weight_unit for an item
    sold by weight; pieces when the quantity of a stored item sold by pieces was sent).

    ``stored`` is the item's state (empty for a new item), ``changes`` the new values the
    caller sent. The unit is the sent sell_by, else the stored one. The quantity is the sent
    quantity; else, sold by weight, the sent weight (on a switch, one sent in another unit is
    refused naming the weight); else, on a switch between kinds of unit,
    the stored measure of the new kind: a weight held in the new unit itself
    (units.quantity_in_unit, never converted), or the pieces (a sent pieces first). A switch
    with neither, or onto any other kind of unit with no quantity sent, leaves the quantity
    unknown, so it is refused naming the amount to send. Else the stored quantity, so a change
    between weight units corrects the unit and converts nothing. A new item switches from no unit
    and holds nothing (0) until it is given a quantity. Sold by weight, the weight is the quantity
    and its unit the sell unit (units.net_weight_fields, which keeps a weight the item holds in
    another weight unit): a sent weight or weight unit that disagrees is refused naming it
    (units.net_weight_refusal, ``label`` names the field), as are a cleared weight and a quantity
    finer than the unit allows. A write that sends none of these fields derives nothing."""
    if not changes.keys() & _AMOUNT_RESOLVE_KEYS:
        return {}
    old_unit = stored.get("sell_by")
    unit = changes.get("sell_by") or old_unit
    by_weight, by_pieces = is_weight_unit(unit, unit_map), is_pieces_unit(unit, unit_map)
    switched = bool(stored) and unit != old_unit and not (by_weight and is_weight_unit(old_unit, unit_map))
    # A lot that keeps a weight in another weight unit (units.net_weight_in_other_unit) shows it in
    # that unit, so a weight sent there with no unit of its own is in that unit.
    kept = bool(stored) and net_weight_in_other_unit(stored, unit_map)
    sent_weight = to_float(changes["weight"], tolerant=True) if by_weight and "weight" in changes else None
    weight_unit = changes.get("weight_unit", stored.get("weight_unit") if kept else unit)
    if "quantity" in changes:
        qty = changes["quantity"]
    elif sent_weight is not None and weight_unit != unit:
        # A weight in another unit than the sell unit is never its quantity. On a switch it is
        # refused naming the weight; else the kept weight sent back as stored changes nothing,
        # and any other is refused naming the unit it is the quantity in.
        if switched:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "inventory.err_weight_is_quantity", field=label("weight"), unit=unit, expected=plain_number(sent_weight)))
        if not (kept and weight_unit == stored.get("weight_unit")
                and round(sent_weight, 10) == round(to_float(stored.get("weight"), tolerant=True) or 0.0, 10)):
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "inventory.err_weight_is_quantity", field=label("weight_unit"), unit=unit, expected=unit))
        qty = stored.get("quantity")
    elif by_weight and "weight" in changes and (unit != old_unit or not stored or sent_weight is None):
        # A weight sent with a move onto this unit, on a new item, or cleared; a plain weight
        # edit keeps the stored quantity, so a weight that disagrees with it is refused below.
        qty = sent_weight
    elif switched and by_weight:
        qty = quantity_in_unit(stored, unit, unit_map)
        if qty is None:
            raise HTTPException(status_code=422, detail=catalog_refusal("inventory.err_switch_needs_weight", unit=unit))
    elif switched and by_pieces:
        pieces = changes["pieces"] if "pieces" in changes else (stored.get("attributes") or {}).get("pieces")
        if pieces is None:
            raise HTTPException(status_code=422, detail=catalog_refusal("inventory.err_switch_needs_pieces", unit=unit))
        qty = pieces
    elif switched and old_unit:
        raise HTTPException(status_code=422, detail=catalog_refusal("inventory.err_switch_needs_quantity", unit=unit))
    elif kept and by_weight and unit != old_unit and unit == stored.get("weight_unit"):
        # A correction onto the unit of the weight the lot keeps would replace that measurement
        # with the quantity: refused, asking for the weight in that unit.
        raise HTTPException(status_code=422, detail=catalog_refusal("inventory.err_switch_needs_weight", unit=unit))
    else:
        qty = stored.get("quantity") if stored else 0
    if qty is not None and "quantity" not in changes:
        # A quantity taken from the item's weight or pieces is checked as a typed one.
        check_amount("quantity", qty, label)
    after = {**stored, **{k: changes[k] for k in WEIGHT_FIELDS if k in changes}, "sell_by": unit, "quantity": qty}
    if by_weight:
        if "weight" in changes and qty is None:   # a cleared weight: the item keeps its quantity as its weight
            if switched:
                raise HTTPException(status_code=422, detail=catalog_refusal("inventory.err_switch_needs_weight", unit=unit))
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "inventory.err_weight_is_quantity", field=label("weight"), unit=unit,
                expected=plain_number(float(stored.get("quantity") or 0))))
        if refusal := net_weight_refusal({**changes, "quantity": qty}, after, unit_map, label, before=stored or None):
            raise HTTPException(status_code=422, detail=refusal)
    decimals = unit_decimals(unit, unit_map)
    qty_moves = "quantity" in changes or "sell_by" in changes or (by_weight and "weight" in changes)
    if qty_moves and qty is not None and decimals is not None:
        validate_quantity(float(qty), decimals, label=label("quantity"))
    if switched and by_pieces and "quantity" not in changes and float(qty).is_integer():
        qty = int(float(qty))   # a count kept as text or a float is written as the whole number it is
    derived = {"quantity": qty}
    if by_weight:
        derived |= net_weight_fields(after, unit_map, stored or None)
    elif by_pieces and is_pieces_unit(old_unit, unit_map) and "quantity" in changes and "pieces" not in changes and qty is not None:
        derived["pieces"] = int(round(float(qty)))
    return derived


def amounts_to_write(stored: dict, sent: dict, derived: dict) -> dict:
    """The fields of resolve_item_amounts' ``derived`` an item write records: all of them when
    it sent a quantity (they follow it, so the same write records the same fields whatever is
    stored), else those it sent, those that move, and the quantity whenever the sell unit moves,
    since the event writer refuses a switch onto or off a weight unit that carries no quantity
    (engine._seal_net_weight)."""
    if "quantity" in sent:
        return dict(derived)
    switched = bool(sent.get("sell_by")) and sent["sell_by"] != stored.get("sell_by")
    pieces = (stored.get("attributes") or {}).get("pieces")
    return {k: v for k, v in derived.items()
            if k in sent or v != (pieces if k == "pieces" else stored.get(k)) or (k == "quantity" and switched)}


def new_item_amounts(data: dict, unit_map: dict[str, dict]) -> dict:
    """resolve_item_amounts for an item being created from ``data``: its sell unit, quantity
    and weight, so one sold by weight weighs its quantity, in the unit it is sold by."""
    return resolve_item_amounts({}, {k: data[k] for k in ("sell_by", "quantity", "weight") if k in data}, unit_map)


async def adjust_item_quantity(
    session: AsyncSession,
    company_id,
    actor_id,
    entity_id: str,
    data: dict,
    *,
    source: str,
    idempotency_key: str,
    confirmed: bool = False,
):
    """Set an item's quantity on hand, checked against its selling unit's decimals and
    against what finalized invoices hold of it, read under the lock. Units that leave take
    their cost to the cent (cost_kept). Stock that has left the books takes none until the
    action that took it off undoes it (LEFT_THE_BOOKS, 422). The caller commits."""
    row = (await lock_projections(session, company_id, [entity_id])).get(entity_id)
    if row:
        if left := LEFT_THE_BOOKS.get(str(row.state.get("status") or "").lower()):
            raise HTTPException(status_code=422, detail=left)
        current_sell_by = row.state.get("sell_by")
        unit_map = {u["name"]: u for u in await get_company_units(session, company_id)}
        if current_sell_by and current_sell_by in unit_map:
            validate_quantity(data["new_qty"], unit_map[current_sell_by]["decimals"])
        if "landed_costs" not in data and "cost_base" not in data:
            from celerp.services.auto_je import company_currency

            data = {**data, **cost_kept(row.state, data["new_qty"], await company_currency(session, company_id))}
    return await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="item",
        event_type="item.quantity.adjusted",
        data=data,
        actor_id=actor_id,
        location_id=None,
        source=source,
        idempotency_key=idempotency_key,
        metadata_=jump_confirmed(confirmed),
    )


def _row_refused(data: dict, reason) -> dict:
    """Why an import row was refused, naming the row by its SKU; ``reason`` is a refusal or,
    for a code or cost the app explains in its own words, that text."""
    text = reason["message"] if isinstance(reason, dict) else str(reason)
    sku = str(data.get("sku") or "?")
    return refusal("import.row_refused", f"Row (SKU={sku}): {text}", sku=sku, refusal=reason)


# Codes the writer allocates for a blank cell, so a retry that leaves them blank still repeats its write.
_ALLOCATED_CODES = frozenset({"sku", "barcode"})


def _repeats_write(primary, event_type: str, entity_id: str, data: dict, status: str, actor_id) -> bool:
    """Whether a record repeats the write its idempotency key already made: the same caller,
    event and entity, and every field it gives as that write recorded it. Read from the key's
    own ledger entry, never from the item, so the answer depends on nothing written since and
    tells the caller nothing beyond its own earlier submission."""
    if (primary is None or primary.event_type != event_type or primary.entity_id != entity_id
            or str(primary.actor_id) != str(actor_id)):
        return False
    written = primary.data or {}
    if status and written.get("status") != status:
        return False
    return all(written.get(k) == v or (k in _ALLOCATED_CODES and v in (None, "")) for k, v in data.items())


def _needs_permission(fields, permission: str) -> dict:
    names = ", ".join(sorted(fields))
    return refusal("import.row.needs_permission", f"editing {names} requires the {permission} permission",
                   fields=names, permission=permission)


async def write_import_batch(
    session: AsyncSession,
    company_id,
    user,
    role: str,
    settings: dict,
    body: BatchImportRequest,
    *,
    operation_key: str | None = None,
    connector_keys: dict[str, str] | None = None,
) -> tuple[ImportOutcome, str | None]:
    """Write item import records through one bounded, company-scoped writer.

    ``connector_keys`` (a migration only) gives, by entity id, the key a connector of the
    source finds an item by; an item created here carries it, so a later sync of that
    connector updates the item and adds no second one. A record never sets it itself.

    Reports one outcome per record and the import batch id, and leaves the
    commit to the caller: `import_items` and `commit_import_batch` for the
    HTTP and agent transports, the migration runner for the migration sink.

    Exact retries resolve through the ledger before any allocation or uniqueness
    check. With ``body.upsert`` a record whose key created an item updates that
    item, and only when it names the same entity id. Semantic upserts arrive as
    ``item.patched`` records whose idempotency key is already target+content aware.

    Created items are recorded in Import History in the same transaction as
    their writes. With ``operation_key`` (one logical import written in several
    chunks) every chunk adds to the company's active entry for that key, and the
    entry's id is returned even when this chunk created nothing. Without it each
    call that creates items records its own entry.
    """
    from celerp_inventory.models_import_batch import ImportBatch
    from celerp.models.ledger import LedgerEntry

    keys = list(dict.fromkeys(r.idempotency_key for r in body.records))
    existing_rows = []
    if keys:
        existing_rows = (await session.execute(
            select(LedgerEntry).where(
                LedgerEntry.company_id == company_id,
                LedgerEntry.idempotency_key.in_(keys),
            )
        )).scalars().all()
    existing: dict[str, LedgerEntry] = {row.idempotency_key: row for row in existing_rows}

    units = await get_company_units(session, company_id)
    valid_units: frozenset[str] = frozenset(u["name"] for u in units)
    unit_map = build_unit_map(units)
    price_lists = (await get_price_config(session, company_id))[0]
    derived_keys = derived_price_keys(price_lists)
    can_change_costs = role_has_permission(settings, role, "view_inventory_costs")

    outcome = ImportOutcome()
    created_entity_ids: list[str] = []
    created_keys: list[str] = []

    # One bounded import transaction can touch many item rows and later allocate
    # or preserve a physical code. Take the company namespace before the first
    # projection write so every item lock in this chunk follows Company -> Projection.
    # This also prevents two imports from locking the same item set in opposite orders.
    if body.records:
        await lock_item_code_namespace(session, company_id)
    company = await session.get(Company, company_id)
    company_settings = (company.settings or {}) if company else {}
    category_keys = await company_category_keys(session, company_id, company_settings)
    category_names = dict(company_settings.get("category_display_names") or {})

    for rec in body.records:
        data = dict(rec.data)
        status = str(data.pop("status", None) or "").strip().lower()
        data.pop("created_at", None)
        data.pop("updated_at", None)
        data.pop("idempotency_key", None)
        for key in derived_keys:
            data.pop(key, None)
        if "allow_splitting" in data and not isinstance(data["allow_splitting"], bool):
            data["allow_splitting"] = str(data["allow_splitting"]).strip().lower() in (
                "true", "yes", "1", "y", "t",
            )

        event_type = rec.event_type
        entity_id = rec.entity_id
        idem_key = rec.idempotency_key
        primary = existing.get(idem_key)

        try:
            reject_system_item_fields(data)
        except HTTPException as exc:
            outcome.add(entity_id, "rejected", _row_refused(data, exc.detail))
            continue
        if data.get("category"):
            data["category"], category_error = resolve_import_category(data["category"], category_keys, category_names)
            if category_error:
                outcome.add(entity_id, "rejected", f"Row (SKU={data.get('sku', '?')}): {category_error}")
                continue

        # An exact retry is answered as its first write was, for every role, and writes nothing.
        if _repeats_write(primary, event_type, entity_id, data, status, user.id):
            outcome.add(entity_id, "skipped")
            continue
        # Any other cost for an existing item is refused before anything compares it with the
        # item's (an upsert check, a replay), so the outcome never depends on the cost the item holds.
        if not can_change_costs and (given := _cost_cells(data, COST_ITEM_KEYS)):
            target = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
            if target is not None:
                named = {**data, "sku": data.get("sku") or (target.state or {}).get("sku")}
                outcome.add(entity_id, "rejected", _row_refused(named, _needs_permission(given, "view_inventory_costs")))
                continue

        if event_type == "item.patched":
            if primary is not None:
                if primary.event_type == "item.patched" and primary.entity_id == entity_id:
                    outcome.add(entity_id, "skipped")
                else:
                    outcome.add(entity_id, "rejected", record_refused(entity_id, "key_reused"))
                continue
        elif event_type == "item.created":
            if primary is not None:
                if primary.event_type != "item.created" or primary.entity_id != entity_id:
                    outcome.add(entity_id, "rejected", record_refused(entity_id, "key_reused"))
                    continue
                if not body.upsert:
                    outcome.add(primary.entity_id, "skipped")
                    continue
                current = await session.get(
                    Projection, {"company_id": company_id, "entity_id": entity_id}
                )
                if current is not None and all((current.state or {}).get(k) == v for k, v in data.items()):
                    # An exact retry: the item already holds this content.
                    outcome.add(entity_id, "skipped")
                    continue
                event_type = "item.patched"
                canonical_patch = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)
                idem_key = (
                    f"{rec.idempotency_key}:upsert:"
                    f"{hashlib.sha256(canonical_patch.encode()).hexdigest()}"
                )
                replay = await find_event_by_idempotency(session, company_id, idem_key)
                if replay is not None:
                    if replay.event_type == "item.patched" and replay.entity_id == entity_id:
                        outcome.add(entity_id, "skipped")
                    else:
                        outcome.add(entity_id, "rejected", record_refused(entity_id, "key_reused"))
                    continue
        elif event_type == "item.snapshot":
            if primary is not None:
                if primary.event_type == "item.snapshot" and primary.entity_id == entity_id:
                    outcome.add(entity_id, "skipped")
                else:
                    outcome.add(entity_id, "rejected", record_refused(entity_id, "key_reused"))
                continue
        else:
            outcome.add(entity_id, "rejected", record_refused(entity_id, "not_import_safe", event_type=str(event_type)))
            continue

        # A status changes through the status action, never through an upsert patch.
        if status and event_type != "item.patched":
            if status not in IMPORT_ITEM_STATUSES:
                statuses = f"{', '.join(IMPORT_ITEM_STATUSES[:-1])} or {IMPORT_ITEM_STATUSES[-1]}"
                outcome.add(entity_id, "rejected", _row_refused(data, refusal(
                    "import.row.status_not_importable",
                    f"an imported item cannot start as {status}; use {statuses}",
                    status=status, statuses=statuses)))
                continue
            data["status"] = status

        stored_proj: Projection | None = None
        if event_type == "item.patched":
            stored_proj = await session.get(
                Projection, {"company_id": company_id, "entity_id": entity_id}
            )
            if stored_proj is None or stored_proj.entity_type != "item":
                outcome.add(entity_id, "rejected", record_refused(entity_id, "not_found"))
                continue
        else:
            existing_projection = await session.get(
                Projection, {"company_id": company_id, "entity_id": entity_id}
            )
            if existing_projection is not None:
                outcome.add(entity_id, "rejected", record_refused(entity_id, "exists"))
                continue
        # A refused row names its SKU, from the stored item when the row does not carry one.
        named = {**data, "sku": data.get("sku") or ((stored_proj.state or {}).get("sku") if stored_proj is not None else None)}

        # Imported price values modify the same protected business data as the
        # interactive pricing surfaces. Import/export authority does not imply
        # permission to set prices.
        try:
            price_keys = price_keys_in(data, price_lists)
        except HTTPException as exc:
            outcome.add(entity_id, "rejected", _row_refused(named, exc.detail))
            continue
        if price_keys and not role_has_permission(settings, role, "set_inventory_prices"):
            outcome.add(entity_id, "rejected", _row_refused(named, _needs_permission(price_keys, "set_inventory_prices")))
            continue

        sell_by = str(data.get("sell_by") or "").strip()
        if event_type != "item.patched" and not sell_by:
            outcome.add(entity_id, "rejected", _row_refused(named, refusal("import.row.sell_by_required", "sell_by is required")))
            continue
        if sell_by and valid_units and sell_by not in valid_units:
            outcome.add(entity_id, "rejected", _row_refused(named, refusal(
                "import.row.unknown_unit", f"sell_by '{sell_by}' is not a valid unit", unit=sell_by)))
            continue

        # The sell unit and quantity the record leaves the item with, resolved as an item edit
        # resolves them (an item sold by weight weighs its quantity, in its unit), and Default
        # Sell Qty held to that unit: a value the record sets, a stored one when the unit changes.
        stored_state = (stored_proj.state or {}) if stored_proj is not None else {}
        unit_changed = bool(sell_by) and sell_by != str(stored_state.get("sell_by") or "")
        sent = {k: data[k] for k in (*_AMOUNT_RESOLVE_KEYS, "pieces") if k in data}
        if "quantity" in sent:
            sent["quantity"] = to_float(sent["quantity"], tolerant=True)
        try:
            amounts = amounts_to_write(stored_state, sent, resolve_item_amounts(stored_state, sent, unit_map))
            if "default_sell_qty" in data:
                data["default_sell_qty"] = validate_default_sell_qty(
                    data["default_sell_qty"], sell_by or stored_state.get("sell_by"), unit_map)
            elif unit_changed:
                check_sell_qty_fits_unit(stored_state.get("default_sell_qty"), sell_by, unit_map)
        except HTTPException as exc:
            outcome.add(entity_id, "rejected", _row_refused(named, exc.detail))
            continue

        if event_type == "item.patched" and stored_proj is not None:
            if not role_has_permission(settings, role, "edit_inventory_amounts"):
                gated = set(AMOUNT_ITEM_KEYS & set(data))
                stored_sell_by = str((stored_proj.state or {}).get("sell_by") or "").strip()
                if sell_by and sell_by != stored_sell_by:
                    gated.add("sell_by")
                if gated:
                    outcome.add(entity_id, "rejected", _row_refused(named, _needs_permission(gated, "edit_inventory_amounts")))
                    continue

        data.update(amounts)

        negative_amount = None
        for key in AMOUNT_ITEM_KEYS & set(data):
            number = to_float(data.get(key), tolerant=True)
            if number is not None and number < 0:
                negative_amount = key
                break
        if negative_amount is not None:
            outcome.add(entity_id, "rejected", _row_refused(named, refusal(
                "import.row.negative", f"{negative_amount} cannot be negative", field=negative_amount)))
            continue
        cost_refusal = negative_cost_error(lot_label(data, entity_id), *event_goods_costs(event_type, data))
        if cost_refusal:
            outcome.add(entity_id, "rejected", _row_refused(named, cost_refusal))
            continue

        # Creation follows the ordinary internal-code primitive, after replay
        # detection, so a retry cannot consume a new SKU/barcode.
        if event_type == "item.created":
            if not str(data.get("sku") or "").strip():
                data["sku"] = (await allocate_internal_codes(session, company_id))[0]
            sku = str(data.get("sku") or "")
            if not data.get("barcode") and sku.isdigit():
                if await code_in_use(session, company_id, sku):
                    data["barcode"] = (await allocate_internal_codes(session, company_id))[0]
                else:
                    data["barcode"] = sku

        # Explicit codes are format-checked but recorded as the source file holds them,
        # even when another item already carries the same code: the resolver reports the
        # ambiguity at scan time and Doctor lists it, so an import never drops rows.
        try:
            validate_sku(data.get("sku"))
            validate_barcode(data.get("barcode"))
            validate_rfid_epc(data.get("rfid_epc"))
        except Refused as exc:
            outcome.add(entity_id, "rejected", _row_refused(named, exc.detail))
            continue

        if event_type != "item.patched":
            data["idempotency_key"] = (connector_keys or {}).get(entity_id) or idem_key

        loc_id: uuid.UUID | None = None
        raw_loc = data.get("location_id")
        if raw_loc:
            try:
                loc_id = uuid.UUID(str(raw_loc))
            except ValueError:
                outcome.add(entity_id, "rejected", _row_refused(named, refusal("import.row.invalid_location", "invalid location_id")))
                continue

        # A patched goods cost is restated like an edit on the item page (merge and
        # COGS consequences included); the row applies whole or not at all.
        # The cost is applied after the patch, as the same item.updated cost edit the item
        # page makes, so it normalizes against the row's resulting quantity.
        cost_change = None
        if event_type == "item.patched" and stored_proj is not None and COST_ITEM_KEYS & set(data):
            try:
                cost_change = _pop_cost_change(data, stored_proj.state or {})
            except CostRefused as exc:
                outcome.add(entity_id, "rejected", _row_refused(named, exc.detail))
                continue

        try:
            async with session.begin_nested():
                entry = await emit_event(
                    session,
                    preserve_external_code_conflicts=True,
                    company_id=company_id,
                    entity_id=entity_id,
                    entity_type="item",
                    event_type=event_type,
                    data=data,
                    actor_id=user.id,
                    location_id=loc_id,
                    source=rec.source,
                    idempotency_key=idem_key,
                    metadata_={"source_ts": rec.source_ts} if rec.source_ts else {},
                )
                if cost_change is not None and not getattr(entry, "was_deduped", False):
                    await restate_item_cost(
                        session, company_id, entity_id,
                        event_type="item.updated", data={"fields_changed": cost_change},
                        actor_id=user.id, source=rec.source, idempotency_key=f"{idem_key}:cost",
                        confirmed=rec.confirm_value_jump,
                    )
        except CostRestatementConflict as exc:
            outcome.add(entity_id, "rejected", _row_refused(named, exc.detail))
            continue
        except Exception as exc:
            if isinstance(exc, HTTPException) and 400 <= exc.status_code < 500:
                # A refusal (goods an invoice has set aside, a change the item cannot take)
                # is the user's to resolve, so the row says what it is.
                outcome.add(entity_id, "rejected", _row_refused(named, exc.detail))
                continue
            # The cause stays in the server log; the caller gets a plain row error.
            logger.exception("Item import could not write %s", entity_id)
            outcome.add(entity_id, "failed", _row_refused(named, refusal("import.row.not_written", "the item could not be written")))
            continue

        existing[idem_key] = entry
        if getattr(entry, "was_deduped", False):
            outcome.add(entity_id, "skipped")
            continue
        if getattr(entry, "outbound_queued", False):
            outcome.lasting_effects.add("connector")

        if event_type == "item.patched":
            outcome.add(entity_id, "updated")
        else:
            created_entity_ids.append(entity_id)
            created_keys.append(idem_key)
            outcome.add(entity_id, "created")

    created = len(created_entity_ids)
    # The company lock taken above serialises the lookup and the insert, so two
    # chunks of one operation never race to create its entry.
    batch = None
    if operation_key is not None and body.records:
        batch = (await session.execute(
            select(ImportBatch).where(
                ImportBatch.company_id == company_id, ImportBatch.operation_key == operation_key,
            )
        )).scalar_one_or_none()
    if created > 0:
        if batch is None:
            batch = ImportBatch(
                id=uuid.uuid4(),
                company_id=company_id,
                entity_type="item",
                filename=body.filename,
                row_count=0,
                entity_ids=[],
                idempotency_keys=[],
                status="active",
                operation_key=operation_key,
            )
            session.add(batch)
        batch.row_count += created
        batch.entity_ids = [*batch.entity_ids, *created_entity_ids]
        batch.idempotency_keys = [*batch.idempotency_keys, *created_keys]

        # The first real import clears the demo items the user never edited or used.
        cleared, _kept = await delete_untouched_demo_items(session, company_id)
        if cleared:
            outcome.lasting_effects.add("demo_items")

    return outcome, (str(batch.id) if batch is not None else None)


async def _record_reversible(session: AsyncSession, batch_id: str | None, counts: dict, side_effects: bool) -> bool:
    """Record on the import's Import History entry whether Undo can return the company to
    its state before it (ImportBatch.reversible), and return it."""
    if not batch_id:
        return False
    from celerp_inventory.models_import_batch import ImportBatch

    batch = await session.get(ImportBatch, uuid.UUID(batch_id))
    if counts["created"] or counts["updated"]:
        # Reversible only when this run wrote the whole entry and did nothing but
        # create its items; an entry that grew over several runs cannot show that.
        batch.reversible = batch.row_count == counts["created"] and not counts["updated"] and not side_effects
    elif side_effects:
        # A retry that wrote no item can still change what Undo would leave behind
        # (category fields it may now add, say); once not reversible, never again.
        batch.reversible = False
    return batch.reversible


async def commit_import_batch(
    session: AsyncSession,
    company_id,
    user,
    role: str,
    settings: dict,
    body: BatchImportRequest,
    *,
    operation_key: str | None = None,
) -> BatchImportResult:
    """Write an item import batch and commit it for the raw-batch route. The stock its local
    creates bring in is booked as opening stock; a snapshot of another system's item keeps the
    books it came with, and the lots it brings in are placed at once like any stock recording
    no inventory account (lot_origin.place_company_stock). Only a migration run writes source
    "migration", whose lots keep the books of the system they came from, so a caller claiming
    it is refused."""
    claimed = next((rec for rec in body.records if rec.source == "migration"), None)
    if claimed is not None:
        raise HTTPException(status_code=422, detail=refusal(
            "import.migration_source_reserved",
            f'{claimed.entity_id} claims source "migration": only a data migration writes that source.',
            entity_id=claimed.entity_id))
    outcome, batch_id = await write_import_batch(
        session, company_id, user, role, settings, body, operation_key=operation_key,
    )
    # One outcome per record, in input order: each record is judged by its own outcome, so
    # a refused create of an item a snapshot in the same batch brought in books nothing.
    await recognize_opening_lots(
        session, company_id,
        [done.entity_id for rec, done in zip(body.records, outcome.records, strict=True)
         if done.status == "created" and rec.event_type == "item.created"],
        user.id, batch_id)
    if any(done.status == "created" and rec.event_type == "item.snapshot"
           for rec, done in zip(body.records, outcome.records, strict=True)):
        await place_company_stock(session, company_id)
    await session.commit()
    return BatchImportResult(**outcome.route_counts(cap_rejections=False), batch_id=batch_id)


# Statuses hidden from the default inventory view. Users must explicitly request them.
HIDDEN_STATUSES = frozenset({"sold", "archived", "merged", "expired", "disposed", DELETED})

# Identifier precedence, best first: the physical codes (barcode and RFID EPC share one
# namespace), then GTIN, then SKU. The code resolver walks it to decide what a scanned
# code means and search walks it to rank exact hits, so both follow one rule.
IDENTIFIER_TIERS: tuple[tuple[str, ...], ...] = (("barcode", "rfid_epc"), ("gtin",), ("sku",))


class ResolveResult:
    """Result of resolving a scanned/typed code to item(s).

    ``kind`` is one of: "barcode" or "rfid_epc" (each matched a unique physical-lot
    identifier), "gtin" or "sku" (each matched a product identifier, which may map to
    N physical lots), or "none". ``matches`` is the list of matching item Projections
    (0, 1, or - for a product identifier - N). ``ambiguous`` is True only when a
    product identifier matched more than one lot: the caller must disambiguate (scan a
    physical code or pick a lot), never silently pick one.
    """
    __slots__ = ("kind", "matches")

    # A physical identifier resolves to exactly one physical lot; a product identifier
    # (gtin/sku) may legitimately map to many lots.
    _PHYSICAL_KINDS = frozenset({"barcode", "rfid_epc"})
    _PRODUCT_KINDS = frozenset({"gtin", "sku"})

    def __init__(self, kind: str, matches: list):
        self.kind = kind
        self.matches = matches

    @property
    def ambiguous(self) -> bool:
        return self.kind in self._PRODUCT_KINDS and len(self.matches) > 1

    @property
    def duplicate_physical(self) -> bool:
        """True when a code resolves to more than one distinct physical item. Barcode and
        RFID EPC are ONE physical namespace, so this covers both a single field matching
        two lots (legacy rows written before a per-company unique index) AND a value held
        as one item's barcode and another item's rfid_epc (a cross-field collision no
        single-field index catches). Distinct from ``ambiguous`` (the product-identifier
        concept): a duplicate physical code must be reported, never silently resolved to
        one lot."""
        return self.kind in self._PHYSICAL_KINDS and len(self.matches) > 1

    @property
    def one(self):
        """The single match, or None when there are zero or (ambiguously) many."""
        return self.matches[0] if len(self.matches) == 1 else None


def _resolve_from_candidates(matches: dict[str, list]) -> "ResolveResult":
    """Choose a ResolveResult from the per-field candidate lists (keyed by identifier
    field), walking IDENTIFIER_TIERS in order. Barcode and RFID EPC are one tier, the
    shared physical namespace: a code matching EITHER field is a physical match, gathered
    BEFORE any product identifier is considered. Each tier's union is deduped by
    ``entity_id`` (a single item carrying both a barcode and an EPC is ONE item, not a
    duplicate). If the physical union spans more than one distinct item the resolver
    fails closed (``duplicate_physical`` True, ``one`` None), never silently picking one;
    a single physical item resolves (kind "barcode" when a barcode matched, else
    "rfid_epc"). Only with NO physical match do the product identifiers resolve - gtin
    then sku - each to its N lots. Every resolution goes through ItemIndex.resolve, so the
    single-code and many-code callers disambiguate identically."""
    for tier in IDENTIFIER_TIERS:
        found: dict = {}
        for field in tier:
            for r in matches.get(field, []):
                found.setdefault(r.entity_id, r)
        if found:
            kind = next(field for field in tier if matches.get(field))
            return ResolveResult(kind, list(found.values()))
    return ResolveResult("none", [])


def duplicate_barcode_detail(code: str) -> str:
    """The single operator-facing message for a physical code that resolves to more than
    one lot, shared by every scan surface so the wording is sourced in one place."""
    return f"{code}: more than one inventory item has this physical code"


# Statuses whose items are retained for history but are no longer a current physical
# lot, so they must not participate in operational resolution. A `merged` source keeps
# its original barcode AND sku (item.source_deactivated sets status only), so an
# unfiltered candidate set counts it as live: by barcode it falsely trips
# `duplicate_physical`, and by sku (a numeric sku may equal a barcode) it re-enters
# resolution through the fallback. Scope is `merged` ONLY: reserved/memo_out/sold/
# archived/expired must still resolve. PHYSICAL_CODE_RESOLVE_EXCLUDED_STATUSES is
# applied to every identifier candidate set by load_item_index, and shared with
# Doctor's physical-code conflict report.


async def resolve_item_by_code(session: AsyncSession, company_id, code: str) -> ResolveResult:
    """Canonical code -> item(s) resolver. A physical identifier (barcode, RFID EPC) wins
    and resolves to one lot; a product identifier (GTIN, SKU) may resolve to N.

    This is the single disambiguation rule shared by every scan/lookup surface so they
    behave identically. Physical identifiers (barcode + RFID EPC) share one namespace and
    are gathered together before the product identifiers (GTIN, SKU) are considered: a
    value held as one item's barcode and another's rfid_epc spans two physical items and
    fails closed rather than resolving barcode-first. An RFID reader emitting an EPC feeds
    this same path as a barcode scanner; the EPC is normalized (trimmed + upper-cased)
    before compare so a scan resolves regardless of the reader's case. A physical code
    matching more than one distinct item is reported via ``duplicate_physical``
    (fail-closed), never silently resolved to one.
    """
    code = (code or "").strip()
    if not code:
        return ResolveResult("none", [])
    return (await load_item_index(session, company_id)).resolve([code])[code]


@dataclass(frozen=True)
class ItemIndex:
    """One load of a company's items, indexed by every identifier, so a caller resolving many
    codes (a 200-code scan run) and reading each product's lots reads inventory once. Items
    out of use (PHYSICAL_CODE_RESOLVE_EXCLUDED_STATUSES) are left out of every index."""
    by_barcode: dict[str, list]
    by_rfid_epc: dict[str, list]
    by_gtin: dict[str, list]
    by_sku: dict[str, list]

    def resolve(self, codes) -> dict[str, ResolveResult]:
        """One ResolveResult per distinct non-blank code, by :func:`resolve_item_by_code`'s rule.
        EPC is looked up in its normalized (upper-cased) form."""
        out: dict[str, ResolveResult] = {}
        for code in {(c or "").strip() for c in codes} - {""}:
            out[code] = _resolve_from_candidates({
                "barcode": self.by_barcode.get(code, []),
                "rfid_epc": self.by_rfid_epc.get(normalize_rfid_epc(code), []),
                "gtin": self.by_gtin.get(code, []),
                "sku": self.by_sku.get(code, []),
            })
        return out

    def lots_of(self, sku: str) -> list:
        """Every lot carrying exactly this SKU, whatever other item uses the same text as a
        barcode, EPC or GTIN."""
        return list(self.by_sku.get(sku, [])) if sku else []


async def load_item_index(session: AsyncSession, company_id) -> ItemIndex:
    """Load every item projection of the company once and index it (:class:`ItemIndex`)."""
    rows = (await session.execute(
        select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type == "item",
        )
    )).scalars().all()
    index = ItemIndex({}, {}, {}, {})
    for r in rows:
        st = r.state or {}
        if str(st.get("status") or "").lower() in PHYSICAL_CODE_RESOLVE_EXCLUDED_STATUSES:
            continue
        for key, bucket in (("barcode", index.by_barcode), ("rfid_epc", index.by_rfid_epc),
                            ("gtin", index.by_gtin), ("sku", index.by_sku)):
            if value := str(st.get(key) or ""):
                bucket.setdefault(value, []).append(r)
    return index
